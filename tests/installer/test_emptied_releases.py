"""The trap of #266: two releases are held, the first is gone, and neither store is empty.

Everything here goes through the production steps (`cli._production_deps`), with the real store
writers on fake clients. No total shows what is missing, so each release has to be asked after.
"""

import io
import json
from types import SimpleNamespace

import pytest
from rich.console import Console

from consumer import writers
from installer import cli, status
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun
from tests.installer.engine.test_release_changes import sized_stack
from tests.installer.test_cli import ALL_GOOD, Recorder, make_deps
from tests.releases import fixtures as fx


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """``(stack, deps)``: an install that holds a and b, and the steps that look at it."""
    stack = sized_stack(tmp_path, "a", "b")
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(stack.state_dir))
    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text(f"ARANGO_ROOT_PASSWORD={fx.CANARY}\n")
    for cls, writer in (
        (writers.QdrantConsumerWriter, stack.qdrant),
        (writers.ArangoConsumerWriter, stack.arango),
    ):
        monkeypatch.setattr(cls, "connect", classmethod(lambda _cls, *_a, _w=writer, **_k: _w))

    def run(cmd, **_how):
        listing = list(cmd)[:3] == ["docker", "compose", "ps"]
        return RunResult(0, "qdrant\narango\nembed\n" if listing else "", "")

    real = cli._production_deps(tmp_path, SimpleNamespace(), run)
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps.update({name: real[name] for name in ("detect_state", "proof_of_life")})
    return stack, deps


def _lose_a(stack):
    points = stack.qclient.points
    for key in [k for k, p in points.items() if p["payload"]["release"] == "a"]:
        del points[key]
    assert stack.qdrant.point_count() and stack.arango.entity_count()


def _status(deps, stack):
    env = {"PATH": "", "EMBEDDINGTON_HOME": str(stack.state_dir)}
    run = FakeRun([RunResult(0, "v1.2.3\n", "")])
    root = stack.root
    return status.collect_status(
        deps, run=run, repo_root=root, env=env, home=root, platform="linux"
    )


def _check(deps, capsys):
    code = cli.main(["--check", "--json"], console=Console(file=io.StringIO()), deps=deps)
    rows = json.loads(capsys.readouterr().out)["rows"]
    return code, next(row for row in rows if row["name"] == "stores")


def test_the_proof_of_life_names_the_release_that_is_gone(machine):
    stack, deps = machine
    assert deps["proof_of_life"](None) == (4, 4)
    _lose_a(stack)
    with pytest.raises(SetupError) as exc:
        deps["proof_of_life"](None)
    assert exc.value.code == "EMB-44" and "The data of a is gone" in exc.value.friendly
    assert deps["proof_of_life"](None, reported=("a",)) == (2, 4)


def test_the_check_is_not_healthy_with_a_release_gone(machine, capsys):
    stack, deps = machine
    code, row = _check(deps, capsys)
    assert code == 0 and row["ok"]
    _lose_a(stack)
    code, row = _check(deps, capsys)
    assert code == 1 and not row["ok"] and "the data of a is gone" in row["detail"]


def test_the_status_and_so_home_say_what_is_gone(machine):
    """Home shows each line of ``fix``."""
    stack, deps = machine
    assert _status(deps, stack)["releases"]["emptied"] == []
    _lose_a(stack)
    got = _status(deps, stack)
    assert got["releases"]["emptied"] == ["a"]
    assert any(line.startswith("The data of a is gone from your stores.") for line in got["fix"])


def test_a_store_that_is_starting_is_not_called_empty_anywhere(machine, capsys):
    stack, deps = machine
    stack.live.server_error = (503, "starting", 503)
    with pytest.raises(SetupError) as exc:
        deps["proof_of_life"](None)
    assert "could not query" in exc.value.friendly and "gone" not in exc.value.friendly
    got = _status(deps, stack)
    assert got["stack"]["stores_populated"] is None and got["releases"]["emptied"] is None
    assert not any("gone" in line for line in got["fix"])
    _code, row = _check(deps, capsys)
    assert "gone" not in row["detail"]
