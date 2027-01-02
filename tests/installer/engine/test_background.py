"""The background run: started, watched and read from outside.

Real processes, real locks and signals, a stand-in command (`background_standin.py`); no
installer flow runs. Secrets here are CANARY words, never key-shaped literals.
"""

import argparse
import contextlib
import dataclasses
import errno
import fcntl
import gc
import io
import json
import os
import pty
import shlex
import signal
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from installer import background, path_shim, ui
from installer.engine import bundle, history, pending, progress, verbs
from installer.errors import SetupError

ROOT = Path(__file__).resolve().parents[3]
STANDIN = str(Path(__file__).with_name("background_standin.py"))
LIMIT = 30.0
REAL_POPEN = subprocess.Popen
# The script beside this Python: `embeddington` may not be on the PATH yet.
OWN = shlex.quote(str(Path(sys.executable).with_name("embeddington")))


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
    # What is masked is what the test put there: not the clone's .env, nor this machine's.
    for name in set(os.environ) - {"PATH", "EMBEDDINGTON_HOME", "PYTEST_CURRENT_TEST"}:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(background, "_REPO_ROOT", tmp_path / "clone")

    class Recorded(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            ours.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    made = Runs(tmp_path, ctx_factory)
    yield made
    for proc in ours:
        proc.kill()  # does nothing to one already waited for
        proc.wait()
    # The rest have no Popen here. One that has one may have freed its number by now.
    for pid in set(made.pids()) - {proc.pid for proc in ours}:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def test_no_test_masks_with_this_machines_secrets(runs, tmp_path):
    assert background._REPO_ROOT == tmp_path / "clone"
    assert set(os.environ) <= {"PATH", "HOME", "EMBEDDINGTON_HOME", "PYTEST_CURRENT_TEST"}


def test_start_returns_while_the_run_goes_on(runs):
    doc = runs.start("wait")
    assert doc == {
        "schema": 1,
        "kind": "run-started",
        "flow": "install",
        "already_running": False,
        "log": str(runs.state / "run.log"),
        "check_with": f"{OWN} status --json",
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
    assert background.is_the_run(runs.state, {progress.ENV_VAR: done["result"]["progress"]})
    assert not background.is_the_run(runs.state, {})
    assert set(done) == {
        "go_on_with",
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


def _no_thread(monkeypatch, start=lambda: None):
    """Give `background` threads that only do ``start``, so nothing waits for the run."""
    thread = SimpleNamespace(start=start)
    monkeypatch.setattr(background, "threading", SimpleNamespace(Thread=lambda **_: thread))


def test_a_killed_run_reads_stopped(runs, monkeypatch):
    _no_thread(monkeypatch)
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
    for pid in runs.pids():  # the one left behind is not ours to wait for
        until(lambda: _ended(pid), "the run's own exit")
    assert runs.start("wait")["already_running"] is False


def _ended(pid):
    """True once the process is gone: the lock is freed a moment before that."""
    with contextlib.suppress(ChildProcessError):
        return os.waitpid(pid, os.WNOHANG) != (0, 0)
    return True


def test_a_killed_runs_child_writes_nothing_into_the_next(runs):
    def rounds():
        path = runs.box / "rounds"
        return int(path.read_text()) if path.exists() else 0

    runs.start("noisy")
    runs.up()
    until(lambda: rounds() >= 20, "the child writing")
    [first] = [int(p.name.split("-")[1]) for p in runs.box.glob("up-*")]
    os.kill(first, signal.SIGKILL)
    runs.over()
    (runs.box / "say").write_text("NEW the error that matters\n")
    runs.start("say", flow="update")
    runs.up(2)
    before = rounds()
    until(lambda: rounds() >= before + 2, "the old child writing on")
    going = runs.read()
    assert (going["last_line"], going["step"]) == ("NEW the error that matters", None)
    runs.go()
    done = runs.over()
    assert done["state"] == "finished" and done["result"]["kind"] == "install-result"
    assert done["last_line"] == "NEW the error that matters"


def test_a_start_leaves_no_warning_and_no_dead_process(runs, monkeypatch):
    # The fixture's Popen keeps every object, which hides the warning.
    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        background.start(runs.ctx(), "install", [sys.executable, STANDIN, "wait"])
        gc.collect()
    runs.up()
    runs.go()
    assert [str(w.message) for w in seen if w.category is ResourceWarning] == []
    [pid] = runs.pids()

    def gone():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    until(gone, "the run's process being waited for")
    (runs.box / f"pid-{pid}").unlink()  # gone, so its number may be someone else's


def test_a_run_counts_as_started_when_no_thread_can_wait_for_it(runs, monkeypatch):
    def full():
        raise RuntimeError("can't start new thread")

    _no_thread(monkeypatch, full)
    assert runs.start("wait")["already_running"] is False
    runs.up()
    assert runs.read()["state"] == "running"


@pytest.mark.parametrize("hidden", ["\x0f", "\u200b", "\x08"], ids=["shift", "zero-width", "bs"])
def test_dropping_a_character_does_not_put_a_secret_together(runs, secrets, hidden):
    (runs.box / "say").write_text(f"sent CANARY{hidden}ONE\n")
    runs.start("say")
    runs.up()
    assert runs.read()["last_line"] == "sent set (length 9)"


def _free(state):
    """True when no run holds the lock; asked directly, as `read` can't be from inside it."""
    fd = os.open(state / "background" / "run.lock", os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def test_a_final_state_never_comes_with_an_older_step_or_line(runs, monkeypatch):
    runs.start("turn")
    runs.up()
    ended = []

    def then_end(real):
        def looked(*args):
            seen = real(*args)
            if not ended:  # the run ends right after the first thing that is read
                ended.append(True)
                runs.go()
                until(lambda: _free(runs.state), "the run's end")
            return seen

        return looked

    for name in ("_step", "_last_line", "_outcome"):
        monkeypatch.setattr(background, name, then_end(getattr(background, name)))
    seen = runs.read()
    assert ended
    if seen["state"] != "running":
        assert (seen["step"], seen["last_line"]) == ("receipt", "late")
    after = runs.read()
    assert (after["state"], after["step"], after["last_line"]) == ("finished", "receipt", "late")


def test_half_a_result_reads_stopped(runs):
    runs.start("half")
    gone = runs.over()
    assert gone["state"] == "stopped" and gone["result"] is None and gone["finished_at"] is None


@pytest.mark.parametrize("umask", [0, 0o277], ids=["open", "tight"])
def test_files_are_private(runs, umask):
    place = runs.state / "background"
    place.mkdir(parents=True)
    names = ("run.lock", "result.json", "output.log", "progress.jsonl")
    for name in names:
        (place / name).write_text("")
        (place / name).chmod(0o644)
    place.chmod(0o755)
    before = os.umask(umask)
    try:
        runs.start("wait")
    finally:
        os.umask(before)
    assert background.folder(runs.state) == place
    assert place.stat().st_mode & 0o777 == 0o700
    assert [(place / name).stat().st_mode & 0o777 for name in names] == [0o600] * 4


@pytest.fixture
def secrets(runs, tmp_path, monkeypatch):
    """A clone and an environment that hold CANARY secrets."""
    root = tmp_path / "clone"
    (root / "consumer").mkdir(parents=True)
    (root / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARYONE\n")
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
    assert "free space" in caught.value.fix


def test_a_start_in_a_folder_that_cannot_lock_asks_for_a_local_disk(runs, monkeypatch):
    """Some network drives: the folder can be written and has room, and still nothing starts."""

    def no_locks(_fd, _how):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(background.fcntl, "flock", no_locks)
    with pytest.raises(SetupError) as caught:
        runs.start("wait")
    assert caught.value.code == "EMB-99" and "No locks available" in caught.value.friendly
    assert caught.value.fix == (
        f"Check that {runs.state} can be written, has free space and is on a local disk, then "
        "run it again."
    )


def test_a_program_that_cannot_start_says_so_and_holds_nothing(runs):
    program = str(runs.box / "no-such-program")
    with pytest.raises(SetupError) as caught:
        background.start(runs.ctx(), "install", [program])
    assert caught.value.code == "EMB-99" and caught.value.rerun
    assert program in caught.value.fix and "free space" not in caught.value.fix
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


def test_read_waits_for_a_start_that_has_the_lock_file_empty(runs, monkeypatch):
    """A start empties the file before it describes the run, holding the folder's lock."""
    place = background.folder(runs.state)
    (place / "run.lock").write_bytes(b"")
    gate = background._gate
    at_the_lock = threading.Event()

    @contextlib.contextmanager
    def watched(where, how):
        at_the_lock.set()
        with gate(where, how):
            yield

    monkeypatch.setattr(background, "_gate", watched)
    seen = []
    reader = threading.Thread(target=lambda: seen.append(runs.read()), daemon=True)
    with gate(place, fcntl.LOCK_EX):
        reader.start()
        until(lambda: at_the_lock.is_set() or seen, "the reader at the lock, or back")
        assert at_the_lock.is_set(), f"read answered during a start: {seen}"
        (place / "run.lock").write_text('{"flow": "install"}')
    reader.join(LIMIT)
    assert not reader.is_alive() and seen[0]["flow"] == "install"


def test_check_with_names_the_script_beside_this_python(runs, tmp_path, monkeypatch):
    """A first install links `embeddington` onto the PATH only at its end."""
    runs.start("wait")
    bin_dir = tmp_path / "my tools" / ".venv" / "bin"
    monkeypatch.setattr(sys, "executable", str(bin_dir / "python"))
    said = background.going(runs.state)["check_with"]
    assert shlex.split(said) == [str(bin_dir / "embeddington"), "status", "--json"]


def test_prepare_runs_under_the_held_lock_before_the_run(runs):
    seen = []

    def prepare(place):
        seen.append((place, _free(runs.state), runs.pids()))

    background.start(runs.ctx(), "install", [sys.executable, STANDIN, "wait"], prepare=prepare)
    assert seen == [(runs.state / "background", False, [])]
    runs.up()
    again = background.start(runs.ctx(), "install", [sys.executable], prepare=prepare)
    assert again["already_running"] is True and len(seen) == 1


@pytest.mark.parametrize("error", [RuntimeError, OSError])
def test_a_prepare_that_fails_starts_nothing_and_keeps_the_last_run(runs, error):
    def prepare(_place):
        raise error("no")

    def start():
        background.start(runs.ctx(), "update", [sys.executable, STANDIN, "wait"], prepare=prepare)

    expected = SetupError if error is OSError else error
    with pytest.raises(expected):
        start()
    assert runs.read() is None and runs.pids() == []

    runs.start("wait")
    runs.go()
    last = runs.over()
    with pytest.raises(expected):
        start()
    assert runs.read() == last and len(runs.pids()) == 1


def test_going_names_the_run_that_is_going_and_creates_nothing(runs):
    assert background.going(runs.state) is None
    assert not runs.state.exists()
    background.folder(runs.state)
    assert background.going(runs.state) is None
    assert list((runs.state / "background").iterdir()) == []

    first = runs.start("wait", flow="update")
    assert background.going(runs.state) == {**first, "already_running": True}
    runs.go()
    runs.over()
    assert background.going(runs.state) is None


# --- stop --------------------------------------------------------------------------------


def _asked(runs):
    """How many times the stand-in ``deaf`` was asked to end."""
    path = runs.box / "asked"
    return len(path.read_text()) if path.exists() else 0


def _described(runs, **changed):
    """Rewrite what ``run.lock`` says, in place: the lock is on this very file."""
    path = runs.state / "background" / "run.lock"
    doc = {k: v for k, v in {**json.loads(path.read_text()), **changed}.items() if v is not None}
    path.write_text(json.dumps(doc))


def test_stop_ends_the_run_and_says_which(runs):
    runs.start("steps", "graph:start", flow="update")
    runs.up()
    gone = background.stop(runs.state)
    assert (gone["flow"], gone["state"], gone["step"]) == ("update", "stopped", "graph")
    assert gone == runs.read()
    assert background.going(runs.state) is None
    assert runs.start("wait")["already_running"] is False


def test_stop_with_nothing_going_changes_and_creates_nothing(runs):
    assert background.stop(runs.state) is None
    assert not runs.state.exists()
    runs.start("wait")
    runs.go()
    last = runs.over()
    assert background.stop(runs.state) is None
    assert runs.read() == last


def test_stop_reaches_what_the_run_started_as_ctrl_c_does(runs):
    runs.start("family")
    runs.up()
    background.stop(runs.state)
    until((runs.box / "child-asked").exists, "the child being asked")


def test_a_run_that_ends_by_itself_meanwhile_keeps_its_result(runs):
    runs.start("ending")
    runs.up()
    gone = background.stop(runs.state)
    assert gone["state"] == "finished" and gone["result"]["kind"] == "install-result"


def test_a_run_that_does_not_end_in_time_says_so_and_is_asked_once(runs):
    runs.start("deaf", flow="update")
    runs.up()
    for _ in range(2):  # the second must not cut short how it cleans up
        with pytest.raises(SetupError) as caught:
            background.stop(runs.state, wait=0.3)
        assert "still ending" in caught.value.friendly and "update" in caught.value.friendly
        assert "0.3" not in caught.value.friendly
        assert "status" in caught.value.fix
    assert _asked(runs) == 1 and runs.read()["state"] == "running"
    runs.go()
    assert background.stop(runs.state)["state"] == "finished"


def test_two_stops_at_once_both_say_what_became_of_the_run(runs):
    runs.start("ending")
    runs.up()
    said = []
    threads = [
        threading.Thread(target=lambda: said.append(background.stop(runs.state))) for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(LIMIT)
    assert len(said) == 4
    assert {one["state"] for one in said if one is not None} == {"finished"}


def test_a_run_that_an_older_version_started_goes_on(runs):
    """It noted no process id."""
    runs.start("deaf")
    runs.up()
    _described(runs, pid=None)
    with pytest.raises(SetupError) as caught:
        background.stop(runs.state, wait=0.3)
    said = caught.value.friendly
    assert "it can't be told which process it is" in said and "still ending" not in said
    assert "One possible reason: an older version started it." in said
    assert _asked(runs) == 0 and runs.read()["state"] == "running"


@pytest.mark.parametrize("pid", [0, 1, -1, True, "7", 7.0, 2**40, "own", "child"])
def test_only_the_runs_own_process_is_ever_signalled(runs, monkeypatch, pid):
    """The file is in a private folder, but a number in it is still only a number."""
    runs.start("family")
    runs.up()
    [run] = [int(p.name.split("-")[1]) for p in runs.box.glob("up-*")]
    others = {"own": os.getpid(), "child": next(p for p in runs.pids() if p != run)}
    _described(runs, pid=others.get(pid, pid))
    sent = []
    monkeypatch.setattr(os, "killpg", lambda *args: sent.append(args))
    monkeypatch.setattr(os, "kill", lambda *args: sent.append(args))
    try:
        with pytest.raises(SetupError):
            background.stop(runs.state, wait=0.2)
        assert sent == []
    finally:
        monkeypatch.undo()


def test_a_number_in_a_file_of_a_run_that_is_over_is_not_signalled(runs, monkeypatch):
    runs.start("wait")
    runs.go()
    runs.over()
    other = subprocess.Popen(["sleep", "60"], start_new_session=True)
    _described(runs, pid=other.pid)
    assert background.stop(runs.state) is None and other.poll() is None


def test_a_run_that_starts_right_after_the_stopped_one_is_left_alone(runs, monkeypatch):
    runs.start("wait", flow="install")
    runs.up()
    real, begun = time.sleep, []

    def sleep(seconds):
        """Between two looks, the first run ends and another one starts."""
        if not begun:
            begun.append(1)
            until(lambda: background.going(runs.state) is None, "the first run's end")
            runs.start("deaf", flow="update")
            runs.up(2)
        real(seconds)

    monkeypatch.setattr(background.time, "sleep", sleep)
    gone = background.stop(runs.state, wait=5)
    if begun:
        assert (gone["flow"], gone["state"]) == ("install", None)
        assert _asked(runs) == 0 and runs.read()["flow"] == "update"


def test_a_state_folder_that_cannot_be_read_is_not_taken_for_no_run(runs):
    runs.start("wait")
    runs.up()
    place = runs.state / "background"
    place.chmod(0)
    try:
        if os.geteuid() == 0:
            pytest.skip("root reads everything")
        with pytest.raises(SetupError):
            background.stop(runs.state)
    finally:
        place.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_lock_that_cannot_be_opened_is_not_taken_for_no_run(runs):
    runs.start("wait")
    runs.up()
    lock = runs.state / "background" / "run.lock"
    lock.chmod(0)
    try:
        with pytest.raises(SetupError) as caught:
            background.stop(runs.state)
    finally:
        lock.chmod(0o600)
    assert caught.value.code == "EMB-99" and "run.lock" in caught.value.friendly
    assert _asked(runs) == 0 and runs.read()["state"] == "running"


def test_a_run_whose_files_go_while_it_ends_was_still_asked_to_stop(runs, monkeypatch):
    runs.start("deaf")
    runs.up()
    lock = runs.state / "background" / "run.lock"
    monkeypatch.setattr(background.time, "sleep", lambda _s: lock.unlink(missing_ok=True))
    gone = background.stop(runs.state, wait=5)
    assert (gone["flow"], gone["state"]) == ("install", None)


@pytest.mark.parametrize(
    "flow, copy, how",
    [
        ("update", False, "update --background"),
        ("install", True, "install --answers {copy} --background"),
        ("install", False, "install"),
    ],
)
def test_a_stopped_run_says_how_to_go_on(runs, flow, copy, how):
    runs.start("wait", flow=flow)
    runs.up()
    assert runs.read()["go_on_with"] is None
    path = runs.state / "background" / "answers.json"
    if copy:
        path.write_text("{}")
    gone = background.stop(runs.state)
    assert gone["go_on_with"] == f"{OWN} " + how.format(copy=shlex.quote(str(path)))


def test_a_real_update_that_is_stopped_closes_its_step_and_is_in_the_history(runs):
    env = {"EMBEDDINGTON_HOME": str(runs.state), "HOME": str(runs.box)}
    command = [sys.executable, "-m", "tests.installer.engine.stopped_run", "update", "json"]
    background.start(runs.ctx(env=env), "update", command)
    until(lambda: runs.read()["last_line"] == "ready", "the step")
    gone = background.stop(runs.state)
    assert (gone["flow"], gone["state"], gone["step"]) == ("update", "stopped", "stack")
    assert gone["last_line"] == "Stopped. Run it again when you're ready."
    [entry] = history.read(runs.state)
    assert (entry["flow"], entry["stopped"]) == ("update", True)


# --- a change that a person approves beside it ---------------------------------------------


def _approved(ctx):
    """Approve ``fake-thing`` in ``ctx``, as the app does."""
    proposal = pending.propose(ctx, "fake-thing", {"a": "1"}, why="w")
    prepared = pending.prepare_approval(ctx, proposal.id)
    return proposal, lambda: pending.apply_prepared(ctx, prepared)


@pytest.mark.parametrize("flow", ["install", "update"])
def test_nothing_is_approved_beside_a_run(runs, fake, flow):
    ctx = runs.ctx(interactive=True)
    proposal, apply = _approved(ctx)
    runs.start("wait", flow=flow)
    runs.up()
    with pytest.raises(SetupError) as err:
        apply()
    assert err.value.code == "EMB-94"
    assert f"An {flow} is running in the background. Nothing was changed." in err.value.friendly
    assert path_shim.own_command("stop", "--background") in err.value.fix
    assert path_shim.own_command("status") in err.value.fix
    assert fake.applied == [] and pending.get(ctx, proposal.id) == proposal  # it still waits
    runs.go()
    runs.over()
    assert apply().status == "applied"


def test_the_approve_command_says_so_and_leaves_it_waiting(runs, fake):
    ctx = dataclasses.replace(runs.ctx(interactive=True), input_fn=lambda *_: "y")
    proposal, _ = _approved(ctx)
    runs.start("wait")
    runs.up()
    code = verbs.approve_verb(argparse.Namespace(id=proposal.id, json=False), ctx)
    assert code == 1 and "EMB-94" in ctx.console.file.getvalue()
    assert fake.applied == [] and pending.get(ctx, proposal.id).status == "pending"


def test_a_run_is_not_in_its_own_way(runs):
    """In a real process that `start` started, which holds the lock while it approves."""
    runs.start("approve")
    until(lambda: (runs.box / "approved").exists(), "the run's own approval")
    assert runs.read()["state"] == "running"
    assert (runs.box / "approved").read_text() == "applied"


def test_an_approval_goes_on_where_a_run_cannot_be_told(runs, fake):
    """As in the app: a person is there, and a change of releases still has its own lock."""
    (runs.state / "background").mkdir(parents=True)
    (runs.state / "background" / "run.lock").symlink_to("run.lock")
    _, apply = _approved(runs.ctx(interactive=True))
    assert apply().status == "applied"


# --- how wide its output is -----------------------------------------------------------------


@pytest.fixture
def printed(runs, secrets):
    """The lines of a run that printed headings, a long value and an error card."""
    value = "a-long-folder-name/" * 12
    (runs.box / "say").write_text(f"kept in {value} with password=CANARY{'TWO' * 60} at the end")
    runs.start("look", env={"COLUMNS": "40"})  # the terminal it was started from
    runs.up()
    lines = background.tail_lines(background.place_in(runs.state) / "output.log")
    return SimpleNamespace(lines=lines, value=value)


def test_a_runs_long_values_are_whole_and_masked(printed, runs):
    [line] = [line for line in printed.lines if printed.value in line]
    assert line.endswith("at the end") and "CANARY" + "TWO" * 60 in line
    shown = bundle._mask_markdown(bundle._background_run(runs.state, []), [])
    assert printed.value in shown and "CANARY" not in shown and "TWO" not in shown


def test_a_runs_headings_and_card_borders_stay_short(printed):
    """A line across the whole width would fill what is read of the output with dashes."""
    assert [len(line) for line in printed.lines if "Local stack" in line or "Receipt" in line] == [
        80,
        80,
    ]
    top = next(n for n, line in enumerate(printed.lines) if line.startswith("╭"))
    card = printed.lines[top:]
    assert card[-1].startswith("╰") and all(line[0] == line[-1] == "│" for line in card[1:-1])
    assert {len(line) for line in card} == {len("It is off. " * 20) + 4}


def test_the_last_line_of_a_run_that_ends_in_a_card_is_words(printed, runs):
    assert runs.read()["last_line"].endswith("#emb-21")


def test_a_terminals_card_still_fills_it():
    for width in (80, 300):
        out = Console(file=io.StringIO(), width=width)
        ui.show_error(out, SetupError("EMB-21", "Off.", "Start it."))
        ui.rule(out, "Local stack")
        assert {len(line) for line in out.file.getvalue().splitlines()} == {width}
