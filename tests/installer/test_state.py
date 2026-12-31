"""InstallState detection — pure reads, everything injected."""

import os

import httpx
import pytest
from qdrant_client.http.exceptions import UnexpectedResponse

from installer import state
from installer.runner import RunResult
from tests.installer.conftest import FakeRun, arango_error, refusing_entity_count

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


# --- a release install, the single-release feed's retirement, and the stores' disk ---


def _held(tmp_path, **cursors):
    from consumer.releases import state as state_mod

    held = {
        name: state_mod.HeldRelease(name, "follow-current" if n == 0 else "pinned", cursor)
        for n, (name, cursor) in enumerate(cursors.items())
    }
    state_mod.save(tmp_path / "state", state_mod.ReleaseState(held=held))


def test_a_release_install_counts_as_installed_and_names_releases_without_a_cursor(tmp_path):
    _held(tmp_path, a="c0ffee", b=None)
    st = detect(tmp_path)
    assert st.release_install and st.cursor_present
    assert st.releases_without_cursor == ("b",) and not st.release_state_damaged


def test_a_damaged_release_state_is_still_an_install_and_says_so(tmp_path):
    path = tmp_path / "state" / "releases" / "state.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    st = detect(tmp_path)
    assert st.release_install and st.release_state_damaged and st.cursor_present


def test_the_single_release_feeds_retirement_date_is_read_on_a_legacy_install_only(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / ".cursor").write_text("abc123\n")
    (tmp_path / "state" / "legacy_retires_on").write_text("2027-03-01\n")
    assert detect(tmp_path).retires_on == "2027-03-01"
    _held(tmp_path, a="c0ffee")
    assert detect(tmp_path).retires_on is None


def test_the_built_in_retirement_date_is_for_a_single_release_install_only(tmp_path):
    assert detect(tmp_path).retires_on is None  # nothing installed: no feed to retire
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / ".cursor").write_text("abc123\n")
    assert detect(tmp_path).retires_on == "2027-03-10"
    _held(tmp_path, a="c0ffee")  # a migrate that stopped before it removed the cursor
    assert detect(tmp_path).retires_on is None


def test_free_space_is_read_where_the_runtime_keeps_its_data(tmp_path):
    root = tmp_path / "docker-root"
    root.mkdir()
    seen = []

    def disk_usage(path):
        seen.append(path)
        return (100, 40, 60_000_000_000)

    info = f"Server:\n Storage Driver: overlay2\n Docker Root Dir: {root}\n Debug Mode: false\n"
    run = FakeRun([RunResult(0, info, ""), RunResult(0, "qdrant\narango\nembed\n", "")])
    st = state.detect_state(
        tmp_path,
        run,
        lambda: 1,
        lambda: 1,
        env={"EMBEDDINGTON_HOME": str(tmp_path / "state")},
        home=tmp_path,
        disk_usage=disk_usage,
    )
    assert st.container_free_bytes == 60_000_000_000 and seen == [str(root)]


def test_free_space_is_unknown_when_the_runtime_keeps_its_data_out_of_reach(tmp_path):
    inside_a_vm = "Docker Root Dir: /nonexistent/var/lib/docker\n"
    assert detect(tmp_path, run=_docker(0, inside_a_vm)).container_free_bytes is None
    assert detect(tmp_path, run=_docker(0, "Server Version: 27.1.1\n")).container_free_bytes is None
    assert detect(tmp_path, run=_docker(1)).container_free_bytes is None


# --- Arango refusing consumer/.env's password (issue 193) -------------------------------
# A shell that exported ARANGO_ROOT_PASSWORD used to win over consumer/.env when compose
# created the store, and every later call got HTTP 401. The doctor says so; detection
# learns it from the entity count the doctor already makes, and compares the two passwords
# for equality only. Every value here is a fake CANARY string.

_FILE_PASSWORD = "CANARY-file-password"
_EXPORTED_PASSWORD = "CANARY-exported-password"


def _detect_with(tmp_path, *, entities, exported=None, file_password=_FILE_PASSWORD):
    (tmp_path / "consumer").mkdir(exist_ok=True)
    if file_password is not None:
        (tmp_path / "consumer" / ".env").write_text(f"ARANGO_ROOT_PASSWORD={file_password}\n")
    env = {"EMBEDDINGTON_HOME": str(tmp_path / "state")}
    if exported is not None:
        env["ARANGO_ROOT_PASSWORD"] = exported
    return state.detect_state(
        tmp_path,
        FakeRun(list(_HEALTHY_DOCKER)),
        lambda: 1,
        entities,
        env=env,
        home=tmp_path,
    )


