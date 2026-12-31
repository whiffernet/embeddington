"""An uninstall while something else changes the same install: it stops before it removes anything.

The runs are locks that the test holds itself: `flock` tells two open files apart, also in one
process. No program starts, and what is uninstalled is the made-up machine of `uninstall_box`.
"""

import contextlib
import fcntl
import io
import json

import pytest
from rich.console import Console

from installer import cli, path_shim
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.test_cli import ALL_GOOD, Recorder, make_deps
from tests.installer.uninstall_box import DELETE_DATA, Box

pytestmark = pytest.mark.usefixtures("nothing_real")

STOP = path_shim.own_command("stop", "--background")
STATUS = path_shim.own_command("status")
DONE = RunResult(0, "", "")
REMOVES = {DELETE_DATA: DONE, "docker volume rm": DONE, "docker compose down": DONE}
CHANGES = ("docker volume rm", "docker compose down", "claude mcp remove", "crontab /")


@contextlib.contextmanager
def held(path, text=""):
    """Hold the lock at ``path``, as a run does."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    with open(path) as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def background_run(box, flow="install"):
    return held(box.state / "background" / "run.lock", json.dumps({"flow": flow, "pid": 1}))


def other_change(box):
    return held(box.state / "install.lock")


def never():
    raise AssertionError("asked a question")


def console():
    return Console(file=io.StringIO(), width=300)


def untouched(box):
    changed = [call for call in box.run.calls if call.startswith(CHANGES)]
    return changed == [] and box.deleted == [] and box.run.strangers == []


UNATTENDED = [(True, False), (True, True)]


@pytest.mark.parametrize(("yes", "really"), [(False, False), *UNATTENDED])
@pytest.mark.parametrize("flow", ["install", "update"])
def test_a_background_run_stops_it_before_it_asks_or_looks(tmp_path, yes, really, flow):
    box = Box(tmp_path)
    with background_run(box, flow), pytest.raises(SetupError) as err:
        box.uninstall(console(), yes, really, never)
    assert err.value.code == "EMB-94"
    assert f"An {flow} is running in the background" in err.value.friendly
    assert "Nothing was removed" in err.value.friendly
    assert STOP in err.value.fix and STATUS in err.value.fix
    assert box.run.calls == [] and untouched(box)


@pytest.mark.parametrize(("yes", "really"), [(False, False), *UNATTENDED])
def test_a_change_in_another_terminal_stops_it_too(tmp_path, yes, really):
    box = Box(tmp_path)
    with other_change(box), pytest.raises(SetupError) as err:
        box.uninstall(console(), yes, really, never)
    assert err.value.code == "EMB-94" and "Nothing was removed" in err.value.friendly
    assert STOP not in err.value.fix  # that one isn't in the background
    assert box.run.calls == [] and untouched(box)


@pytest.mark.parametrize("lock", [background_run, other_change])
@pytest.mark.parametrize("said", [["y"], ["n", "n", "delete"], ["n", "n", "n", "n", "delete"]])
def test_one_that_starts_during_the_questions_stops_the_first_removal(tmp_path, lock, said):
    """The first yes is about the containers, the data, or the clone: each is a first removal."""
    box = Box(tmp_path)
    answers = iter(said)
    with contextlib.ExitStack() as stack:

        def answer():
            reply = next(answers)
            if reply != "n":
                stack.enter_context(lock(box))
            return reply

        with pytest.raises(SetupError) as err:
            box.uninstall(console(), False, False, answer)
    assert err.value.code == "EMB-94" and "Nothing was removed" in err.value.friendly
    assert untouched(box)


@pytest.mark.parametrize("really", [False, True])
def test_one_that_starts_while_an_unattended_one_looks_around_stops_it(tmp_path, really):
    box = Box(tmp_path, {**REMOVES, "docker compose ps": RunResult(0, "arango\nqdrant\n", "")})
    with contextlib.ExitStack() as stack:
        real, begun = box.run, []

        def run(cmd, **how):
            if cmd[:3] == ["docker", "volume", "ls"] and not begun:
                begun.append(stack.enter_context(background_run(box)))
            return real(cmd, **how)

        run.calls, run.strangers = real.calls, real.strangers
        box.run = run
        with pytest.raises(SetupError) as err:
            box.uninstall(console(), True, really, never)
    assert err.value.code == "EMB-94" and untouched(box)


def test_locks_that_nobody_holds_stop_nothing(tmp_path):
    box = Box(tmp_path, REMOVES)
    with background_run(box), other_change(box):
        pass
    said = iter(["y", "y", "delete", "y", "delete"])
    assert box.uninstall(console(), False, False, lambda: next(said)) == 0
    assert DELETE_DATA in box.run.calls and str(box.state) in box.deleted


def test_looking_leaves_nothing_behind(tmp_path):
    box = Box(tmp_path)
    box.uninstall(console(), False, False, lambda: "n")
    assert sorted(p.name for p in box.state.iterdir()) == [".cursor"]


def unreadable(box):
    """Locks that can't be opened, whoever runs the tests: links that lead to themselves."""
    (box.state / "background").mkdir()
    (box.state / "background" / "run.lock").symlink_to("run.lock")


