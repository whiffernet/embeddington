"""Run history: one capped JSONL line per install or update run.

The app's Home and Updates tabs and ``embeddington history`` read it. Recording is
best effort: history must never break an install.

Each entry is ``{"at", "flow", "ok", "code", "seconds", "actor", "points", "entities",
"waiting", "stopped"}``. ``waiting`` is true when a step of the run ended by proposing a change that
waits for a person: a run with ``ok`` false and ``waiting`` true was paused, not broken. A
failed run always has a ``code`` (the EMB code that stopped it, or the first failed
release's). ``stopped`` is true when somebody stopped the run: ``ok`` is false then, and
``code`` None, because nothing went wrong.
"""

import json
import sys
from datetime import datetime
from pathlib import Path

from installer.engine.files import write_private

NAME = "history.jsonl"
KEEP = 200


def record(
    state_dir: Path,
    *,
    flow: str,
    ok: bool,
    code: str | None,
    started: datetime,
    finished: datetime,
    actor: str,
    points: int | None,
    entities: int | None,
    waiting: bool = False,
    stopped: bool = False,
    warnings: list[str] | None = None,
) -> None:
    """Append one run to ``<state>/history.jsonl``, keeping the last 200 lines.

    Written atomically at mode 0600. Any failure is swallowed with one line on stderr.

    Args:
        state_dir: The state directory.
        flow: ``install`` or ``update``.
        ok: Whether the run finished without failing.
        code: The EMB code that ended the run, or None.
        started: When the run began (timezone-aware).
        finished: When the run ended.
        actor: Who ran it (``levels.actor``).
        points: Vector count from the proof of life, when it ran in this run.
        entities: Entity count from the proof of life, when it ran in this run.
        waiting: True when a step of the run left a change waiting for a person.
        stopped: True when somebody stopped the run (Ctrl-C, the app's Stop, a closed
            terminal).
        warnings: The codes of what the run warned of; they change nothing about ``ok``.
    """
    try:
        entry = {
            "at": finished.isoformat(timespec="seconds"),
            "flow": flow,
            "ok": ok,
            "code": code,
            "seconds": round((finished - started).total_seconds(), 1),
            "actor": actor,
            "points": points,
            "entities": entities,
            "waiting": waiting,
            "stopped": stopped,
            "warnings": warnings or [],
        }
        path = Path(state_dir) / NAME
        try:
            lines = path.read_text().splitlines()
        except OSError:
            lines = []
        lines.append(json.dumps(entry))
        write_private(path, "\n".join(lines[-KEEP:]) + "\n")
    except Exception as exc:  # noqa: BLE001 - history must never break a run
        print(f"couldn't record run history ({type(exc).__name__})", file=sys.stderr)


def read(state_dir: Path, limit: int = 30) -> list[dict]:
    """Return recorded runs, newest first.

    Args:
        state_dir: The state directory.
        limit: Most runs to return.

    Returns:
        A list of run dicts; an unreadable file reads as ``[]`` and bad lines are skipped.
    """
    try:
        lines = (Path(state_dir) / NAME).read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    out: list[dict] = []
    for line in reversed(lines):
        if len(out) >= limit:
            break
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out
