"""All cron/crontab logic for the installer, in one place.

Consolidated here so the install step (install_cron) and the uninstall step
(strip_cron_lines) share one marker and one line-builder without reaching into each
other's module. cli.py and uninstall.py import these names.
"""

import os
import re
import shlex
import sys
import tempfile
from pathlib import Path

from consumer import state_paths
from installer import ui
from installer.errors import Evidence, SetupError
from installer.runlog import redact_urls
from installer.runner import TimeoutExpired

CRON_MARKER = "embeddington-consume"  # legacy name kept for back-compat imports
CRON_MARKERS = ("embeddington-setup", "embeddington-consume")
DEFAULT_TIME = "06:00"
OFFER_QUESTION = f"Set up daily auto-updates at {DEFAULT_TIME}?"
_TIME = re.compile(r"(\d{1,2}):(\d{2})")


def normalize_time(raw):
    """Check a 24-hour ``H:MM`` or ``HH:MM`` time and return it zero-padded.

    Args:
        raw: The time as typed.

    Returns:
        ``"HH:MM"``.

    Raises:
        ValueError: When it isn't a time between 00:00 and 23:59.
    """
    match = _TIME.fullmatch(raw.strip())
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        raise ValueError("must be a 24-hour time like 06:00")
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def _cron_safe(path):
    """Quote a path for a crontab line: shell-quoted, and `%` escaped.

    Two separate hazards. The shell splits on spaces, so an unquoted path under a folder
    like "My Files" makes `cd` receive two arguments and the whole nightly job dies before
    it reaches the log redirect. Crontab itself then treats a bare `%` as a newline, which
    truncates the command mid-line — quoting alone does not save that one.
    """
    return shlex.quote(str(path)).replace("%", r"\%")


def _docker_dir(which):
    """The directory holding the docker binary, or None.

    Resolved at install time from the PATH the user actually has, rather than guessed from
    a list of likely locations — the point is to record where docker really was found on
    THIS machine.
    """
    import shutil

    which = shutil.which if which is None else which
    found = which("docker")
    return str(Path(found).parent) if found else None


def update_command(repo_root, *, quote, env=None, home=None):
    """The shell command of the nightly full update, shared by cron and launchd.

    A state folder that isn't the default one stands right before the program, so nothing
    in consumer/.env outranks it.

    Args:
        repo_root: the clone root the command cd's into.
        quote: Turns a path into one shell word, escaped for where the command is written.
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        The command, without a PATH or a log redirect.
    """
    env = os.environ if env is None else env
    custom = state_paths.custom_state_dir(env, Path.home() if home is None else home)
    state = f"EMBEDDINGTON_HOME={quote(custom)} " if custom else ""
    return (
        f"cd {quote(repo_root)} && set -a && . consumer/.env && set +a && "
        f"{state}.venv/bin/embeddington-setup --yes"
    )


def cron_line(repo_root, *, which=None, time=DEFAULT_TIME, env=None, home=None):
    """The nightly full-update crontab line (self-upgrading — spec Component 4).

    [CRITIC] Built from the actual repo_root, never hardcoded to $HOME/embeddington —
    the installer honors EMBEDDINGTON_INSTALL_DIR and an interactive location prompt,
    and a receipt that prints a cron line for the wrong directory fails silently every
    night. Runs the FULL unattended update (`embeddington-setup --yes`) rather than the
    data-only `embeddington-consume update` — git pull + gated venv resync + idempotent
    compose + data, all non-blocking under --yes.

    [CRITIC] The line must carry a PATH. cron runs with a minimal one — roughly
    /usr/bin:/bin — and on macOS every container runtime lives outside it: Docker Desktop
    in /usr/local/bin, OrbStack in ~/.orbstack/bin, Colima via Homebrew in
    /opt/homebrew/bin. Without this the nightly job finds no `docker`, the ladder cannot
    consent to installing one unattended, and every run dies at EMB-20 into a log nobody
    reads — a machine that silently stops updating while reporting nothing. Linux hides
    the bug because /usr/bin/docker is already on cron's PATH.

    [CRITIC] For the same reason it must carry a state folder that isn't the default: cron
    doesn't see the shell's EMBEDDINGTON_HOME or XDG_DATA_HOME, so the nightly run would
    look in the default folder, find no cursor and stop at EMB-43 every night (#172). It
    stands right before the command, so nothing in consumer/.env outranks it.

    Args:
        repo_root: the clone root the cron job cd's into.
        which: shutil.which-compatible; injected in tests.
        time: The daily run time as ``"HH:MM"`` (24-hour). The default gives the same
            line as before this parameter existed.
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        A single crontab line (no trailing newline).

    Raises:
        ValueError: When ``time`` isn't a 24-hour time.
    """
    hour, minute = (int(part) for part in normalize_time(time).split(":"))
    prefix = ""
    docker_dir = _docker_dir(which)
    if docker_dir:
        # Prepend, never replace: cron's own PATH still supplies sh, git and the rest.
        prefix = f"PATH={_cron_safe(docker_dir)}:$PATH; "
    command = update_command(repo_root, quote=_cron_safe, env=env, home=home)
    return f"{minute} {hour} * * * {prefix}{command} >> $HOME/embeddington-update.log 2>&1"


