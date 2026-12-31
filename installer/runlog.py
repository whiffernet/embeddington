"""A journal of every subprocess the wizard runs, so a failed install leaves evidence.

Until this existed the wizard wrote nothing anywhere: `install.sh` logs the pip/venv
bootstrap to <clone>/install.log, but the wizard that follows it printed to the terminal
and nowhere else. A user reporting "the installer didn't see my Docker" had no artifact
to send, and we had no way to tell which of several very different failures they had hit.

Design constraints, in priority order:

  1. It must never break an install. Every write is guarded; an unwritable state dir, a
     full disk, or a handle that dies mid-run degrades to a silent no-op journal. The
     subprocess still runs and its result is returned untouched.
  2. It must stay safe to share: people are told to send it. Every line it writes,
     `wrap`'s command lines and output tails and `note`'s lines alike, goes through a
     redactor first: by default the userinfo of every URL (``user:password@`` or
     ``token@``) is hidden, short of a few shapes it can't tell from a host and a path
     (see `redact_urls`), and the callers add the install's known passwords
     (`redactor`). No installer subprocess carries a secret in argv, so the command line
     is otherwise as typed. The file is private to its owner (0600), like a Pending entry.
  3. It must not grow forever. The nightly job runs through the same entry point, so the
     file is trimmed to its trailing cap on open.

It rides `runner.run`, which is by design the only place in the installer that touches
subprocess — so wrapping that one callable captures everything, and `cli.main()` is the
single wiring point.
"""

import os
import re
import time
from pathlib import Path

LOG_NAME = "run.log"
SESSION_MARKER = "=== embeddington run"
MAX_BYTES = 1_000_000

# Streamed calls inherit the terminal and return empty out/err (see runner.run), so the
# journal marks them rather than recording a blank that reads as "produced no output".
STREAM_MARKER = "[streamed]"

# What a known secret value becomes in the journal (installer/stack.py writes the same).
REDACTED = "***REDACTED***"

# A URL's scheme and userinfo. install.sh's URL_USERINFO reads every line the same way,
# with one exception below (a password's length is bytes there): tests/test_install_sh.py
# runs one table and thousands of generated lines through both and compares what comes
# out. (There, sed starts the scheme at its first letter; the line it prints is the same.)
#
# The scheme is a run of scheme characters with a letter in it, so one glued to a flag or
# a digit (pip's -ihttps://...) still matches, and a run with no letter (12://) is not a
# scheme. A match starts only where a run starts, so each run is tried once.
_SCHEME = re.compile(r"(?<![A-Za-z0-9+.-])[0-9+.-]*[A-Za-z][A-Za-z0-9+.-]*://", re.ASCII)

# The userinfo after the scheme is read one @ at a time: every piece up to an @ that
# could be part of a userinfo is hidden, and the first that couldn't ends it. Only an
# ASCII space ends a piece (a quote or a bracket does not). A piece is any of:
#   - text with no / in it (a user, a token, user:password, or one of several @s);
#   - text with a : before its first /, and no :// after it: a password holding a raw /
#     (user:pa/ss@host), however long it is. It never runs into the next URL (a : and
#     //), which keeps the scan linear;
#   - text with a : before its first /, and up to 256 characters after it, :// included:
#     a password holding ://. (sed spells 256 as {0,255} and one more: RE_DUP_MAX is 255
#     on BSD.) This is the exception: sed runs under LC_ALL=C and counts bytes, an é
#     being two, so the launcher's own lines show a password of many non-ASCII
#     characters before a :// that this hides. Counting bytes here too would make the
#     two agree by hiding less, so this keeps characters and hides at least as much.
# So a path@ref (host/repo.git@v1) ends the userinfo, its / coming before any :, and a
# port with a later @ in the path (host:8080/x@y) reads as a password with a raw /, so
# is hidden too. This is sed's leftmost-longest match of URL_USERINFO, pieces being
# separated by the @s. What it doesn't hide, and why, is _KNOWN_LIMITS in
# tests/test_install_sh.py: a password holding a space, a token or user holding a raw /,
# a password holding a raw @ and then a raw /, and a password longer than 256 characters
# that holds :// or starts with // (the : before it making a ://).
_PIECES = (
    re.compile(r"[^/@\s]*@", re.ASCII),
    re.compile(r"[^/:@\s]*:(?!//)(?:[^@:\s]|:(?!//))*@", re.ASCII),
    re.compile(r"[^/:@\s]*:[^@\s]{0,256}@", re.ASCII),
)


