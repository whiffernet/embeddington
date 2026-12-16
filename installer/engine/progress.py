"""Step events and the progress file: how a run tells the app which frame it is on.

The installer's install and update flows report each step as it starts and ends. A caller
that wants to watch (the terminal app's bowling scoreboard, a later stage) sets
``EMBEDDINGTON_PROGRESS_FILE``; `from_env` then returns a callback that appends one JSON
line per event to that file (mode 0600). Without the variable the callback does nothing.
Progress is a courtesy: nothing here ever raises into a flow, and an unwritable file
degrades to a no-op after at most one line on stderr.

Install steps are the scoreboard's ten frames (`INSTALL_STEPS`):

    check    preflight and its gate
    docker   the container runtime
    stack    env, password, compose up, wait
    graph    the import and the release cards
    prove    proof of life
    record   the update record
    claude   Claude wiring
    updates  the nightly schedule
    command  the install path and the ``embeddington`` command
    receipt  the receipt

Update steps (`UPDATE_STEPS`) follow the headings of the update flow:

    code     git pull, dependency re-sync, consumer/.env (everything before "Local stack")
    stack    the containers
    graph    the import and the release cards
    claude   Claude wiring, the handshake and the Desktop offer
    updates  the nightly schedule
    command  the install path and the ``embeddington`` command
    receipt  the receipt

States (`STATES`): ``start`` when a step begins; ``done``, ``skipped`` or ``failed`` when
it ends (``failed`` carries the EMB code as detail); ``waiting`` in place of ``done`` when
the step ended by proposing a change for a person to approve.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

INSTALL_STEPS = (
    "check",
    "docker",
    "stack",
    "graph",
    "prove",
    "record",
    "claude",
    "updates",
    "command",
    "receipt",
)
UPDATE_STEPS = ("code", "stack", "graph", "claude", "updates", "command", "receipt")
STATES = ("start", "done", "skipped", "failed", "waiting")
ENV_VAR = "EMBEDDINGTON_PROGRESS_FILE"

StepCallback = Callable[[str, str, "str | None"], None]


def _noop(step: str, state: str, detail: str | None = None) -> None:
    """The callback used when no progress file is asked for."""


class ProgressFile:
    """An append-only JSON-lines file of step events.

    Attributes:
        path: The file.
    """

    def __init__(self, path: Path):
        self.path = Path(path)

    def reset(self) -> None:
        """Truncate the file (creating it, and its folder, when missing), mode 0600.

        Raises:
            OSError: When the file cannot be written.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)

    def emit(
        self,
        step: str,
        state: str,
        detail: str | None = None,
        *,
        now: Callable[[], datetime],
    ) -> None:
        """Append one event as a single line: ``{"step", "state", "detail", "at"}``.

        Args:
            step: The step name (one of `INSTALL_STEPS` or `UPDATE_STEPS`).
            state: One of `STATES`.
            detail: A short note (the EMB code on ``failed``), or None.
            now: Returns the current time.

        Raises:
            OSError: When the file cannot be written.
        """
        line = json.dumps(
            {"step": step, "state": state, "detail": detail, "at": now().isoformat()},
            ensure_ascii=False,
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)

    def read(self) -> list[dict]:
        """Every complete event so far; a torn or unreadable line is skipped.

        Returns:
            The events, oldest first. An absent file reads as no events.
        """
        try:
            text = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        events = []
        for line in text.splitlines():
            try:
                doc = json.loads(line)
            except ValueError:
                continue
            if isinstance(doc, dict) and "step" in doc and "state" in doc:
                events.append(doc)
        return events


def from_env(env: Mapping[str, str], *, now: Callable[[], datetime]) -> StepCallback:
    """The step callback for this run: a progress file when one is asked for, else a no-op.

    The file is reset when the callback is made, so it holds this run only. Any failure to
    write degrades the callback to a no-op, with at most one line on stderr: progress never
    breaks a flow.

    Args:
        env: The environment (reads ``EMBEDDINGTON_PROGRESS_FILE``).
        now: Returns the current time.

    Returns:
        ``callback(step, state, detail=None)``; it never raises.
    """
    raw = env.get(ENV_VAR)
    if not raw:
        return _noop
    target = ProgressFile(Path(raw))
    dead = []

    def warn(exc: Exception) -> None:
        if not dead:
            dead.append(True)
            note = f"embeddington: can't write the progress file ({exc.__class__.__name__})"
            print(note, file=sys.stderr)

    try:
        target.reset()
    except Exception as exc:  # noqa: BLE001 - progress must never break a run
        warn(exc)

    def callback(step: str, state: str, detail: str | None = None) -> None:
        if dead:
            return
        try:
            target.emit(step, state, detail, now=now)
        except Exception as exc:  # noqa: BLE001
            warn(exc)

    return callback
