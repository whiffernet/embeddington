"""The uninstall's questions on a real terminal, right after the app was on it.

A pty, the real app in it, and the command that follows; the machine is made up. The child's
environment is made from scratch and its first act is a guard (see ``uninstall_terminal.py``).
"""

import contextlib
import fcntl
import json
import os
import pty
import re
import select
import signal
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
CLOSED = "The app has closed. The questions start once its last readings have ended."
SCREEN_ON, SCREEN_OFF = "\x1b[?1049h", "\x1b[?1049l"
# A shell with the child as its job. Ctrl-Z stops the job, and the shell brings it back.
SHELL = ["/bin/bash", "--noprofile", "--norc", "-c", 'set -m; "$@"; echo stopped; fg', "-"]


def plain(text):
    """``text`` without the codes that move, colour or switch."""
    return re.sub(r"\x1b(\[[0-9;?<>=]*[a-zA-Z]|[()][A-Z0-9]|[=>78])", "", text)


class Terminal:
    """A terminal with the child on it, read and typed at from here."""

    def __init__(self, folder, mode, shell=()):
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
            [*shell, sys.executable, "-m", CHILD, str(folder), mode],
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
        # A child that a failed test leaves behind could keep a processor busy for good.
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            pid = int((self.folder / "pid").read_text())
            if os.getsid(pid) == self.child.pid:  # still ours, also behind a shell
                os.kill(pid, signal.SIGKILL)
        if self.child.poll() is None:
            self.child.kill()
        self.child.wait()
        if self.ours is not None:
            os.close(self.ours)

    def close_the_window(self):
        """Hang up, as a terminal does when its window is closed."""
        os.close(self.ours)
        self.ours = None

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
        """Wait for the next question, and a moment as a person would; returns what is shown.

        A key in the instant between a question and the reading of its answer is dropped.
        """
        asked = len(self.after_the_app())
        self.until(lambda: ASKED.search(self.after_the_app()[asked:] or ""))
        time.sleep(0.2)
        return self.after_the_app()

    def type(self, text):
        """Type ``text``."""
        os.write(self.ours, text.encode())

    def let_it_go_on(self):
        """End what the child waits for in the modes ``slow`` and ``listing``."""
        Path(f"{self.folder}.go-on").touch()

    def end(self, within=25.0):
        """Wait for the end; returns the exit code and the child's report."""
        self.until(lambda: self.child.poll() is not None, within)
        deadline = time.monotonic() + within  # a program left behind keeps the terminal open
        while self._read():
            assert time.monotonic() < deadline, "somebody still has the terminal open"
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


def waits_after_quitting(terminal):
    """The app is off the screen, and the terminal says nothing for half a second."""
    terminal.until(lambda: SCREEN_OFF in terminal.shown)
    quiet = time.monotonic() + 0.5
    terminal.until(lambda: time.monotonic() > quiet)
    assert terminal.after_the_app().strip() == ""


def waits_for_the_list(terminal):
    """The command has started, and is still looking at what there is."""
    terminal.until(lambda: "Uninstall — the manifest" in terminal.after_the_app())
    quiet = time.monotonic() + 0.5
    terminal.until(lambda: time.monotonic() > quiet)
    assert terminal.after_the_app().rstrip().endswith("─")


@pytest.mark.parametrize(
    "reach, said", [("program", "os.exec"), ("file", "os.remove"), ("cut", "os.truncate")]
)
def test_the_childs_guard_ends_it_before_anything_real(tmp_path, reach, said):
    outside = Path(f"{tmp_path}.outside")
    outside.write_text("kept")
    with Terminal(tmp_path, reach) as terminal:
        terminal.until(lambda: terminal.child.poll() is not None)
        assert terminal.child.returncode == 97
        assert (tmp_path / "refused").read_text().startswith(said)
    assert outside.read_text() == "kept"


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
        terminal.let_it_go_on()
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
@pytest.mark.parametrize(
    "mode, waits", [("slow", waits_for_the_reading), ("listing", waits_for_the_list)]
)
def test_what_is_typed_before_the_first_question_answers_none(tmp_path, mode, waits, early):
    with Terminal(tmp_path, mode) as terminal:
        waits(terminal)
        terminal.type(early)
        there = early.replace("\n", "\r\n")
        terminal.until(lambda: terminal.after_the_app().endswith(there))
        terminal.let_it_go_on()
        shown = terminal.question()
        assert shown.endswith(FIRST)
        quiet = time.monotonic() + 0.5
        terminal.until(lambda: time.monotonic() > quiet)
        assert terminal.after_the_app() == shown  # it still waits for an answer
        terminal.type("\n" * QUESTIONS)  # from here on, a quick answer counts
        code, report = terminal.end()
        assert code == 0 and "Removed: nothing" in terminal.after_the_app()
    assert report["questions"] == QUESTIONS and report["same_files"] and report["deleted"] == []
    assert report["strangers"] == []


@pytest.mark.parametrize(
    "mode, waits", [("slow", waits_for_the_reading), ("quit", waits_after_quitting)]
)
def test_a_window_closed_while_the_app_finishes_its_reading_ends_it(tmp_path, mode, waits):
    with Terminal(tmp_path, mode) as terminal:
        waits(terminal)
        terminal.close_the_window()
        terminal.let_it_go_on()
        terminal.child.wait(10)
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["held"] == report["let_go"] > 0 and report["questions"] == 0
    assert report["same_files"] and report["deleted"] == [] and report["calls"] == []


@pytest.mark.skipif(not os.access(SHELL[0], os.X_OK), reason="needs a shell with jobs")
def test_ctrl_z_and_fg_while_the_app_finishes_its_reading_leave_the_questions(tmp_path):
    with Terminal(tmp_path, "slow", SHELL) as terminal:
        waits_for_the_reading(terminal)
        terminal.type("\x1a")
        terminal.until(lambda: "stopped" in terminal.after_the_app())
        terminal.let_it_go_on()
        assert terminal.question().endswith(FIRST)
        terminal.type("\n" * QUESTIONS)
        code, report = terminal.end()
        assert code == 0 and "Removed: nothing" in terminal.after_the_app()
        assert terminal.shown.count(SCREEN_ON) == terminal.shown.count(SCREEN_OFF) == 1
    assert report["questions"] == QUESTIONS and report["echo"] and report["lines"]
    assert report["same_files"] and report["deleted"] == [] and report["strangers"] == []


def test_ctrl_c_while_the_app_finishes_its_reading_asks_nothing(tmp_path):
    with Terminal(tmp_path, "slow") as terminal:
        waits_for_the_reading(terminal)
        terminal.type("\x03")
        terminal.until(lambda: "Stopped." in terminal.after_the_app())
        terminal.let_it_go_on()
        code, report = terminal.end()
        assert code == 130 and "Uninstall — the manifest" not in terminal.after_the_app()
    assert report["questions"] == 0 and report["same_files"] and report["deleted"] == []


def test_ctrl_c_at_the_first_question_ends_it_with_everything_there(tmp_path):
    with Terminal(tmp_path, "app") as terminal:
        terminal.question()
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