@pytest.mark.parametrize(("status", "refused"), [(401, True), (403, False), (500, False)])
def test_a_qdrant_that_refuses_the_key_is_told_apart(tmp_path, status, refused):
    """What the real client raises. An empty store is not the same as one we may not read."""

    def point_count():
        raise UnexpectedResponse(status, "", b"Must provide an API key", httpx.Headers())

    st = state.detect_state(
        tmp_path,
        FakeRun(list(_HEALTHY_DOCKER)),
        point_count,
        lambda: 1,
        env={"EMBEDDINGTON_HOME": str(tmp_path / "state")},
        home=tmp_path,
    )
    assert st.qdrant_unauthorized is refused
    assert not st.stores_read and not st.stores_populated and not st.arango_unauthorized


def _raises(exc):
    def count():
        raise exc

    return count


@pytest.mark.parametrize(
    ("points", "entities", "accepted"),
    [
        (lambda: 1, lambda: 41_000, True),
        (lambda: 1, lambda: 0, True),
        (_raises(UnexpectedResponse(401, "", b"", httpx.Headers())), lambda: 1, True),
        (lambda: 1, refusing_entity_count(), False),
        (lambda: 1, _raises(arango_error(503)), False),
        (lambda: 1, _raises(ConnectionError("still starting")), False),
        (lambda: 1, lambda: None, False),
    ],
    ids=["counted", "empty", "qdrant-refuses", "refused", "starting", "no-answer", "no-number"],
)
def test_arango_accepted_our_password_only_when_it_counted(tmp_path, points, entities, accepted):
    st = state.detect_state(
        tmp_path,
        FakeRun(list(_HEALTHY_DOCKER)),
        points,
        entities,
        env={"EMBEDDINGTON_HOME": str(tmp_path / "state")},
        home=tmp_path,
    )
    assert st.arango_accepted is accepted


def test_a_401_from_arango_is_told_apart_from_other_store_failures(tmp_path):
    st = _detect_with(tmp_path, entities=refusing_entity_count())
    assert st.arango_unauthorized and not st.stores_read and not st.stores_populated

    def unavailable():
        raise arango_error(503)

    assert not _detect_with(tmp_path, entities=unavailable).arango_unauthorized
    assert not _detect_with(tmp_path, entities=lambda: 1).arango_unauthorized


def test_arangos_answer_is_learned_even_when_qdrant_fails(tmp_path):
    def qdrant_down():
        raise ConnectionError("qdrant down")

    st = state.detect_state(
        tmp_path,
        FakeRun(list(_HEALTHY_DOCKER)),
        qdrant_down,
        refusing_entity_count(),
        env={"EMBEDDINGTON_HOME": str(tmp_path / "state")},
        home=tmp_path,
    )
    assert st.arango_unauthorized and not st.stores_read


def test_a_differing_export_is_reported_when_arango_refuses_the_files_password(tmp_path):
    st = _detect_with(tmp_path, entities=refusing_entity_count(), exported=_EXPORTED_PASSWORD)
    assert st.arango_unauthorized and st.exported_password_differs


def test_an_export_equal_to_the_files_password_is_not_reported(tmp_path):
    st = _detect_with(tmp_path, entities=refusing_entity_count(), exported=_FILE_PASSWORD)
    assert st.arango_unauthorized and not st.exported_password_differs


def test_no_export_is_not_reported(tmp_path):
    st = _detect_with(tmp_path, entities=refusing_entity_count())
    assert st.arango_unauthorized and not st.exported_password_differs
    st = _detect_with(tmp_path, entities=refusing_entity_count(), exported="")
    assert not st.exported_password_differs


def test_a_differing_export_is_not_reported_without_a_401(tmp_path):
    st = _detect_with(tmp_path, entities=lambda: 1, exported=_EXPORTED_PASSWORD)
    assert not st.arango_unauthorized and not st.exported_password_differs


def test_no_usable_password_in_the_file_is_not_a_differing_export(tmp_path):
    for body in (None, "change-me"):
        st = _detect_with(
            tmp_path,
            entities=refusing_entity_count(),
            exported=_EXPORTED_PASSWORD,
            file_password=body,
        )
        assert not st.exported_password_differs


def test_neither_password_is_kept_in_the_state(tmp_path):
    st = _detect_with(tmp_path, entities=refusing_entity_count(), exported=_EXPORTED_PASSWORD)
    assert "CANARY" not in repr(st)


def test_an_export_that_isnt_valid_utf8_is_compared_without_a_crash(tmp_path):
    """os.environ keeps bytes that aren't UTF-8 as lone surrogates; detection never crashes."""
    exported = "CANARY-\udcff-exported"
    st = _detect_with(tmp_path, entities=refusing_entity_count(), exported=exported)
    assert st.arango_unauthorized and st.exported_password_differs


