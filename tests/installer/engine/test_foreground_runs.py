"""A run in a terminal or in the app holds a lock for its whole life, as a background run does.

Real processes and real locks: a run hangs in a step (`stopped_run.py`), and everything else
looks at it from outside.
"""

import fcntl
import json
import os
import signal
import sys
from types import SimpleNamespace

import pytest

from installer import background, cli
from installer.engine import history, pending, progress
from installer.errors import SetupError
from tests.installer.engine.test_background import runs  # noqa: F401 - a fixture
from tests.installer.engine.test_stopped_runs import start  # noqa: F401 - a fixture
from tests.installer.test_cli import ALL_GOOD, Recorder, make_deps
from tests.installer.test_uninstall_beside_a_run import console, held, never, untouched
from tests.installer.uninstall_box import Box

SAID = {"install": "An install is already running", "update": "An update is already running"}


def refused(state, env=None):
    """What a change is told beside the run, or None when it may go on."""
    try:
        background.refuse_beside(state, env or {}, untouched="Nothing was changed.")
    except SetupError as err:
        assert err.code == "EMB-94" and "Nothing was changed." in err.friendly
        assert "stop --background" not in err.fix and "Ctrl-C" in err.fix
        return err.friendly
    return None


@pytest.mark.parametrize("flow", ["install", "update"])
def test_a_change_is_refused_beside_it_and_a_killed_one_blocks_nothing(start, tmp_path, flow):  # noqa: F811
    proc = start(flow)
    assert SAID[flow] in refused(tmp_path)
    assert background.going(tmp_path) is None  # it isn't in the background
    assert background.read(tmp_path) is None and background.stop(tmp_path) is None
    proc.send_signal(signal.SIGKILL)
    proc.wait()
    assert refused(tmp_path) is None


def test_it_is_over_when_it_is_stopped(start, tmp_path):  # noqa: F811
    proc = start("install")
    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=10)
    assert refused(tmp_path) is None


def test_a_second_run_starts_nothing_and_leaves_no_history(start, tmp_path, monkeypatch):  # noqa: F811
    start("install")
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path))
    rec, told = Recorder(state=ALL_GOOD), []
    assert cli.main(["--update", "--yes"], deps=make_deps(rec), on_error=told.append) == 1
    assert [err.code for err in told] == ["EMB-94"] and SAID["install"] in told[0].friendly
    assert rec.order == ["state"] and history.read(tmp_path) == []


def test_no_run_starts_in_the_background_beside_it(start, tmp_path, ctx_factory):  # noqa: F811
    start("update")
    ctx, prepared = ctx_factory(env={"EMBEDDINGTON_HOME": str(tmp_path)}), []
    with pytest.raises(SetupError) as err:
        background.start(ctx, "install", [sys.executable, "-c", ""], prepare=prepared.append)
    assert err.value.code == "EMB-94" and SAID["update"] in err.value.friendly
    assert prepared == [] and not (tmp_path / "background" / "result.json").exists()


def test_none_starts_in_a_terminal_beside_one_in_the_background(runs):  # noqa: F811
    runs.start("wait")
    runs.up()
    with pytest.raises(SetupError) as err, background.in_front(runs.state, {}, "update"):
        pytest.fail("it ran")
    assert err.value.code == "EMB-94" and "in the background" in err.value.friendly


def test_the_background_run_is_not_in_its_own_way(tmp_path):
    env = {progress.ENV_VAR: str(tmp_path / "background" / "progress.jsonl")}
    with background.in_front(tmp_path, env, "install"):
        assert refused(tmp_path, env) is None


def test_a_run_may_approve_and_run_inside_itself(tmp_path):
    with background.in_front(tmp_path, {}, "install"):
        with background.in_front(tmp_path, {}, "update"):
            assert refused(tmp_path) is None
        assert refused(tmp_path) is None


def test_an_uninstall_removes_nothing_beside_it(tmp_path):
    box = Box(tmp_path)
    lock = held(box.state / "background" / "terminal.lock", '{"flow": "install"}')
    with lock, pytest.raises(SetupError) as err:
        box.uninstall(console(), True, True, never)
    assert err.value.code == "EMB-94" and "Nothing was removed" in err.value.friendly
    assert SAID["install"] in err.value.friendly and untouched(box)


def test_an_approval_waits_beside_it(start, tmp_path, ctx_factory):  # noqa: F811
    ctx = ctx_factory(env={"EMBEDDINGTON_HOME": str(tmp_path)}, interactive=True)
    waiting = pending.propose(ctx, "path-entry", {}, why="")
    prepared = pending.prepare_approval(ctx, waiting.id)
    start("install")
    with pytest.raises(SetupError) as err:
        pending.apply_prepared(ctx, prepared)
    assert err.value.code == "EMB-94"
    assert [p.id for p in pending.list_proposals(ctx)] == [waiting.id]


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")
def test_a_folder_that_cannot_be_written_stops_no_run(tmp_path):
    tmp_path.chmod(0o500)
    try:
        with background.in_front(tmp_path, {}, "install"):
            pass
    finally:
        tmp_path.chmod(0o700)


def test_a_run_from_answers_holds_it_from_the_plan_to_the_last_step(tmp_path, ctx_factory):
    """Its last work comes after the wizard: packages for Claude, and the schedule."""
    from installer.engine import plan, verbs

    ctx, seen = ctx_factory(env={"EMBEDDINGTON_HOME": str(tmp_path)}), []

    def free():
        with open(tmp_path / "background" / "terminal.lock") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        return True

    def look(what, answer):
        return lambda *_args, **_how: seen.append((what, free())) or answer

    result = {"receipt": [], "exit_code": 0}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(verbs, "_checked_answers", look("answers", ({}, {})))
        patch.setattr(plan, "apply_install", look("run", result))
        args = SimpleNamespace(answers=None, answer=[], json=False)
        assert verbs.install_answers_verb(args, ctx) == 0
    assert seen == [("answers", False), ("run", False)] and free()


def test_a_run_from_answers_asks_nothing_beside_another(start, tmp_path, ctx_factory, capfd):  # noqa: F811
    from installer.engine import verbs

    start("update")
    ctx = ctx_factory(env={"EMBEDDINGTON_HOME": str(tmp_path)})
    args = SimpleNamespace(answers=None, answer=["runtime=use"], json=True)
    assert verbs.install_answers_verb(args, ctx) == 1
    assert json.loads(capfd.readouterr().out)["error"]["code"] == "EMB-94"
    assert pending.list_proposals(ctx) == []
