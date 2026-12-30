"""The uninstall's questions on a real terminal, right after the app was on it.

A pty, the real app in it, and the command that follows; the machine is made up. The child's
environment is made from scratch and its first act is a guard (see ``uninstall_terminal.py``).
"""

import fcntl
import json
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest

from tests.installer.tui.test_closed_terminal import _take_terminal
from tests.installer.uninstall_box import QUESTIONS, READS

ROOT = Path(__file__).resolve().parents[3]
CHILD = "tests.installer.tui.uninstall_terminal"
ASKED = re.compile(r"\[y/N\] $|to confirm: $")
FIRST = "Stop and remove the containers (docker compose down)? [y/N] "
CLOSED = "The app has closed. It finishes what it was still reading, then the questions start."
SCREEN_ON, SCREEN_OFF = "\x1b[?1049h", "\x1b[?1049l"


def plain(text):
    """``text`` without the codes that move, colour or switch."""
    return re.sub(r"\x1b(\[[0-9;?<>=]*[a-zA-Z]|[()][A-Z0-9]|[=>78])", "", text)


class Terminal:
    """A terminal with the child on it, read and typed at from here."""

    def __init__(self, folder, mode):
        self.folder, self.shown = folder, ""
        self.ours, theirs = pty.openpty()
        fcntl.ioctl(theirs, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 100, 0, 0))
        env = {
            "HOME": str(folder / "home"),
            "EMBEDDINGTON_HOME": str(folder / "state"),
            "EMBEDDINGTON_BANNER_SHOWN": "1",
            "LANG": "C.UTF-8",
            "PATH": str(folder / "no-programs"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(ROOT),
            "TERM": "xterm-256color",
        }
        self.child = subprocess.Popen(
            [sys.executable, "-m", CHILD, str(folder), mode],
            cwd=ROOT,
            env=env,
            stdin=theirs,
            stdout=theirs,
            stderr=theirs,
            start_new_session=True,
            preexec_fn=_take_terminal,
        )
        os.close(theirs)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        if self.child.poll() is None:
            self.child.kill()
        self.child.wait()
        os.close(self.ours)

    def after_the_app(self):
        """What a person reads below the app, once its screen is gone."""
        return plain(self.shown.rpartition(SCREEN_OFF)[2])

    def until(self, done, within=25.0):
        """Read the screen until ``done()``, or fail with what is on it."""
        deadline = time.monotonic() + within
        while not done():
            if time.monotonic() > deadline:
                pytest.fail(f"not in time; the terminal has: {self.after_the_app()[-1500:]!r}")
            if not self._read():  # the child is ending
                self.child.wait(10)
                assert done(), self.after_the_app()[-1500:]

    def _read(self):
        """Take in what is new on the screen; False once nobody has the terminal open."""
        if not select.select([self.ours], [], [], 0.05)[0]:
            return True
        try:
            new = os.read(self.ours, 65536)
        except OSError:
            return False
        self.shown += new.decode("utf-8", "replace")
        return bool(new)

    def question(self):
        """Wait for the next question; returns what is shown so far."""
        asked = len(self.after_the_app())
        self.until(lambda: ASKED.search(self.after_the_app()[asked:] or ""))
        return self.after_the_app()

    def type(self, text):
        """Type ``text``."""
        os.write(self.ours, text.encode())

    def let_the_reading_end(self):
        """End what the app still reads in the mode ``slow``."""
        Path(f"{self.folder}.go-on").touch()

    def end(self):
        """Wait for the end; returns the exit code and the child's report."""
        self.until(lambda: self.child.poll() is not None)
        while self._read():
            pass
        refused = self.folder / "refused"
        assert not refused.exists(), refused.read_text()
        return self.child.returncode, json.loads((self.folder / "report.json").read_text())


def answer_all(terminal, words):
    """Give one answer to each question; returns the text below the app at the end."""
    for word in words:
        terminal.question()
        terminal.type(word + "\n")
    terminal.end()
    return terminal.after_the_app()


def waits_for_the_reading(terminal):
    """The terminal says why nothing happens yet, and says nothing more for half a second."""
    terminal.until(lambda: CLOSED in terminal.after_the_app())
    quiet = time.monotonic() + 0.5
    terminal.until(lambda: time.monotonic() > quiet)
    assert terminal.after_the_app().strip() == CLOSED


@pytest.mark.parametrize("reach, said", [("program", "os.exec"), ("file", "os.remove")])
def test_the_childs_guard_ends_it_before_anything_real(tmp_path, reach, said):
    with Terminal(tmp_path, reach) as terminal:
        terminal.until(lambda: terminal.child.poll() is not None)
        assert terminal.child.returncode == 97
        assert (tmp_path / "refused").read_text().startswith(said)


def test_after_the_app_the_first_question_shows_what_is_typed(tmp_path):
    with Terminal(tmp_path, "app") as terminal:
        shown = terminal.question()
        assert shown.endswith(FIRST) and "Uninstall — the manifest" in shown
        assert terminal.shown.count(SCREEN_ON) == terminal.shown.count(SCREEN_OFF) == 1
        terminal.type("nope")
        terminal.until(lambda: terminal.after_the_app().endswith(FIRST + "nope"))
        terminal.type("\n")
        for _ in range(QUESTIONS - 1):
            terminal.question()
            terminal.type("\n")
        code, report = terminal.end()
        assert code == 0 and "Removed: nothing" in terminal.after_the_app()
    assert report["questions"] == QUESTIONS
    assert report["echo"] and report["lines"] and report["ctrl_z"]
    assert report["same_files"] and report["deleted"] == [] and report["strangers"] == []
    assert all(call.startswith(tuple(READS)) for call in report["calls"])


def test_a_reading_the_app_still_had_is_over_at_the_first_question(tmp_path):
    with Terminal(tmp_path, "slow") as terminal:
        waits_for_the_reading(terminal)
        terminal.let_the_reading_end()
        shown = terminal.question()
        assert shown.endswith(FIRST) and shown.count(CLOSED) == 1
        for _ in range(QUESTIONS):
            terminal.type("\n")
        code, report = terminal.end()
        assert "ended late" not in terminal.shown
    assert code == 0 and report["held"] == report["let_go"] > 0
    assert report["reading"] == 0 and report["echo"] and report["questions"] == QUESTIONS
    assert report["same_files"] and report["deleted"] == [] and report["strangers"] == []


@pytest.mark.parametrize("early", ["y\n", "y", "y\ny\ndelete\n"])
def test_what_is_typed_during_the_wait_answers_no_question(tmp_path, early):
    with Terminal(tmp_path, "slow") as terminal:
        waits_for_the_reading(terminal)
        terminal.type(early)
        there = early.replace("\n", "\r\n")
        terminal.until(lambda: terminal.after_the_app().endswith(there))
        terminal.let_the_reading_end()
        shown = terminal.question()
        assert shown.endswith(FIRST)
        quiet = time.monotonic() + 0.5
        terminal.until(lambda: time.monotonic() > quiet)
        assert terminal.after_the_app() == shown  # it still waits for an answer
        for _ in range(QUESTIONS):
            terminal.type("\n")
        code, report = terminal.end()
        assert code == 0 and "Removed: nothing" in terminal.after_the_app()
    assert report["questions"] == QUESTIONS and report["same_files"] and report["deleted"] == []
    assert report["strangers"] == []


def test_ctrl_c_while_the_app_finishes_its_reading_asks_nothing(tmp_path):
    with Terminal(tmp_path, "slow") as terminal:
        waits_for_the_reading(terminal)
        terminal.type("\x03")
        terminal.until(lambda: "Stopped." in terminal.after_the_app())
        terminal.let_the_reading_end()
        code, report = terminal.end()
        assert code == 130 and "Uninstall — the manifest" not in terminal.after_the_app()
    assert report["questions"] == 0 and report["same_files"] and report["deleted"] == []


def test_ctrl_c_at_the_first_question_ends_it_with_everything_there(tmp_path):
    with Terminal(tmp_path, "app") as terminal:
        terminal.question()
        time.sleep(0.3)  # Python misses a signal that comes just before it starts to read
        terminal.type("\x03")
        code, report = terminal.end()
        assert code == 130 and "Stopped." in terminal.after_the_app()
    assert report["questions"] == 1 and report["same_files"] and report["deleted"] == []


def test_the_terminal_shows_what_the_typed_command_shows(tmp_path):
    words = ["n", "", "no", "n", "yes"]
    with Terminal(tmp_path, "app") as terminal:
        from_the_app = answer_all(terminal, words)
    with Terminal(tmp_path, "command") as terminal:
        typed = answer_all(terminal, words)
    assert from_the_app.split() == [*CLOSED.split(), *typed.split()]
