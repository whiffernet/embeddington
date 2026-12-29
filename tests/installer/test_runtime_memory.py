"""The memory containers really have: on a Mac, the runtime's virtual machine's, not the Mac's.

Colima's default virtual machine has 2 GiB, and the search model alone takes about 2.3.
"""

import io
import re
import subprocess
import types

import pytest
from rich.console import Console

from installer import cli, docker_ladder, errors, preflight, stack
from installer.engine import appliers, findings, metrics, settings
from installer.runner import RunResult
from tests.installer.conftest import FakeHttp
from tests.installer.test_stack import EmbedRuns, make_clock

GIB = 2**30


def runtime_with(gib, *, rc=0):
    """A `docker` whose virtual machine has ``gib`` GiB (as a real one says it: in bytes)."""

    def run(cmd, **_kw):
        if cmd[:2] == ["docker", "info"] and "{{.MemTotal}}" in cmd:
            return RunResult(rc, f"{int(gib * GIB)}\n" if rc == 0 else "", "")
        return RunResult(0, "", "")

    return run


@pytest.fixture
def a_16_gb_computer(monkeypatch):
    monkeypatch.setattr(stack, "detect_total_ram_bytes", lambda _run: 16 * GIB)


# --- the reading ---


def test_the_runtimes_memory_wins_over_the_computers(a_16_gb_computer):
    assert stack.container_memory_bytes(runtime_with(2)) == 2 * GIB
    assert stack.container_memory_bytes(runtime_with(0, rc=1)) == 16 * GIB  # nobody to ask
    assert stack.container_memory_bytes(runtime_with(0)) == 16 * GIB  # "0": it didn't know


def test_a_runtime_that_never_answers_is_given_up_on(a_16_gb_computer):
    def hangs(cmd, *, timeout=None, **_kw):
        assert timeout, "unbounded"
        raise subprocess.TimeoutExpired(cmd, timeout)

    assert stack.container_memory_bytes(hangs) == 16 * GIB


def test_the_apps_memory_total_is_the_same_reading():
    assert metrics.read_memory_total(types.SimpleNamespace(run=runtime_with(2))) == 2 * GIB


# --- the graph database's limit ---


def test_a_new_install_writes_a_limit_that_fits_the_runtime(tmp_path, a_16_gb_computer):
    """Nothing was written before, so compose used 4 GB, twice Colima's whole default."""
    (tmp_path / "consumer").mkdir()
    deps = cli._production_deps(tmp_path, types.SimpleNamespace(), runtime_with(2))
    deps["ensure_env"](None)
    env = tmp_path / "consumer" / ".env"
    assert "ARANGO_MEMORY_CAP=1G\n" in env.read_text() and stack.read_password(env)


def test_an_existing_env_file_is_left_alone_by_the_install(tmp_path, a_16_gb_computer):
    (tmp_path / "consumer").mkdir()
    env = tmp_path / "consumer" / ".env"
    env.write_text("ARANGO_ROOT_PASSWORD=CANARY\n")
    deps = cli._production_deps(tmp_path, types.SimpleNamespace(), runtime_with(2))
    deps["ensure_env"](None)
    assert env.read_text() == "ARANGO_ROOT_PASSWORD=CANARY\n"
    deps["merge_env"](None)  # an update adds the line when it is missing, from the same reading
    assert "ARANGO_MEMORY_CAP=1G" in env.read_text()


def test_the_settings_page_suggests_the_same_limit(a_16_gb_computer):
    assert settings._default_memory_cap(types.SimpleNamespace(run=runtime_with(2))) == "1G"


# --- saying so ---


def _finding(gib, **kw):
    return findings._memory_finding(types.SimpleNamespace(run=runtime_with(gib, **kw)))


def test_the_memory_row_judges_what_the_containers_get(a_16_gb_computer):
    small = _finding(2)
    assert (small.state, small.ok) == ("WARN", None)
    assert small.value == "2 GB for containers (16 GB computer)"
    assert "6-8 GB" in small.evidence["wanted"]
    assert _finding(7.7).state == "OK"
    assert _finding(0, rc=1).value == "16 GB"


def test_a_six_gb_virtual_machine_is_enough(a_16_gb_computer):
    """The machine's own system keeps a little: one made with 6 GB reports about 5.8."""
    assert _finding(5.8).state == "OK" and _finding(5).state == "WARN"


def _preflight(run):
    rows = preflight.run_preflight(
        run,
        FakeHttp(),
        disk_path="/",
        disk_usage=lambda _p: types.SimpleNamespace(free=500 * GIB),
        connect=lambda _port: False,
    )
    return {r.name: r for r in rows}


def test_the_first_checks_warn_about_a_small_virtual_machine_and_say_what_to_do():
    row = _preflight(runtime_with(2))["memory"]
    assert row.ok and row.warn and "2 GB" in row.detail
    assert "colima stop" in row.fix and docker_ladder.COLIMA_START in row.fix
    out = Console(file=io.StringIO(), width=200)
    cli._gate_preflight(out, [row])  # a warning, never a stop
    said = out.file.getvalue()
    assert "colima stop" in said and "✓" not in said


def test_enough_memory_is_an_ordinary_row_and_a_stopped_runtime_has_none():
    assert not _preflight(runtime_with(7.7))["memory"].warn
    assert "memory" not in _preflight(lambda cmd, **_kw: RunResult(1, "", "no daemon"))


def _keeps_stopping(tmp_path, gib):
    clock, sleep = make_clock()
    http = FakeHttp({":6333/collections": (200, '{"result": {}}'), ":8529/_api/version": (401, "")})
    embed = EmbedRuns(clock, ["Loading the model"])

    def run(cmd, **kw):
        return runtime_with(gib)(cmd) if cmd[:2] == ["docker", "info"] else embed(cmd, **kw)

    with pytest.raises(errors.SetupError) as exc:
        stack.wait_for_services(
            Console(file=io.StringIO()),
            http,
            sleep=sleep,
            clock=clock,
            run=run,
            consumer_dir=tmp_path,
        )
    return exc.value


def test_a_search_model_that_keeps_stopping_for_want_of_memory_says_so(tmp_path):
    """The system ends it without a word, so its own log never gives the reason."""
    err = _keeps_stopping(tmp_path, 2)
    assert err.code == "EMB-32" and "2 GB of memory" in err.friendly
    assert docker_ladder.COLIMA_START in err.fix
    enough = _keeps_stopping(tmp_path, 7.7)
    assert enough.code == "EMB-32" and "memory" not in enough.friendly + enough.fix


# --- the Colima steps ---


def test_both_colima_guides_give_the_same_commands():
    for guide in (docker_ladder.COLIMA_STEPS, appliers._COLIMA_FIX):
        assert docker_ladder.COLIMA_INSTALL in guide and docker_ladder.COLIMA_START in guide


def test_the_colima_steps_install_buildx_and_ask_for_enough_memory():
    assert docker_ladder.COLIMA_INSTALL.split()[2:] == [
        "colima",
        "docker",
        "docker-compose",
        "docker-buildx",
    ]
    asked = int(re.search(r"--memory (\d+)", docker_ladder.COLIMA_START).group(1))
    assert asked >= findings.MIN_RAM_GIB
