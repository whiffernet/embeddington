"""The real app on a terminal, with a run going, for the test that closes the terminal.

Usage: ``closed_terminal.py FOLDER MODE``. MODE is ``sleep`` or ``stubborn``, as in
``fake_flow.py``. Writes ``app PID`` and the run's own lines (``child PID`` and, for ``sleep``,
``grandchild PID``) to ``FOLDER/pids``, the last once the run is going. The bridge is the demo's, so
nothing real is read.
"""

import asyncio
import os
import sys
from pathlib import Path

from installer.tui import flows
from installer.tui.app import EmbeddingtonApp
from installer.tui.demo import FakeBridge
from installer.tui.flows import FlowRunner

folder, mode = Path(sys.argv[1]), sys.argv[2]


def note(line):
    """Add a line to the file the test reads."""
    with open(folder / "pids", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def on_ready(app):
    """Start the fake flow that hangs, as soon as the app shows."""
    app.going = asyncio.ensure_future(
        app.flows.run([mode], on_line=note, on_step=lambda _event: None)
    )


# Not a subclass: Textual looks for the app's stylesheet next to the class.
EmbeddingtonApp.on_ready = on_ready
flows.STOP_GRACE = 0.5  # what a run that doesn't listen gets before it is killed
note(f"app {os.getpid()}")
fake = Path(__file__).with_name("fake_flow.py")
runner = FlowRunner([sys.executable, str(fake)], dict(os.environ), folder / "state")
app = EmbeddingtonApp(FakeBridge(), runner)
app.run()
raise SystemExit(app.return_code or 0)