@pytest.mark.parametrize("really", [False, True])
def test_unattended_it_stops_where_that_cannot_be_told(tmp_path, really):
    box = Box(tmp_path)
    unreadable(box)
    with pytest.raises(SetupError) as err:
        box.uninstall(console(), True, really, never)
    assert err.value.code == "EMB-94" and "can't tell whether" in err.value.friendly
    assert "without --yes" in err.value.fix  # so an uninstall is still possible
    assert box.run.calls == [] and untouched(box)


@pytest.mark.parametrize("name", ["install.lock", "background/run.lock"])
def test_a_person_may_go_on_where_that_cannot_be_told(tmp_path, name):
    box = Box(tmp_path, REMOVES)
    (box.state / name).parent.mkdir(exist_ok=True)
    (box.state / name).symlink_to("install.lock" if name == "install.lock" else "run.lock")
    said, screen = iter(["y", "y", "y", "delete", "y", "delete"]), console()
    assert box.uninstall(screen, False, False, lambda: next(said)) == 0
    assert "can't tell whether" in screen.file.getvalue()
    assert next(said, "none left") == "none left"  # asked once, not again at the first removal
    assert DELETE_DATA in box.run.calls


@pytest.mark.parametrize(("yes", "really"), [(False, False), *UNATTENDED])
def test_a_lock_that_is_held_counts_also_beside_one_that_cannot_be_read(tmp_path, yes, really):
    box = Box(tmp_path)
    unreadable(box)
    with other_change(box), pytest.raises(SetupError) as err:
        box.uninstall(console(), yes, really, never)
    assert "Another embeddington change is running" in err.value.friendly
    assert box.run.calls == [] and untouched(box)


@pytest.mark.parametrize("no", ["", "n"])
def test_where_that_cannot_be_told_the_default_is_to_stop(tmp_path, no):
    box = Box(tmp_path)
    unreadable(box)
    said = iter([no])
    with pytest.raises(SetupError) as err:
        box.uninstall(console(), False, False, lambda: next(said))
    assert err.value.code == "EMB-94" and "Nothing was removed" in err.value.friendly
    assert box.run.calls == [] and untouched(box)


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (["--uninstall"], []),
        (["--uninstall", "--yes"], []),
        (["--uninstall", "--yes", "--really-delete-data"], []),
        ([], ["x"]),  # the wizard's menu
    ],
)
def test_every_way_in_ends_with_the_card_and_exit_code_1(tmp_path, monkeypatch, argv, said):
    box = Box(tmp_path)
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(box.state))
    deps, answers, screen = make_deps(Recorder(state=ALL_GOOD)), iter(said), console()
    deps["run_uninstall"] = box.uninstall
    with background_run(box):
        code = cli.main(argv, deps=deps, console=screen, input_fn=lambda: next(answers))
    assert code == 1
    assert "EMB-94" in screen.file.getvalue() and STOP in screen.file.getvalue()
    assert box.run.calls == [] and untouched(box)
