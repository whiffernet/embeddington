"""Error cards: a SetupError as plain data, and the journal that keeps the recent ones."""

import contextlib
import json
from pathlib import Path

from installer.engine.files import write_private
from installer.errors import SetupError, anchor

JOURNAL = "errors.jsonl"
KEEP = 200
_collecting: list[list[dict]] = []  # one list per open `collected`, for `record` to add to
_warning: list[list[dict]] = []  # and one per open `warned`, for `warn`


def card(err: SetupError) -> dict:
    """Turn a SetupError into a JSON-ready card.

    Args:
        err: The error.

    Returns:
        A dict with code, summary, fix, fix_command, repair (whether a repair helps, or None when
        the code tells), evidence and anchor.
    """
    ev = err.evidence
    return {
        "code": err.code,
        "summary": err.friendly,
        "fix": err.fix,
        "fix_command": err.fix_command,
        "repair": err.repair,
        "evidence": (
            None
            if ev is None
            else {"command": ev.command, "exit_code": ev.exit_code, "output_tail": ev.output_tail}
        ),
        "anchor": anchor(err.code),
    }


def unexpected_error(exc):
    """Turn an exception nobody expected into an EMB-99 error, and print its traceback.

    The friendly text names the exception's type and nothing else: an exception's message
    can carry secrets. The traceback goes to stderr, where it can't reach a ``--json``
    document on stdout.

    Args:
        exc: The exception (not a SetupError; those already have their own codes).

    Returns:
        A SetupError with code EMB-99.
    """
    import sys
    import traceback

    traceback.print_exception(exc, file=sys.stderr)
    return SetupError(
        "EMB-99",
        f"Something unexpected went wrong ({type(exc).__name__}).",
        "Run `embeddington bundle`, then open an issue at "
        "https://github.com/whiffernet/embeddington/issues and attach the file it writes.",
        fix_command="embeddington bundle",
    )


@contextlib.contextmanager
def collected():
    """Gather the cards that this process records, for a run to report as its own.

    The journal can't tell them: another run can write its cards there at the same time, such
    as a second update that is refused while the first one works.

    Yields:
        A list that `record` adds to, oldest first: each card as `recent_cards` returns it.
    """
    mine: list[dict] = []
    _collecting.append(mine)
    try:
        yield mine
    finally:
        _collecting[:] = [other for other in _collecting if other is not mine]


@contextlib.contextmanager
def warned():
    """Gather the cards of `warn`: what a run that counts as done has to tell all the same.

    Yields:
        A list that `warn` adds to, in the shape that `collected` gives.
    """
    mine: list[dict] = []
    _warning.append(mine)
    try:
        yield mine
    finally:
        _warning[:] = [other for other in _warning if other is not mine]


def warn(err, *, flow):
    """Hand a warning to every `warned` that is open. The errors journal doesn't get it.

    Args:
        err: The SetupError; it is marked as a warning.
        flow: Which flow it belongs to ("update").
    """
    from datetime import datetime, timezone

    err.warning = True
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for mine in _warning:
        mine.append({**card(err), "at": stamp, "flow": flow})


def record(state_dir, err, *, flow, at=None):
    """Append a card to ``<state>/errors.jsonl``, keeping the last 200 lines.

    The journal is rewritten atomically and kept mode 0600: cards can carry container log
    tails. Best effort: any failure is swallowed, and nothing outside ``state_dir`` is
    touched.

    Args:
        state_dir: The state directory.
        err: The error to record.
        flow: Which flow failed ("install", "update", "start", ...).
        at: ISO-8601 UTC timestamp; defaults to now.
    """
    try:
        from datetime import datetime, timezone

        stamp = at or datetime.now(timezone.utc).isoformat(timespec="seconds")
        for mine in _collecting:
            mine.append({**card(err), "at": stamp, "flow": flow})
        path = Path(state_dir) / JOURNAL
        try:
            lines = path.read_text().splitlines()
        except OSError:
            lines = []
        lines.append(json.dumps({"at": stamp, "flow": flow, "card": card(err)}))
        write_private(path, "\n".join(lines[-KEEP:]) + "\n")
    except Exception:  # noqa: BLE001 - the journal must never break a failing run
        pass


def recent_cards(state_dir, limit=20):
    """Return journaled entries, newest first.

    Args:
        state_dir: The state directory.
        limit: Most entries to return.

    Returns:
        A list of card dicts, each with ``at`` and ``flow`` added; unreadable lines
        are skipped.
    """
    try:
        lines = (Path(state_dir) / JOURNAL).read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("card"), dict):
            out.append({**entry["card"], "at": entry.get("at"), "flow": entry.get("flow")})
        if len(out) >= limit:
            break
    return out
