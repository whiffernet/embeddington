"""Closing the terminal while the app has a run going stops the run, and leaves no orphan.

A real terminal (a pty), the real app on it and a real child: the run is in a session of its
own, so the system's own signal for a closed terminal never reaches it.
"""

import contextlib
import os
import pty
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.installer.tui.test_flows import _gone

ROOT = Path(__file__).resolve().parents[3]


def _pids(path, names, within=20.0):
    """The pids in the file, by name, once every one of ``names`` is there."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        lines = path.read_text().splitlines() if path.exists() else []
        found = {name: int(pid) for name, pid in (line.split() for line in lines)}
        if set(names) <= set(found):
            return found
        time.sleep(0.05)
    pytest.fail(f"never started: {lines}")


@pytest.mark.parametrize(
    ("how", "mode"),
    [("closed", "sleep"), ("closed", "stubborn"), ("killed", "sleep")],
    ids=["closed", "closed-and-the-run-ignores-it", "killed"],
)
def test_a_closed_terminal_stops_the_run(tmp_path, how, mode):
    names = ["child", "grandchild"] if mode == "sleep" else ["child"]
    ours, theirs = pty.openpty()
    env = {
        **{k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL")},
        "HOME": str(tmp_path / "home"),
        "EMBEDDINGTON_HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
        "TERM": "xterm-256color",
    }
    app = subprocess.Popen(
        [sys.executable, "-m", "tests.installer.tui.closed_terminal", str(tmp_path), mode],
        cwd=ROOT,
        env=env,
        stdin=theirs,
        stdout=theirs,
        stderr=theirs,
        start_new_session=True,
        preexec_fn=_take_terminal,
    )
    os.close(theirs)
    reader = subprocess.Popen(["cat"], stdin=ours, stdout=subprocess.DEVNULL)  # drains the screen
    pids = {}
    try:
        pids = _pids(tmp_path / "pids", ["app", *names])
        if how == "killed":
            os.kill(pids["app"], signal.SIGTERM)
            assert app.wait(15) == 128 + signal.SIGTERM
        else:
            reader.kill()
            reader.wait()
            os.close(ours)
            ours = None
            app.wait(15)  # what it exits with says nothing: there is nowhere left to write to
        assert all(_gone(pids[name]) for name in names)
    finally:
        reader.kill()
        reader.wait()
        if ours is not None:
            os.close(ours)
        if app.poll() is None:
            app.kill()
            app.wait()
        for pid in pids.values():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def _take_terminal():
    """Make the terminal on stdin the new session's own, so closing it is noticed."""
    import fcntl
    import termios

    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
