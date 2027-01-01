"""What the app says and does beside an install or update that it didn't start itself.

`beside_run` is the one question to ask before something that writes starts: it gives the
sentence that says why not now, or None. `installer.tui.review` asks it for every approval,
so a screen that opens a review needn't. `ended_text` says what became of a run once it is over.
"""

from __future__ import annotations

from typing import Any

from installer.tui.bridge import BridgeError, one_line

STOP_BACKGROUND = "embeddington stop --background"


def _flow(run: dict) -> str:
    return str(run.get("flow"))


def background_text(run: dict) -> str:
    """Say that a run is going in the background, where it is and how to stop it.

    Args:
        run: Its ``flow``, and the ``step``, ``number`` and ``of`` when they are known.

    Returns:
        Two sentences for the person.
    """
    called = {"install": "An install", "update": "An update"}.get(_flow(run), "A run")
    at = ""
    if isinstance(run.get("number"), int):
        at = f", step {run['number']} of {run.get('of')} ({one_line(run.get('step'), limit=20)})"
    return f"{called} is running in the background{at}. To stop it: {STOP_BACKGROUND}"


def beside_run(bridge: Any) -> str | None:
    """Look now whether an install or update goes on, in the background or in a terminal.

    Only a lock and a small file are read. One may have started since a tab was read, so ask
    this right before the change.

    Args:
        bridge: The `installer.tui.bridge.Bridge` (or a demo double).

    Returns:
        The sentence about the run that is going. None when none is, or that can't be told.
    """
    try:
        going = bridge.background_run()
        return bridge.run_in_front() if going is None else background_text(going)
    except BridgeError:
        return None


def ended_text(run: dict) -> str:
    """Say what became of a run in the background that is over.

    Args:
        run: The status document's ``run``: its ``flow``, ``state``, ``result``, ``log`` and
            ``go_on_with``.

    Returns:
        One or two sentences for the person.
    """
    flow = _flow(run)
    called = f"The {flow if flow in ('install', 'update') else 'run'} in the background"
    log = f"Its log: {one_line(run.get('log') or 'unknown', limit=300)}"
    if run.get("state") == "stopped":
        go_on = run.get("go_on_with")
        on = f"To go on with it: {one_line(go_on, limit=300)}" if go_on else log
        return f"{called} stopped before it finished. {on}"
    found = run.get("result")
    result = found if isinstance(found, dict) else {}
    if run.get("state") != "finished" or not result:
        return f"{called} is over. How it ended can't be told. {log}"
    if result.get("error") or result.get("ok") is False:
        errors = result.get("errors")
        first = result.get("error") or (errors[0] if isinstance(errors, list) and errors else None)
        if not isinstance(first, dict) or not first.get("summary"):
            return f"{called} failed. {log}"
        why = f"{first.get('code')}: {first['summary']}"
        return f"{called} failed. {one_line(why, limit=300)}"
    waits = " Something waits for you: see Pending." if result.get("exit_code") == 3 else ""
    return f"{called} has finished.{waits}"
