"""What the app started only to read ends with the app, however that ends (issue 271).

A real terminal, the real ``embeddington`` command, the real bridge and real programs. The
``docker`` they start is a script of the test's own, on a PATH that holds nothing else: it starts
a helper, says so, and hangs for two minutes. The rest of the machine is made up
(``uninstall_terminal.py``).
"""

import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.installer.tui.test_closed_terminal import _pids
from tests.installer.tui.test_uninstall_terminal import CLOSED, FIRST, Terminal
from tests.installer.uninstall_box import QUESTIONS

# Three seconds is the aim, and a busy computer gets more. A reading's own limit is 30 seconds.
SOON = 12.0
HANGS = """#!/bin/sh
{first}
/bin/sleep 120 &
echo "helper $!" >> "{folder}/pids"
echo "program $$" >> "{folder}/pids"
: > "{folder}/hanging"
wait
"""
DEAF = "trap '' TERM"  # for the helper too: what is ignored stays ignored


def a_docker(folder, first=":"):
    """Put a ``docker`` that hangs in the only folder on the child's PATH."""
    script = folder / "no-programs" / "docker"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(HANGS.format(folder=folder, first=first))
    script.chmod(0o755)
    return script


@pytest.fixture
def hanging(tmp_path):
    """A folder with that ``docker``, and a stranger of the same name that has to live on."""
    stranger_folder = tmp_path / "stranger"
    stranger = subprocess.Popen([a_docker(stranger_folder)], start_new_session=True)
    folder = tmp_path / "ours"
    a_docker(folder)
    try:
        strangers = _pids(stranger_folder / "pids", ["program", "helper"])
        yield folder
        assert stranger.poll() is None and not is_gone(strangers["helper"])
    finally:
        for place in (folder, stranger_folder):
            with contextlib.suppress(FileNotFoundError):
                for line in (place / "pids").read_text().splitlines():
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(int(line.split()[1]), signal.SIGKILL)
        stranger.wait()


def is_gone(pid):
    """Whether the process has ended; one that only waits to be noticed has."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    with contextlib.suppress(OSError):  # no /proc on a Mac
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] == "Z"
    return False


def reading(terminal):
    """Wait until the program and its helper run; returns their pids."""
    terminal.until(lambda: (terminal.folder / "hanging").exists())
    return _pids(terminal.folder / "pids", ["program", "helper"])


def all_gone(terminal, pids):
    """Both are gone soon, and nothing was started after them."""
    deadline = time.monotonic() + SOON
    while not all(is_gone(pid) for pid in pids.values()):
        assert time.monotonic() < deadline, "a reading outlived the app"
        time.sleep(0.02)
    assert len((terminal.folder / "pids").read_text().splitlines()) == 2


@pytest.mark.parametrize("first", [":", DEAF], ids=["listens", "deaf"])
@pytest.mark.parametrize("how", ["quit", "closed", "killed"])
def test_a_reading_ends_with_the_app(hanging, how, first):
    a_docker(hanging, first)
    with Terminal(hanging, "hang") as terminal:
        pids = reading(terminal)
        if how == "closed":
            terminal.close_the_window()
            terminal.child.wait(SOON)
        else:
            if how == "quit":
                terminal.type("q")
            else:
                terminal.child.send_signal(signal.SIGTERM)
            code, _report = terminal.end(SOON)
            assert code == (0 if how == "quit" else 128 + signal.SIGTERM)
            assert terminal.after_the_app().strip() == ""
        all_gone(terminal, pids)


def test_the_uninstall_asks_at_once_and_still_reads_for_itself(hanging):
    with Terminal(hanging, "hang-uninstall") as terminal:
        pids = reading(terminal)
        terminal.until(lambda: CLOSED in terminal.after_the_app())
        terminal.until(lambda: terminal.after_the_app().endswith(FIRST), SOON)
        all_gone(terminal, pids)
        for _ in range(QUESTIONS):
            terminal.type("\n")
        code, report = terminal.end()
    assert code == 0 and report["questions"] == QUESTIONS and report["reading"] == 0
    assert "docker volume ls -q" in report["calls"], report["calls"]
    assert report["deleted"] == [] and report["strangers"] == []


def test_ctrl_c_while_the_app_waits_ends_it_at_once_and_so_may_a_second(hanging):
    """The program would have a minute to end by itself here."""
    a_docker(hanging, DEAF)
    with Terminal(hanging, "hang-slowly") as terminal:
        pids = reading(terminal)
        terminal.until(lambda: (hanging / "waiting").exists())
        terminal.until(lambda: CLOSED in terminal.after_the_app())
        terminal.type("\x03")
        terminal.until(lambda: "Stopped." in terminal.after_the_app(), SOON)
        with contextlib.suppress(OSError):  # it may have ended already
            terminal.type("\x03")
        terminal.until(lambda: terminal.child.poll() is not None, SOON)
        assert terminal.child.returncode in (130, -signal.SIGINT)
        said = terminal.after_the_app()
        assert "Traceback" not in said and "Exception" not in said and "manifest" not in said
        all_gone(terminal, pids)


@pytest.mark.parametrize("how", ["closed", "ctrl-c"])
def test_a_reading_ends_with_the_status_command(hanging, how):
    with Terminal(hanging, "status") as terminal:
        pids = reading(terminal)
        if how == "closed":
            terminal.close_the_window()
            terminal.child.wait(SOON)  # its exit code says nothing: it had nowhere to write to
        else:
            terminal.type("\x03")
            code, _report = terminal.end(SOON)
            assert code == 130 and "Stopped." in terminal.shown
            assert "Traceback" not in terminal.shown
        all_gone(terminal, pids)