def strip_cron_lines(crontab_text):
    """Return the crontab minus every line mentioning an embeddington marker.

    Matches BOTH the current (`embeddington-setup`) and legacy (`embeddington-consume`)
    line forms, so a machine that's still on the old form gets it cleanly replaced or
    removed rather than accumulating a duplicate.

    Args:
        crontab_text: the full crontab body.

    Returns:
        The body with every embeddington line removed (trailing newline preserved iff
        the input had one).
    """
    kept = [line for line in crontab_text.splitlines() if not any(m in line for m in CRON_MARKERS)]
    return "\n".join(kept) + ("\n" if crontab_text.endswith("\n") else "")


def cron_daemon_running(run):
    """Best-effort check for a running cron daemon. Never raises.

    Tries ``pgrep -x cron`` then ``pgrep -x crond``; if pgrep is absent (rc 127) or both
    miss, tries ``systemctl is-active --quiet`` for each. Anything inconclusive returns
    False, which only drives an advisory warning — it never blocks installation.

    Args:
        run: runner.run-compatible callable (a missing binary comes back as rc 127).

    Returns:
        True only when a cron daemon is positively detected.
    """
    for name in ("cron", "crond"):
        if run(["pgrep", "-x", name]).rc == 0:
            return True
    for name in ("cron", "crond"):
        if run(["systemctl", "is-active", "--quiet", name]).rc == 0:
            return True
    return False


def _is_live(line):
    """True for a crontab line that is ours and not commented out."""
    return not line.lstrip().startswith("#") and any(m in line for m in CRON_MARKERS)


def has_live_line(crontab_text):
    """True when the crontab body has an embeddington line that isn't commented out."""
    return any(_is_live(line) for line in crontab_text.splitlines())


def read_crontab(run):
    """Read the current crontab for a caller that is about to change a schedule.

    Args:
        run: runner.run-compatible callable.

    Returns:
        The crontab text ("" when the user has none yet), or None when there is no
        ``crontab`` command at all (rc 127).

    Raises:
        SetupError: EMB-62 when ``crontab -l`` failed for any other reason, with what it
            said as evidence (URL credentials hidden). Writing then could drop lines we
            never saw, so callers must not write.
    """
    res = run(["crontab", "-l"])
    if res.rc == 0:
        return res.out
    if res.rc == 127:
        return None
    if re.search(r"no crontab for", res.err or "", re.IGNORECASE):
        return ""
    # Redact first, then cut: a cut between a URL's scheme and its @ would leave a bare
    # "user:token@host" that the URL scrub can no longer recognise.
    said = redact_urls(res.err or "")
    tail = " ".join(said.split())[-200:] or "no message"
    raise SetupError(
        "EMB-62",
        f"Couldn't read your crontab (`crontab -l` exited {res.rc}: {tail}), so it was left alone.",
        "Run `crontab -l` yourself to see why it fails, fix that, then try again. On a Mac where "
        "`crontab` isn't allowed, `embeddington settings set updates.enabled on` still turns the "
        "nightly update on, once you say that no old line is in it.",
        evidence=Evidence("crontab -l", res.rc, said.strip()[-200:]),
    )


