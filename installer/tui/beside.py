"""What the app says and does beside an install or update that goes on in the background.

`beside_run` is the one question to ask before something that writes starts: it gives the
sentence that says why not now, or None. `installer.tui.review` asks it for every approval,
so a screen that opens a review needn't.
"""

from __future__ import annotations

from typing import Any

from installer.tui.bridge import BridgeError, one_line

STOP_BACKGROUND = "embeddington stop --background"


def background_text(run: dict) -> str:
    """Say that a run is going in the background, where it is and how to stop it.

    Args:
        run: Its ``flow``, and the ``step``, ``number`` and ``of`` when they are known.

    Returns:
        Two sentences for the person.
    """
    called = {"install": "An install", "update": "An update"}.get(str(run.get("flow")), "A run")
    at = ""
    if isinstance(run.get("number"), int):
        at = f", step {run['number']} of {run.get('of')} ({one_line(run.get('step'), limit=20)})"
    return f"{called} is running in the background{at}. To stop it: {STOP_BACKGROUND}"


def beside_run(bridge: Any) -> str | None:
    """Look now whether an install or update goes on in the background.

    Only a lock and a small file are read. One may have started since a tab was read, so ask
    this right before the change.

    Args:
        bridge: The `installer.tui.bridge.Bridge` (or a demo double).

    Returns:
        `background_text` of the run that is going. None when none is, or that can't be told.
    """
    try:
        going = bridge.background_run()
    except BridgeError:
        return None
    return None if going is None else background_text(going)