def test_a_consumer_env_that_isnt_valid_utf8_is_not_a_differing_export(tmp_path):
    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_bytes(b"ARANGO_ROOT_PASSWORD=CANARY-\xff\n")
    env = {"ARANGO_ROOT_PASSWORD": _EXPORTED_PASSWORD}
    assert state.exported_password_differs(tmp_path, env) is False


# --- Arango is asked only when it can answer (issue 193, fix round 1) -------------------
# python-arango retries a refused connection with backoff for about 18 s, so asking a
# stopped Arango made `check`, `status` and the wizard hang whenever the stack was down.


def _counting():
    calls = []

    def entity_count():
        calls.append("entity_count")
        return 1

    return entity_count, calls


def _qdrant_down():
    raise ConnectionError("qdrant down")


def test_a_stack_whose_arango_isnt_running_never_asks_arango(tmp_path):
    for points in (lambda: 1, _qdrant_down):
        entities, calls = _counting()
        run = FakeRun([RunResult(0, "", ""), RunResult(0, "qdrant\nembed\n", "")])
        st = detect(tmp_path, run=run, points=points, entities=entities)
        assert calls == []
        assert not st.stores_read and not st.stores_populated and not st.arango_unauthorized


def test_with_the_services_unknown_arango_is_asked_only_after_qdrant_answers(tmp_path):
    entities, calls = _counting()
    st = detect(tmp_path, run=_docker(1), points=_qdrant_down, entities=entities)
    assert calls == [] and not st.stores_read

    entities, calls = _counting()
    st = detect(tmp_path, run=_docker(1), points=lambda: 1, entities=entities)
    assert calls == ["entity_count"] and st.stores_read and st.stores_populated


def test_a_running_arango_is_asked_even_when_qdrant_fails(tmp_path):
    entities, calls = _counting()
    st = detect(tmp_path, points=_qdrant_down, entities=entities)
    assert calls == ["entity_count"] and not st.stores_read


NOT_TEXT = b"# caf\xe9\nARANGO_ROOT_PASSWORD=x\n"  # saved as Latin-1, not UTF-8


def test_an_env_file_that_is_not_text_is_reported_not_a_crash(tmp_path):
    for folder in ("consumer", "mcp"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / ".env").write_bytes(NOT_TEXT)
    st = detect(tmp_path)
    assert st.env_present and st.env_unreadable
    assert not st.mcp_password_resolvable


def test_a_readable_or_missing_env_file_is_not_called_unreadable(tmp_path):
    assert not detect(tmp_path).env_unreadable
    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=x\n")
    assert not detect(tmp_path).env_unreadable


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_an_env_file_this_user_may_not_read_is_reported(tmp_path):
    (tmp_path / "consumer").mkdir()
    env = tmp_path / "consumer" / ".env"
    env.write_text("ARANGO_ROOT_PASSWORD=x\n")
    env.chmod(0)
    assert detect(tmp_path).env_unreadable


# --- releases that are gone from the stores (#266) ---------------------------------------


def _detect_releases(tmp_path, emptied, *, points=lambda: 1, entities=lambda: 1):
    from consumer.releases import state as state_mod

    held = {n: state_mod.HeldRelease(n, "pinned", "c0ffee") for n in ("brazil", "zurich")}
    state_mod.save(tmp_path / "state", state_mod.ReleaseState(held=held))
    return state.detect_state(
        tmp_path,
        FakeRun(list(_HEALTHY_DOCKER)),
        points,
        entities,
        emptied=emptied,
        env={"EMBEDDINGTON_HOME": str(tmp_path / "state")},
        home=tmp_path,
    )


def test_a_release_that_is_gone_is_named_though_the_stores_hold_another(tmp_path):
    st = _detect_releases(tmp_path, lambda: ("brazil",))
    assert st.releases_emptied == ("brazil",)
    assert st.stores_populated and st.stores_read  # the totals mean what they meant
    assert _detect_releases(tmp_path, lambda: ()).releases_emptied == ()


def test_a_store_that_cant_tell_leaves_it_unknown_and_never_empty(tmp_path):
    assert _detect_releases(tmp_path, _raises(ConnectionError("x"))).releases_emptied is None


def test_nobody_asks_after_the_releases_of_stores_that_dont_count(tmp_path):
    def never():
        raise AssertionError("the store already said that it can't answer")

    st = _detect_releases(tmp_path, never, points=_raises(ConnectionError("starting")))
    assert st.releases_emptied is None and not st.stores_read


def test_a_single_release_install_is_not_asked_after_releases(tmp_path):
    def never():
        raise AssertionError("it holds none")

    st = state.detect_state(
        tmp_path,
        FakeRun(list(_HEALTHY_DOCKER)),
        lambda: 1,
        lambda: 1,
        emptied=never,
        env={"EMBEDDINGTON_HOME": str(tmp_path / "state")},
        home=tmp_path,
    )
    assert st.releases_emptied == ()