def cron_line_present(run):
    """True iff the user's crontab already has an embeddington line (old or new form).

    Used to decide whether the wizard should OFFER auto-updates (it shouldn't
    re-nag a user who already enabled them). A missing crontab binary or an empty
    crontab both read as "not present". Never raises, unless ``run`` has a time limit of its
    own: a crontab that wasn't read in time isn't one without our line.

    Args:
        run: runner.run-compatible callable.

    Returns:
        True only when a line containing any CRON_MARKERS entry is found and is not
        commented out.
    """
    try:
        res = run(["crontab", "-l"])
        return res.rc == 0 and has_live_line(res.out)
    except TimeoutExpired:
        raise
    except Exception:  # noqa: BLE001 - best-effort detection must never raise
        return False


def _time_in(crontab_text):
    """The ``"HH:MM"`` of the first live embeddington line in a crontab body, or None."""
    for line in crontab_text.splitlines():
        if not _is_live(line):
            continue
        fields = line.split()
        if len(fields) < 6 or not (fields[0].isdigit() and fields[1].isdigit()):
            return None
        minute, hour = int(fields[0]), int(fields[1])
        if minute > 59 or hour > 23:
            return None
        return f"{hour:02d}:{minute:02d}"
    return None


def installed_time(run):
    """The time of day the installed embeddington cron line runs, as ``"HH:MM"``.

    Reads ``crontab -l`` the way `cron_line_present` does and looks at the first
    embeddington line (any CRON_MARKERS entry) that is not commented out. Only plain
    integer minute and hour fields count: ``*/5``, ``*`` and lists give None, as do
    out-of-range numbers. Raises only what `cron_line_present` does.

    Args:
        run: runner.run-compatible callable.

    Returns:
        Zero-padded 24-hour ``"HH:MM"`` (for example ``"06:00"``), or None when there is no
        line or its time fields are not plain integers.
    """
    try:
        res = run(["crontab", "-l"])
        return _time_in(res.out) if res.rc == 0 else None
    except TimeoutExpired:
        raise
    except Exception:  # noqa: BLE001 - best-effort detection must never raise
        return None


def _write_crontab(run, new_tab):
    """Write ``new_tab`` as the user's crontab via a tempfile; return success.

    Write to a temp file, install it, and always clean the temp file up (a per-run
    crontab tempfile left in /tmp is untidy). mkstemp + finally, not NamedTemporaryFile
    (delete=False), so nothing lingers. Never raises — an mkstemp/write/run failure just
    returns False.

    Args:
        run: runner.run-compatible callable.
        new_tab: the full crontab body to install (trailing newline included).

    Returns:
        True iff the crontab was successfully replaced.
    """
    try:
        fd, path = tempfile.mkstemp(suffix=".cron", prefix="embeddington-")
    except OSError:
        return False

    try:
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(new_tab)
            return run(["crontab", path]).rc == 0
        except OSError:
            return False
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def install_cron(
    console,
    run,
    repo_root,
    *,
    assume_yes,
    input_fn=input,
    platform=None,
    default=True,
    env=None,
    home=None,
):
    """Offer to install the daily-update cron job; return the outcome.

    Never raises: every failure degrades to a printed manual line. Unattended runs
    (assume_yes) never read a prompt or touch the crontab.

    Args:
        console: rich Console.
        run: runner.run-compatible callable.
        repo_root: the clone root the cron job cd's into.
        assume_yes: unattended — skip the whole step (no prompt, no crontab access).
        input_fn: prompt reader.
        platform: `sys.platform`-style name (default: sys.platform).
        default: What Enter answers (False for someone who turned the updates off).
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        "installed" | "installed-cron-down" | "declined" (the person said no) | "failed" (they
        said yes, and the crontab couldn't be written) | "skipped-unattended" | "no-crontab".
    """
    if assume_yes:
        return "skipped-unattended"
    if not ui.confirm(console, OFFER_QUESTION, default=default, input_fn=input_fn):
        return "declined"

    try:
        existing = read_crontab(run)
        if existing is None:  # no crontab binary at all
            return "no-crontab"
        line = cron_line(repo_root, env=env, home=home)
        return _install(run, existing, line, platform)
    except SetupError as err:
        ui.show_error(console, err)
        return "failed"


