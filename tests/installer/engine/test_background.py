"""The background run: started, watched and read from outside.

Real processes, real locks and signals, a stand-in command (`background_standin.py`); no
installer flow runs. Secrets here are CANARY words, never key-shaped literals.
"""

import contextlib
import fcntl
import json
import os
import pty
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from installer import background
from installer.errors import SetupError

ROOT = Path(__file__).resolve().parents[3]
STANDIN = str(Path(__file__).with_name("background_standin.py"))
LIMIT = 30.0


def until(found, what):
    """Return the first truthy ``found()``, waiting as long as a busy machine needs."""
    deadline = time.monotonic() + LIMIT
    while time.monotonic() < deadline:
        value = found()
        if value:
            return value
        time.sleep(0.02)
    pytest.fail(f"never happened: {what}")


class Runs:
    """One test's runs: its context, its folder, and the end of every process in it."""

    def __init__(self, tmp_path, ctx_factory):
        self.box = tmp_path / "box"
        self.box.mkdir()
        self.make = ctx_factory
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(ROOT),
            "STANDIN_DIR": str(self.box),
        }
        self.state = tmp_path / "state"

    def ctx(self, *, interactive=False, env=None):
        return self.make(interactive=interactive, env={**self.env, **(env or {})})

    def start(self, mode, *args, flow="install", **kw):
        return background.start(self.ctx(**kw), flow, [sys.executable, STANDIN, mode, *args])

    def read(self):
        return background.read(self.state)

    def up(self, count=1):
        """Wait until ``count`` stand-ins are in their wait."""
        until(lambda: len(list(self.box.glob("up-*"))) >= count, f"{count} run(s) up")

    def pids(self):
        return [int(p.name.split("-")[1]) for p in self.box.glob("pid-*")]

    def go(self):
        (self.box / "go").touch()

    def over(self):
        """Wait until no run holds the lock, and return what `read` says then."""
        return until(lambda: (r := self.read())["state"] != "running" and r, "the run's end")

    def starter(self, *args, **popen):
        """A process of its own that starts a run, as a second terminal would."""
        env = {**self.env, "HOME": str(self.box), "EMBEDDINGTON_HOME": str(self.state)}
        return subprocess.Popen(
            [sys.executable, STANDIN, "start", *args], cwd=ROOT, env=env, **popen
        )

    def started(self, count):
        files = until(
            lambda: len(found := list(self.box.glob("started-*.json"))) >= count and found,
            f"{count} start(s)",
        )
        return [json.loads(f.read_text()) for f in files]


