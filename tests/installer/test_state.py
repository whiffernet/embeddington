"""InstallState detection — pure reads, everything injected."""

from installer import state
from installer.runner import RunResult
from tests.installer.conftest import FakeRun

# Call order inside detect_state: `docker info` first (can we ask?), then
# `docker compose ps` (what is running?), then the two MCP probes.
_HEALTHY_DOCKER = [RunResult(0, "", ""), RunResult(0, "qdrant\narango\nembed\n", "")]


def detect(tmp_path, *, run=None, points=lambda: 1, entities=lambda: 1, find_spec=lambda n: None):
    env = {"EMBEDDINGTON_HOME": str(tmp_path / "state")}
    return state.detect_state(
        tmp_path,
        run or FakeRun(list(_HEALTHY_DOCKER)),
        points,
        entities,
        env=env,
        home=tmp_path,
        find_spec=find_spec,
    )


def test_fresh_box_is_all_false(tmp_path):
    st = detect(
        tmp_path,
        # compose ps, then the two MCP probes: deps import, and the user-scope lookup.
        run=FakeRun(
            [
                RunResult(1, "", "Cannot connect to the Docker daemon"),
                RunResult(1, "", "No module named 'fastmcp'"),
                RunResult(1, "", "no server found"),
            ]
        ),
        points=lambda: 0,
        entities=lambda: 0,
    )
    assert not st.env_present and not st.containers_running and not st.embed_running
    assert not st.stores_populated and not st.cursor_present and not st.mcp_deps


def test_missing_docker_binary_reads_as_not_running_not_a_crash(tmp_path):
    st = detect(
        tmp_path,
        run=FakeRun([RunResult(127, "", "command not found: docker")]),  # info -> 127
        points=lambda: 0,
        entities=lambda: 0,
    )
    assert not st.containers_running and not st.embed_running


def test_full_install_is_all_true(tmp_path):
    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=x\n")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / ".cursor").write_text("abc123\n")
    st = detect(tmp_path, find_spec=lambda n: object())
    assert st.env_present and st.containers_running and st.embed_running
    assert st.stores_populated and st.cursor_present and st.mcp_deps


def test_one_populated_store_is_not_populated(tmp_path):
    # Pins the AND: a mutation to `or` would call a half-restored stack healthy.
    st = detect(tmp_path, points=lambda: 152_194, entities=lambda: 0)
    assert not st.stores_populated


def test_store_errors_read_as_not_populated(tmp_path):
    def boom():
        raise ConnectionError("daemon down")

    st = detect(tmp_path, points=boom, entities=boom)
    assert not st.stores_populated


def test_containers_need_both_qdrant_and_arango(tmp_path):
    st = detect(tmp_path, run=FakeRun([RunResult(0, "", ""), RunResult(0, "qdrant\n", "")]))
    assert not st.containers_running


# --- MCP rows ask the interpreter that actually runs the server (issue #85) ---


def test_mcp_deps_probe_uses_the_mcp_env_not_this_process(tmp_path):
    """find_spec here would test the WRONG interpreter — and the repo's own `mcp/`
    directory has no __init__.py, so it is importable as a namespace package and can
    report success on a machine with no SDK installed at all."""
    run = FakeRun([RunResult(0, "qdrant\narango\nembed\n", "")])
    detect(tmp_path, run=run, find_spec=lambda n: object())
    probe = [c for c in run.calls if c["cmd"][-1] == "import fastmcp"][0]
    assert probe["cmd"][0] == str(tmp_path / ".mcp-venv" / "bin" / "python")


def test_mcp_config_row_rejects_an_empty_password(tmp_path):
    """A present-but-empty key fails exactly like a missing file, so it must not read
    as configured."""
    (tmp_path / "mcp").mkdir()
    (tmp_path / "mcp" / ".env").write_text("ARANGO_USER=root\nARANGO_PASSWORD=\n")
    assert not detect(tmp_path).mcp_password_resolvable

    (tmp_path / "mcp" / ".env").write_text("ARANGO_PASSWORD=actual-value\n")
    assert detect(tmp_path).mcp_password_resolvable


def test_mcp_config_row_accepts_the_consumer_stack_password_alone(tmp_path):
    """The standard install has no mcp/.env at all: server.py falls back to the
    credential the consumer stack already holds, so this must read as configured."""
    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=x\n")
    assert detect(tmp_path).mcp_password_resolvable


def test_mcp_reach_row_reflects_the_user_scope_registration(tmp_path):
    reachable = FakeRun(list(_HEALTHY_DOCKER))
    assert detect(tmp_path, run=reachable).mcp_registered

    clone_only = FakeRun(
        _HEALTHY_DOCKER
        + [
            RunResult(0, "", ""),  # deps import fine
            RunResult(1, "", "no server found"),  # but nothing registered
        ]
    )
    assert not detect(tmp_path, run=clone_only).mcp_registered


# --- Docker reachability is its own signal (issue #87) ----------------------
# `docker compose ps` failing does NOT mean the containers are down — it means we could
# not ask. A daemon that is merely stopped otherwise makes a complete install look like a
# bare machine.


def _docker(rc, out=""):
    """A run fake whose FIRST reply is `docker info`, then `docker compose ps`."""
    return FakeRun([RunResult(rc, out, ""), RunResult(0, "qdrant\narango\nembed\n", "")])


def test_reachable_daemon_reports_present_and_reachable(tmp_path):
    st = detect(tmp_path, run=_docker(0))
    assert st.docker_present and st.docker_reachable
    assert st.containers_running


def test_stopped_daemon_is_present_but_unreachable(tmp_path):
    """The issue #87 case: Docker installed, daemon not answering."""
    st = detect(tmp_path, run=_docker(1, "Cannot connect to the Docker daemon"))
    assert st.docker_present
    assert not st.docker_reachable
    assert not st.containers_running  # unknown, reported as not-running


def test_absent_docker_binary_is_neither(tmp_path):
    st = detect(tmp_path, run=_docker(127))
    assert not st.docker_present and not st.docker_reachable


def test_compose_is_not_consulted_when_the_daemon_is_unreachable(tmp_path):
    """Asking compose anything with the daemon down buys a guaranteed failure and a
    confusing error in the log; skip it."""
    run = _docker(1)
    detect(tmp_path, run=run)
    assert not [c for c in run.calls if "compose" in c["cmd"]]


def test_services_and_stores_read_are_reported(tmp_path):
    ok = detect(tmp_path, run=None)
    assert ok.stores_read is True
    unreadable = detect(tmp_path, points=lambda: 1 / 0)
    assert unreadable.stores_read is False and unreadable.stores_populated is False
    empty = detect(tmp_path, points=lambda: 0)
    assert empty.stores_read is True and empty.stores_populated is False


def test_services_come_from_compose_ps_and_are_known_only_when_it_answered(tmp_path):
    st = detect(tmp_path, run=FakeRun([RunResult(0, "", ""), RunResult(0, "qdrant\nembed\n", "")]))
    assert st.services == frozenset({"qdrant", "embed"}) and st.services_known
    assert not st.containers_running  # arango is missing

    failed_ps = detect(tmp_path, run=FakeRun([RunResult(0, "", ""), RunResult(1, "", "boom")]))
    assert failed_ps.services == frozenset() and not failed_ps.services_known

    down = detect(tmp_path, run=_docker(1))
    assert not down.services_known