def _write_error():
    return SetupError(
        "EMB-62",
        "Couldn't write the crontab, so auto-updates weren't enabled.",
        "Add the line yourself with `crontab -e` — the receipt prints it. On "
        "macOS a write failure usually means the Terminal app needs Full Disk "
        "Access (System Settings → Privacy & Security).",
    )


def _with_line(existing, line):
    """The crontab body ``existing`` with ``line`` in place of any embeddington line."""
    body = strip_cron_lines(existing).rstrip("\n")
    return (body + "\n" if body else "") + line + "\n"


def _install(run, existing, line, platform):
    """Replace any embeddington line in ``existing`` with ``line`` and write it."""
    platform = sys.platform if platform is None else platform
    if not _write_crontab(run, _with_line(existing, line)):
        raise _write_error()
    # macOS starts cron by itself once there is a crontab (its cron(8) says so). Looking for it
    # right after the first one is written can only give a false alarm.
    if platform == "darwin" or cron_daemon_running(run):
        return "installed"
    return "installed-cron-down"


def install_cron_line(
    run, repo_root, *, time=DEFAULT_TIME, which=None, platform=None, env=None, home=None
):
    """Write the daily-update line into the crontab without asking anything.

    Any older embeddington line is replaced; every other line stays as it is.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root the cron job cd's into.
        time: The daily run time as ``"HH:MM"``.
        which: shutil.which-compatible; injected in tests.
        platform: `sys.platform`-style name (default: sys.platform).
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        "installed", or "installed-cron-down" when no cron daemon was detected (never on
        macOS, which starts cron by itself).

    Raises:
        SetupError: EMB-62 when there is no crontab command, the current crontab can't be
            read (nothing is written), or the write fails.
    """
    existing = read_crontab(run)
    if existing is None:
        raise _write_error()
    line = cron_line(repo_root, which=which, time=time, env=env, home=home)
    return _install(run, existing, line, platform)


def remove_cron_lines(run):
    """Take every embeddington line out of the crontab, leaving the other lines alone.

    Args:
        run: runner.run-compatible callable.

    Returns:
        "removed", or "absent" when there was nothing to remove.

    Raises:
        SetupError: EMB-62 when the crontab can't be read (nothing is written) or the
            rewritten one couldn't be written.
    """
    existing = read_crontab(run)
    if not existing or not has_live_line(existing):
        return "absent"
    if not _write_crontab(run, strip_cron_lines(existing)):
        raise SetupError(
            "EMB-62",
            "Couldn't write the crontab, so auto-updates weren't turned off.",
            "Remove the embeddington line yourself with `crontab -e`.",
        )
    return "removed"


def refresh_cron_line(run, repo_root, *, time=None, which=None, strict=False, env=None, home=None):
    """Silently rewrite an existing embeddington cron line to the current form.

    Prompt-free by contract (the wizard calls this only when a line already exists —
    see cron_line_present). Never raises unless ``strict``.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root the cron job cd's into.
        time: The new ``"HH:MM"``; None keeps the existing line's minute and hour (or
            06:00 when those aren't plain numbers).
        which: shutil.which-compatible; injected in tests.
        strict: When True, a crontab that can't be read raises its EMB-62 (which
            carries what ``crontab -l`` said) instead of returning "failed".
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        "refreshed" | "unchanged" | "absent" | "failed".

    Raises:
        SetupError: EMB-62 with ``strict`` when the crontab can't be read.
    """
    try:
        existing = read_crontab(run)
    except SetupError:
        if strict:
            raise
        return "failed"  # unreadable: never write over what we couldn't see
    if not existing or not has_live_line(existing):
        return "absent"
    keep = time or _time_in(existing) or DEFAULT_TIME
    line = cron_line(repo_root, which=which, time=keep, env=env, home=home)
    new_tab = _with_line(existing, line)
    if new_tab == (existing if existing.endswith("\n") else existing + "\n"):
        return "unchanged"
    return "refreshed" if _write_crontab(run, new_tab) else "failed"