class RunLog:
    """An open journal handle. `handle` is None when the destination was unusable."""

    def __init__(self, handle):
        self.handle = handle

    @property
    def enabled(self):
        """True while writes are actually landing somewhere."""
        return self.handle is not None

    def write(self, text):
        """Append a line, swallowing any I/O failure (rule 1)."""
        if self.handle is None:
            return
        try:
            self.handle.write(text + "\n")
            self.handle.flush()
        except (OSError, ValueError):
            # The disk can fill, or the handle can be closed, at any point in a long
            # install. Losing the journal is acceptable; losing the install is not.
            self.handle = None

    def close(self):
        """Release the file when the run is over. Later writes are no-ops; never raises."""
        handle, self.handle = self.handle, None
        if handle is None:
            return
        try:
            handle.close()
        except OSError:
            pass


def log_path(state_dir):
    """Where the journal lives for a given state directory."""
    return Path(state_dir) / LOG_NAME


def _trim(path, cap_bytes):
    """Keep the trailing cap_bytes, rounded up to a whole line. Best-effort."""
    try:
        if path.stat().st_size <= cap_bytes:
            return
        with path.open("rb") as handle:
            handle.seek(-cap_bytes, 2)
            tail = handle.read()
        # Drop the partial first line so the file never opens mid-record.
        _, _, whole = tail.partition(b"\n")
        path.write_bytes(whole)
    except OSError:
        pass