@pytest.fixture
def runs(tmp_path, ctx_factory, monkeypatch):
    """The test's runs; whatever a test started is killed, by its pid, when it ends."""
    ours = []

    class Recorded(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            ours.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    made = Runs(tmp_path, ctx_factory)
    yield made
    for pid in made.pids():
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
    for proc in ours:
        proc.kill()  # does nothing to one already waited for
        proc.wait()


def test_start_returns_while_the_run_goes_on(runs):
    doc = runs.start("wait")
    assert doc == {
        "schema": 1,
        "kind": "run-started",
        "flow": "install",
        "already_running": False,
        "log": str(runs.state / "run.log"),
        "check_with": "embeddington status --json",
    }
    going = runs.read()
    assert going["state"] == "running" and going["flow"] == "install"
    assert going["started_at"] == "2026-12-05T12:00:00+00:00"
    assert going["finished_at"] is None and going["result"] is None
    assert going["log"] == str(runs.state / "run.log")
    runs.go()
    done = runs.over()
    assert done["state"] == "finished" and done["finished_at"].endswith("+00:00")
    assert done["result"]["kind"] == "install-result"
    assert done["result"]["own_session"] is True
    assert done["result"]["progress"] == str(runs.state / "background" / "progress.jsonl")
    assert set(done) == {
        "flow",
        "state",
        "step",
        "number",
        "of",
        "started_at",
        "finished_at",
        "last_line",
        "log",
        "result",
    }


def test_the_run_gets_nothing_that_is_typed(runs):
    read_end, write_end = os.pipe()
    os.write(write_end, b"yes\n")
    os.close(write_end)
    mine = os.dup(0)
    try:
        os.dup2(read_end, 0)
        runs.start("wait")
    finally:
        os.dup2(mine, 0)
        os.close(mine)
        os.close(read_end)
    runs.go()
    assert runs.over()["result"]["stdin"] == ""


@pytest.mark.parametrize(
    ("interactive", "env", "actor"),
    [(True, {}, "app"), (False, {}, None), (True, {"CLAUDECODE": "1"}, None)],
    ids=["a-person", "unattended", "claude-code"],
)
def test_the_history_will_name_who_started_it(runs, interactive, env, actor):
    runs.start("wait", interactive=interactive, env=env)
    runs.go()
    assert runs.over()["result"]["actor"] == actor


def test_a_second_start_starts_nothing_and_names_the_run_that_is_going(runs):
    runs.start("wait", flow="update")
    runs.up()
    second = runs.start("wait", flow="install")
    assert second["already_running"] is True and second["flow"] == "update"
    assert second["kind"] == "run-started"
    runs.go()
    assert runs.over()["flow"] == "update"
    assert len(runs.pids()) == 1


def test_two_starts_at_once_make_one_run(runs):
    starters = [runs.starter() for _ in range(2)]
    until(lambda: len(list(runs.box.glob("ready-*"))) == 2, "both starters")
    (runs.box / "go-start").touch()
    for proc in starters:
        assert proc.wait(LIMIT) == 0
    docs = runs.started(2)
    assert sorted(d["already_running"] for d in docs) == [False, True]
    assert [d["flow"] for d in docs] == ["install", "install"]
    runs.up()
    runs.go()
    assert runs.over()["state"] == "finished"
    assert len(runs.pids()) == 1


def test_looking_at_a_run_does_not_get_in_a_starts_way(runs, monkeypatch):
    runs.start("wait")
    runs.go()
    runs.over()
    looking = threading.Event()
    real = fcntl.flock

    def slow(fd, how):
        real(fd, how)
        if how == fcntl.LOCK_SH | fcntl.LOCK_NB:
            looking.set()
            time.sleep(0.5)  # a reader caught while it looks

    monkeypatch.setattr(fcntl, "flock", slow)
    reader = threading.Thread(target=runs.read)
    reader.start()
    assert looking.wait(LIMIT)
    doc = runs.start("wait", flow="update")
    reader.join()
    assert doc["already_running"] is False


def test_the_run_outlives_its_terminal(runs):
    ours, theirs = pty.openpty()
    try:
        shell = runs.starter(
            "hold",
            stdin=theirs,
            stdout=theirs,
            stderr=theirs,
            start_new_session=True,
            preexec_fn=_take_terminal,
        )
        os.close(theirs)
        (runs.box / "go-start").touch()
        runs.started(1)
        runs.up()
        os.close(ours)
        ours = None
        assert shell.wait(LIMIT) == -signal.SIGHUP  # the terminal did close on it
    finally:
        if ours is not None:
            os.close(ours)
    runs.go()
    assert runs.over()["state"] == "finished"


def _take_terminal():
    """Make the terminal on stdin the new session's own, so closing it is noticed."""
    import termios

    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def test_a_killed_run_reads_stopped(runs):
    runs.start("wait")
    runs.up()
    [pid] = runs.pids()
    os.kill(pid, signal.SIGKILL)  # not waited for: its process id stays taken
    gone = runs.over()
    assert gone["state"] == "stopped" and gone["flow"] == "install"
    assert gone["finished_at"] is None and gone["result"] is None


def test_the_next_start_after_a_stop_works(runs):
    runs.start("steps", "graph:start", flow="install")
    runs.up()
    [first] = runs.pids()
    os.kill(first, signal.SIGKILL)
    runs.over()
    assert runs.start("wait", flow="update")["already_running"] is False
    runs.up(2)
    going = runs.read()
    assert (going["state"], going["flow"], going["step"]) == ("running", "update", None)
    runs.go()
    assert runs.over()["state"] == "finished"


def test_nothing_of_the_last_run_is_read_for_the_next(runs):
    (runs.box / "say").write_text("an old line\n")
    runs.start("say")
    runs.go()
    assert runs.over()["last_line"] == "an old line"
    (runs.box / "go").unlink()
    runs.start("wait", flow="update")
    runs.up(2)
    for pid in runs.pids():
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
    gone = runs.over()
    assert (gone["state"], gone["flow"]) == ("stopped", "update")
    assert gone["result"] is None and gone["last_line"] is None


def test_what_a_run_leaves_behind_does_not_hold_the_lock(runs):
    runs.start("leave")
    assert runs.over()["state"] == "finished"
    assert len(runs.pids()) == 2
    for pid in runs.pids():
        with contextlib.suppress(ChildProcessError):
            if os.waitpid(pid, os.WNOHANG) == (0, 0):
                pytest.fail("the run itself is still going")
    assert runs.start("wait")["already_running"] is False


def test_half_a_result_reads_stopped(runs):
    runs.start("half")
    gone = runs.over()
    assert gone["state"] == "stopped" and gone["result"] is None and gone["finished_at"] is None


def test_files_are_private(runs):
    place = runs.state / "background"
    place.mkdir(parents=True)
    names = ("run.lock", "result.json", "output.log", "progress.jsonl")
    for name in names:
        (place / name).write_text("")
        (place / name).chmod(0o644)
    place.chmod(0o755)
    before = os.umask(0)
    try:
        runs.start("wait")
    finally:
        os.umask(before)
    assert background.folder(runs.state) == place
    assert place.stat().st_mode & 0o777 == 0o700
    assert [(place / name).stat().st_mode & 0o777 for name in names] == [0o600] * 4


@pytest.fixture
def secrets(tmp_path, monkeypatch):
    """A clone and an environment that hold CANARY secrets."""
    root = tmp_path / "clone"
    (root / "consumer").mkdir(parents=True)
    (root / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARYONE\n")
    monkeypatch.setattr(background, "_REPO_ROOT", root)
    monkeypatch.setenv("SOME_API_KEY", "CANARYTHREE")


def test_the_last_line_has_no_secret(runs, secrets):
    (runs.box / "say").write_text(
        "first\n\x1b[31msent CANARY\x1b[0mONE and CANARYTHREE\x1b]0;t\x07"
        " password=CANARYTWO\n\n  \n"
    )
    runs.start("say")
    runs.up()
    assert runs.read()["last_line"] == (
        "sent set (length 9) and set (length 11) password=set (length 9)"
    )


def test_a_long_last_line_is_cut_after_it_is_masked(runs, secrets):
    (runs.box / "say").write_text("x" * 195 + " CANARYONE " + "y" * 300 + "\r")
    runs.start("say")
    runs.up()
    line = runs.read()["last_line"]
    assert len(line) == 200 and "CAN" not in line


def test_the_end_of_an_enormous_line_is_not_shown(runs, secrets):
    """Its start, which says what the rest is, is not read."""
    (runs.box / "say").write_text("before\npassword=" + "CANARYTWO" * 20000)
    runs.start("say")
    runs.up()
    assert runs.read()["last_line"] is None


def test_a_secret_in_the_result_is_masked(runs, secrets):
    runs.start("wait", env={"EMBEDDINGTON_ACTOR": "CANARYONE"})
    runs.go()
    assert runs.over()["result"]["actor"] == "set (length 9)"


@pytest.mark.parametrize(
    ("events", "step", "number", "of"),
    [
        (["check:start", "check:done", "docker:start", "graph:start"], "graph", 4, 10),
        (["check:start", "graph:start", "graph:done"], "graph", 4, 10),
        (["code:start", "stack:start", "graph:start"], "graph", 3, 7),
        (["code:start", "stack:start"], "stack", 2, 7),
        (["strange:start"], "strange", None, None),
        (["check:start", "strange:start"], "strange", None, 10),
    ],
)
def test_step_and_number_for_install_and_update(runs, events, step, number, of):
    runs.start("steps", *events)
    runs.up()
    going = runs.read()
    assert (going["step"], going["number"], going["of"]) == (step, number, of)


def test_a_start_that_cannot_write_says_so(runs):
    runs.state.write_text("a file where the folder should be")
    with pytest.raises(SetupError) as caught:
        runs.start("wait")
    assert caught.value.code == "EMB-99"


def test_a_program_that_cannot_start_says_so_and_holds_nothing(runs):
    with pytest.raises(SetupError):
        background.start(runs.ctx(), "install", [str(runs.box / "no-such-program")])
    assert runs.read()["state"] == "stopped"
    assert runs.start("wait")["already_running"] is False


def test_read_never_raises(runs, monkeypatch):
    assert runs.read() is None
    assert not runs.state.joinpath("background").exists()
    place = background.folder(runs.state)
    assert runs.read() is None

    (place / "run.lock").write_bytes(b"\xff\xfe not a description")
    (place / "progress.jsonl").write_bytes(b'\xff\n[1]\n{"step": [], "state": "start"}\n')
    (place / "result.json").write_text("[" * 100_000)
    (place / "output.log").mkdir()
    odd = runs.read()
    assert odd["state"] == "stopped" and odd["log"] == str(runs.state / "run.log")
    assert [odd[k] for k in ("flow", "step", "number", "of", "started_at", "last_line")] == (
        [None] * 6
    )

    (place / "progress.jsonl").write_text("[" * 100_000)
    nested = runs.read()
    assert (nested["state"], nested["step"]) == ("stopped", None)

    (place / "run.lock").write_text('{"flow": 3, "started_at": []}')
    assert (runs.read()["flow"], runs.read()["started_at"]) == (None, None)

    def broken(*_a):
        raise OSError("no")

    monkeypatch.setattr(fcntl, "flock", broken)
    unknown = runs.read()
    assert unknown["state"] is None and unknown["result"] is None