def open_log(state_dir, *, cap_bytes=MAX_BYTES, now=None):
    """Open (creating as needed) the journal for this run.

    Args:
        state_dir: the resolved state directory (consumer.state_paths.resolve_state_dir).
        cap_bytes: trim the existing file to this trailing size before appending.
        now: time.strftime-compatible timestamp string; injected in tests.

    Returns:
        RunLog. Always usable — a destination that can't be opened yields a journal whose
        writes are no-ops, never an exception.
    """
    path = log_path(state_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _trim(path, cap_bytes)
        handle = _open_private(path)
    except OSError:
        return RunLog(None)
    log = RunLog(handle)
    log.write(f"\n{SESSION_MARKER} {now or _stamp()} ===")
    return log


def _open_private(path):
    """Open ``path`` to append, owner-only (0600): created so, or tightened if it isn't."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        fchmod = getattr(os, "fchmod", None)  # native Windows has none
        if fchmod is not None:
            try:
                fchmod(fd, 0o600)  # a journal an older run created world-readable
            except OSError:
                pass  # someone else's file: still usable, just not ours to tighten
        return os.fdopen(fd, "a", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def _stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _userinfo_end(text, start):
    """Where the userinfo that starts at ``start`` ends (just past its last ``@``), or None.

    Every piece of `_PIECES` ends at the next ``@``, so the pieces in a row from ``start``
    are the longest match sed finds. That includes a URL with a port and a later ``@`` in
    its path (``https://host:8080/x@y``), which reads the same as a password holding a
    ``/``: it is hidden up to that ``@`` as well.
    """
    end = None
    while True:
        for piece in _PIECES:
            match = piece.match(text, start)
            if match:
                break
        else:
            return end
        end = start = match.end()


def userinfo_spans(text):
    """Yield where each URL's userinfo in ``text`` is, as `redact_urls` reads it.

    A URL starts at a scheme (`_SCHEME`) and its userinfo is read one ``@`` at a time
    (`_userinfo_end`). A scheme inside a userinfo already found is part of it, not a URL
    of its own. The debug bundle masks these spans too (installer/engine/bundle.py), so
    the run log and the bundle hide the same URL credentials.

    Args:
        text: Any text.

    Yields:
        ``(start, end)`` for each userinfo, in order: ``start`` is just after the ``://``
        and ``end`` is just before the userinfo's last ``@``. The span is empty for an
        empty userinfo (``https://@host``), which is still hidden.
    """
    done = 0
    for scheme in _SCHEME.finditer(text):
        if scheme.start() < done:
            continue  # inside the userinfo just found
        end = _userinfo_end(text, scheme.end())
        if end is None:
            continue
        yield scheme.end(), end - 1
        done = end


def redact_urls(text):
    """Hide the userinfo of every URL in ``text``: ``https://u:p@host`` -> ``https://***@host``.

    The default redactor of `wrap` and `note`. Pure pattern matching: it knows no secret
    values, so it covers credentials this program never saw, like a ``PIP_INDEX_URL``
    with a password or a clone URL with a token. What it hides is `userinfo_spans`. The
    rest of a URL is left as it is, so a later ``@`` (``repo.git@v1.0``, ``?x=y@z``)
    stays, and a second URL glued on is read on its own, unless a password holding
    ``://`` has run into it: then it is hidden with that password. A password holding a
    space, a token holding a raw ``/``, and the other shapes in tests/test_install_sh.py's
    ``_KNOWN_LIMITS`` stay in view.

    Args:
        text: Any text.

    Returns:
        The text with each URL's ``user:password@`` or ``token@`` replaced by ``***@``.
    """
    parts, done = [], 0
    for start, end in userinfo_spans(text):
        parts += [text[done:start], "***"]
        done = end
    parts.append(text[done:])
    return "".join(parts)


def redactor(find_secrets):
    """Build a ``redact`` for `wrap`: URLs scrubbed, then each known secret value blanked.

    Args:
        find_secrets: A callable taking no arguments that returns the values to blank, such
            as the install's passwords (``stack._known_passwords``). It is asked on every
            use, because a run can make one halfway (a fresh install its password, an older
            one Qdrant's key), and what it ever found stays hidden. If it raises, nothing
            is found that time; the URLs and the values found before are still scrubbed.

    Returns:
        A callable taking text and returning it redacted.
    """
    found = set()

    def redact(text):
        try:
            found.update(value for value in find_secrets() if value)
        except Exception:  # noqa: BLE001 - rule 1: the journal never stops an install
            pass
        text = redact_urls(text)
        for value in sorted(found, key=len, reverse=True):  # longest first: no tails
            text = text.replace(value, REDACTED)
        return text

    return redact


def note(log, text, *, redact=None):
    """Record a free-form line — an EMB code, a decision, a state transition.

    Args:
        log: a RunLog, or None to record nothing.
        text: the line. It may hold line breaks.
        redact: callable(str) -> str the line passes through before it is written, as
            each of `wrap`'s does. Default: `redact_urls`. Callers that know the
            install's passwords pass the `redactor` they gave `wrap`.
    """
    if log is not None:
        log.write(f"{_stamp()}  {(redact or redact_urls)(text)}")


def wrap(run, log, *, redact=None):
    """Return a runner.run-compatible callable that journals each call.

    Args:
        run: the callable to wrap (production: runner.run).
        log: a RunLog, or None to disable journaling entirely.
        redact: callable(str) -> str that every line passes through before it is
            written: the command line, and each line of a failure's output tail.
            Default: `redact_urls`. Callers that know the install's passwords pass
            `redactor` (which scrubs URLs too).

    Returns:
        A callable with runner.run's exact signature and return value. Failures record
        the stderr tail; successes record only the command, which keeps a long install
        from filling the file with noise nobody will read.
    """
    if log is None:
        return run
    scrub = redact or redact_urls

    def logged(cmd, **kwargs):
        result = run(cmd, **kwargs)
        marker = f" {STREAM_MARKER}" if kwargs.get("stream") else ""
        command = scrub(" ".join(str(part) for part in cmd))
        log.write(f"{_stamp()}  {command}  rc={result.rc}{marker}")
        if result.rc != 0 and not kwargs.get("stream"):
            from installer.docker_probe import stderr_tail

            # What `docker inspect` prints holds the containers' passwords, another copy's too,
            # and those `redact` doesn't know.
            out = "" if list(cmd[:2]) == ["docker", "inspect"] else result.out
            tail = stderr_tail(result.err) or stderr_tail(out)
            for line in tail.splitlines():
                log.write(f"    {scrub(line)}")
        return result

    return logged
