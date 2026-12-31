"""Tests for opt-in limited mode (issue #164): start with the stack down, recover on use."""

import asyncio
import contextlib
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import server as srv
from fastmcp.exceptions import ToolError

_REAL_CONSUMER_MANAGED = srv._consumer_managed

UNREACHABLE = "no response from http://q after 4 attempt(s) in 9.0s — last error: ConnectError"
NOT_RESTORED = "http://q answered HTTP 404 — collection 'technology' does not exist"
UNAUTHORIZED = "http://q answered HTTP 401 — credential rejected"


def _needs_installer(module):
    """Skip unless ``module`` imports the way the server imports it (``_import_from_repo``).

    The installer package exists only in embeddington, beside ``mcp/``; the standalone
    claudeGraph repo has none. Checking through the server's own import path means the
    test skips exactly where its assertions cannot hold, and never where they can.
    """
    if srv._import_from_repo(module) is None:
        pytest.skip(f"{module} is not importable here: no installer package beside the server")


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    """Restore module state after each test and keep the real state dir untouched."""
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(srv, "_mode", "full")
    monkeypatch.setattr(srv, "_limited_reasons", [])
    monkeypatch.setattr(
        srv, "_service_state", {"qdrant": "unknown", "embed": "unknown", "arango": "unknown"}
    )
    monkeypatch.setattr(srv, "_limited_last_probe", float("-inf"))
    monkeypatch.setattr(srv, "_limited_probe_in_flight", False)
    monkeypatch.setattr(srv, "_lexical_status", "absent")
    monkeypatch.setattr(srv.config, "LIMITED_MODE", True)
    monkeypatch.setattr(srv.config, "LIMITED_REPROBE_SECONDS", 20.0)
    monkeypatch.setattr(srv, "_consumer_managed", lambda: True)


def _fake_stack(monkeypatch, qdrant=(True, ""), embed=(True, "")):
    fake_qdrant = AsyncMock()
    fake_qdrant.probe_collection = AsyncMock(return_value=qdrant)
    fake_qdrant.chunk_text_status = AsyncMock(return_value="ready")
    monkeypatch.setattr(srv, "_get_qdrant", lambda collection=None: fake_qdrant)
    fake_embed = AsyncMock()
    fake_embed.probe = AsyncMock(return_value=embed)
    monkeypatch.setattr(srv, "_get_embed", lambda *a, **k: fake_embed)
    fake_arango = MagicMock()
    fake_arango.probe_read = MagicMock(return_value=None)
    monkeypatch.setattr(srv, "_get_arango", lambda: fake_arango)
    return fake_qdrant, fake_embed


def _ctx(name):
    return SimpleNamespace(message=SimpleNamespace(name=name))


# --- startup classification -------------------------------------------------


@pytest.mark.asyncio
async def test_unreachable_stack_enters_limited_mode_when_opted_in(monkeypatch):
    _fake_stack(monkeypatch, qdrant=(False, UNREACHABLE))
    await srv._isolation_sanity_check()
    assert srv._mode == "limited"
    assert srv._service_state["qdrant"] == "down"
    assert any("Qdrant" in r for r in srv._limited_reasons)


@pytest.mark.asyncio
async def test_unreachable_stack_still_fatal_when_not_opted_in(monkeypatch):
    monkeypatch.setattr(srv.config, "LIMITED_MODE", False)
    _fake_stack(monkeypatch, qdrant=(False, UNREACHABLE))
    with pytest.raises(SystemExit):
        await srv._isolation_sanity_check()
    assert srv._mode == "full"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "detail", "hinted"),
    [
        ("http://studio.example:6333", UNREACHABLE, True),
        ("http://127.0.0.1:6333", UNREACHABLE, False),
        ("http://studio.example:6333", UNAUTHORIZED, False),
    ],
)
async def test_the_refusal_names_the_switch_on_an_unreachable_other_computer(
    monkeypatch, url, detail, hinted
):
    monkeypatch.setattr(srv.config, "LIMITED_MODE", False)
    monkeypatch.setattr(srv.config, "QDRANT_URL", url)
    _fake_stack(monkeypatch, qdrant=(False, detail))
    with pytest.raises(SystemExit) as exc:
        await srv._isolation_sanity_check()
    assert ("embeddington settings set stack.network_access on" in str(exc.value)) is hinted


@pytest.mark.asyncio
async def test_missing_collection_is_limited_not_restored(monkeypatch):
    _fake_stack(monkeypatch, qdrant=(False, NOT_RESTORED))
    await srv._isolation_sanity_check()
    assert srv._mode == "limited" and srv._service_state["qdrant"] == "not-restored"


@pytest.mark.asyncio
async def test_embed_down_is_limited(monkeypatch):
    _fake_stack(monkeypatch, embed=(False, UNREACHABLE))
    await srv._isolation_sanity_check()
    assert srv._mode == "limited"
    assert srv._service_state["embed"] == "down"
    assert srv._service_state["qdrant"] == "ok"


@pytest.mark.asyncio
async def test_non_recoverable_probe_failure_stays_fatal_even_opted_in(monkeypatch):
    _fake_stack(monkeypatch, qdrant=(False, UNAUTHORIZED))
    with pytest.raises(SystemExit):
        await srv._isolation_sanity_check()


@pytest.mark.asyncio
async def test_one_recoverable_one_not_stays_fatal(monkeypatch):
    _fake_stack(monkeypatch, qdrant=(False, UNREACHABLE), embed=(False, UNAUTHORIZED))
    with pytest.raises(SystemExit):
        await srv._isolation_sanity_check()


@pytest.mark.asyncio
async def test_healthy_start_records_ok_states(monkeypatch):
    _fake_stack(monkeypatch)
    await srv._isolation_sanity_check()
    assert srv._mode == "full"
    assert srv._service_state == {"qdrant": "ok", "embed": "ok", "arango": "ok"}


@pytest.mark.asyncio
async def test_arango_probe_failure_is_warn_state(monkeypatch):
    _fake_stack(monkeypatch)
    bad_arango = MagicMock(probe_read=MagicMock(side_effect=RuntimeError("bad grant")))
    monkeypatch.setattr(srv, "_get_arango", lambda: bad_arango)
    await srv._isolation_sanity_check()
    assert srv._service_state["arango"] == "warn"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("qdrant", "mode", "refused"),
    [
        ((True, ""), "full", False),
        ((False, UNREACHABLE), "limited", False),
        ((False, UNAUTHORIZED), "full", True),
    ],
    ids=["good start", "limited mode", "refused start"],
)
async def test_the_first_log_line_names_what_is_served(monkeypatch, caplog, qdrant, mode, refused):
    """Whatever happens next, the log says which collection and embed index this server uses."""
    caplog.set_level("INFO", logger=srv.logger.name)
    monkeypatch.setattr(
        srv.config, "ALLOWED_QDRANT_COLLECTIONS", {"technology": "technology", "extra": "other"}
    )
    _fake_stack(monkeypatch, qdrant=qdrant)
    with pytest.raises(SystemExit) if refused else contextlib.nullcontext():
        await srv._isolation_sanity_check()
    assert srv._mode == mode
    first = caplog.records[0]
    assert (first.levelname, first.getMessage()) == (
        "INFO",
        "Serving collection 'technology' with embed index 'technology'. "
        "Allowed: ['extra', 'technology']",
    )


@pytest.mark.asyncio
async def test_what_is_served_is_logged_before_the_stores_are_opened(monkeypatch, caplog):
    caplog.set_level("INFO", logger=srv.logger.name)
    monkeypatch.setattr(srv, "_get_qdrant", MagicMock(side_effect=RuntimeError("no client")))
    with pytest.raises(RuntimeError, match="no client"):
        await srv._isolation_sanity_check()
    assert [r.getMessage() for r in caplog.records] == [
        f"Serving collection {srv.config.DEFAULT_QDRANT_COLLECTION!r} with embed index "
        f"{srv.config.DEFAULT_EMBED_INDEX!r}. "
        f"Allowed: {sorted(srv.config.ALLOWED_QDRANT_COLLECTIONS)}"
    ]


def test_missing_password_stays_fatal_in_limited_mode(monkeypatch):
    monkeypatch.setattr(srv.config, "ARANGO_PASSWORD", "")
    with pytest.raises(SystemExit, match="ARANGO_PASSWORD"):
        srv.main()


def test_remote_root_stays_fatal_in_limited_mode(monkeypatch):
    monkeypatch.setattr(srv.config, "ARANGO_PASSWORD", "pw")
    monkeypatch.setattr(srv.config, "ARANGO_USER", "root")
    monkeypatch.setattr(srv.config, "ARANGO_URL", "http://remote-db.example:8529")
    monkeypatch.delenv("EMBEDDINGTON_ALLOW_REMOTE_ROOT", raising=False)
    with pytest.raises(SystemExit, match="kg_servicenow_ro"):
        srv.main()


# --- the gate ----------------------------------------------------------------


def _limit(monkeypatch):
    monkeypatch.setattr(srv, "_mode", "limited")
    monkeypatch.setattr(srv, "_limited_reasons", ["Qdrant collection 'technology' is not readable"])
    monkeypatch.setattr(
        srv, "_service_state", {"qdrant": "down", "embed": "ok", "arango": "unknown"}
    )


@pytest.mark.asyncio
async def test_gate_raises_tool_error_with_fix_text_while_down(monkeypatch):
    _limit(monkeypatch)
    monkeypatch.setattr(srv, "_try_recover", AsyncMock(return_value=False))
    call_next = AsyncMock()
    with pytest.raises(ToolError) as exc:
        await srv.LimitedModeGate().on_call_tool(_ctx("vector_search"), call_next)
    assert "embeddington start" in str(exc.value)
    assert "embeddington_status" in str(exc.value)
    call_next.assert_not_awaited()


@pytest.mark.asyncio
async def test_gate_names_the_url_when_not_consumer_managed(monkeypatch):
    _limit(monkeypatch)
    monkeypatch.setattr(srv, "_consumer_managed", lambda: False)
    monkeypatch.setattr(srv.config, "QDRANT_URL", "http://qdrant.example:6333")
    monkeypatch.setattr(srv, "_try_recover", AsyncMock(return_value=False))
    with pytest.raises(ToolError) as exc:
        await srv.LimitedModeGate().on_call_tool(_ctx("vector_search"), AsyncMock())
    assert "embeddington start" not in str(exc.value)
    assert "check that http://qdrant.example:6333" in str(exc.value)


@pytest.mark.asyncio
async def test_gate_lets_status_tool_through_while_down(monkeypatch):
    _limit(monkeypatch)
    recover = AsyncMock(return_value=False)
    monkeypatch.setattr(srv, "_try_recover", recover)
    call_next = AsyncMock(return_value="status")
    out = await srv.LimitedModeGate().on_call_tool(_ctx("embeddington_status"), call_next)
    assert out == "status"
    recover.assert_not_awaited()


@pytest.mark.asyncio
async def test_gate_is_transparent_in_full_mode(monkeypatch):
    recover = AsyncMock(return_value=False)
    monkeypatch.setattr(srv, "_try_recover", recover)
    call_next = AsyncMock(return_value="ok")
    assert await srv.LimitedModeGate().on_call_tool(_ctx("vector_search"), call_next) == "ok"
    recover.assert_not_awaited()


@pytest.mark.asyncio
async def test_limited_mode_recovers_on_next_call_after_window(monkeypatch):
    _limit(monkeypatch)
    fake_qdrant, fake_embed = _fake_stack(monkeypatch)
    call_next = AsyncMock(return_value="served")
    out = await srv.LimitedModeGate().on_call_tool(_ctx("vector_search"), call_next)
    assert out == "served"
    assert srv._mode == "full"
    assert srv._limited_reasons == []
    assert srv._service_state["qdrant"] == "ok" and srv._service_state["embed"] == "ok"
    # Single-shot probes with the existing per-request timeout.
    assert fake_qdrant.probe_collection.await_args.kwargs["retries"] == 0
    assert fake_embed.probe.await_args.kwargs["timeout"] == srv.config.STARTUP_PROBE_TIMEOUT


@pytest.mark.asyncio
async def test_recovery_never_probes_arango(monkeypatch):
    _limit(monkeypatch)
    _fake_stack(monkeypatch)
    arango = MagicMock()
    monkeypatch.setattr(srv, "_get_arango", lambda: arango)
    assert await srv._try_recover() is True
    arango.probe_read.assert_not_called()
    assert srv._service_state["arango"] == "unknown"


@pytest.mark.asyncio
async def test_probe_exception_clears_in_flight_and_stays_limited(monkeypatch):
    _limit(monkeypatch)
    _, fake_embed = _fake_stack(monkeypatch)
    fake_embed.probe = AsyncMock(side_effect=RuntimeError("boom"))
    assert await srv._try_recover() is False
    assert srv._limited_probe_in_flight is False
    assert srv._mode == "limited"
    assert srv._service_state["qdrant"] == "down"  # untouched by the failed attempt


@pytest.mark.asyncio
async def test_failed_recovery_stays_limited(monkeypatch):
    _limit(monkeypatch)
    _fake_stack(monkeypatch, qdrant=(False, UNREACHABLE))
    with pytest.raises(ToolError):
        await srv.LimitedModeGate().on_call_tool(_ctx("vector_search"), AsyncMock())
    assert srv._mode == "limited"
    assert srv._service_state["qdrant"] == "down"


@pytest.mark.asyncio
async def test_reprobe_is_throttled_within_window(monkeypatch):
    _limit(monkeypatch)
    fake_qdrant, fake_embed = _fake_stack(monkeypatch, qdrant=(False, UNREACHABLE))
    gate = srv.LimitedModeGate()
    for _ in range(2):
        with pytest.raises(ToolError):
            await gate.on_call_tool(_ctx("vector_search"), AsyncMock())
    fake_embed.probe.assert_awaited_once()
    fake_qdrant.probe_collection.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_call_during_probe_gets_limited_result(monkeypatch):
    _limit(monkeypatch)
    release = asyncio.Event()
    started = asyncio.Event()
    fake_qdrant, fake_embed = _fake_stack(monkeypatch)

    async def slow_probe(*a, **k):
        started.set()
        await release.wait()
        return True, ""

    fake_embed.probe = AsyncMock(side_effect=slow_probe)
    gate = srv.LimitedModeGate()
    first = asyncio.create_task(
        gate.on_call_tool(_ctx("vector_search"), AsyncMock(return_value="served"))
    )
    await started.wait()
    with pytest.raises(ToolError):
        await asyncio.wait_for(gate.on_call_tool(_ctx("kg_schema"), AsyncMock()), timeout=1)
    release.set()
    assert await first == "served"
    assert srv._mode == "full"


REFUSED = [
    UNAUTHORIZED,
    "http://q answered HTTP 500",
    "request to http://q failed and cannot be retried (UnsupportedProtocol: x) — check the URL",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", REFUSED)
async def test_a_store_that_answers_but_refuses_is_an_error_not_a_missing_collection(
    monkeypatch, detail
):
    """The stack came back, but the login (or the store itself) is wrong: waiting won't help."""
    _limit(monkeypatch)
    _fake_stack(monkeypatch, qdrant=(False, detail))
    with pytest.raises(ToolError) as exc:
        await srv.LimitedModeGate().on_call_tool(_ctx("vector_search"), AsyncMock())
    assert srv._service_state["qdrant"] == "error"
    said = str(exc.value)
    assert detail in said and "won't fix itself" in said
    assert "isn't answering yet" not in said and "embeddington start" not in said
    assert "embeddington check" in said
    assert (await srv.embeddington_status())["fix"] == ["embeddington check"]


@pytest.mark.asyncio
async def test_an_embed_service_that_answers_wrongly_is_an_error_not_down(monkeypatch):
    _limit(monkeypatch)
    _fake_stack(monkeypatch, embed=(False, "http://e answered HTTP 404 — check EMBED_URL"))
    assert await srv._try_recover() is False
    assert srv._service_state["embed"] == "error" and srv._service_state["qdrant"] == "ok"


@pytest.mark.asyncio
async def test_a_refusal_outranks_another_collection_that_is_only_missing(monkeypatch):
    _limit(monkeypatch)
    monkeypatch.setattr(srv, "_probed_collections", lambda warn: ["a", "b"])
    fake_qdrant, _ = _fake_stack(monkeypatch)
    fake_qdrant.probe_collection = AsyncMock(
        side_effect=[(False, NOT_RESTORED), (False, UNAUTHORIZED)]
    )
    assert await srv._try_recover() is False
    assert srv._service_state["qdrant"] == "error"


@pytest.mark.asyncio
async def test_a_refusal_elsewhere_names_the_address_and_the_restart(monkeypatch):
    """Not an installer's stack: its address and login are read once, at the start."""
    _limit(monkeypatch)
    monkeypatch.setattr(srv, "_consumer_managed", lambda: False)
    monkeypatch.setattr(srv.config, "QDRANT_URL", "http://qdrant.example:6333")
    _fake_stack(monkeypatch, qdrant=(False, UNAUTHORIZED))
    with pytest.raises(ToolError) as exc:
        await srv.LimitedModeGate().on_call_tool(_ctx("vector_search"), AsyncMock())
    said = str(exc.value)
    assert srv.config.QDRANT_URL in said and "restart" in said
    assert "is reachable" not in said


@pytest.mark.asyncio
async def test_only_the_start_says_starting_and_a_re_check_speaks_when_something_changed(
    monkeypatch, caplog
):
    monkeypatch.setattr(srv.config, "LIMITED_REPROBE_SECONDS", 0.0)
    caplog.set_level("WARNING", logger=srv.logger.name)
    _fake_stack(monkeypatch, qdrant=(False, UNREACHABLE))
    await srv._isolation_sanity_check()
    for detail in (UNREACHABLE, UNREACHABLE, UNAUTHORIZED, UNAUTHORIZED):
        _fake_stack(monkeypatch, qdrant=(False, detail))
        assert await srv._try_recover() is False
    said = [r.getMessage() for r in caplog.records]
    assert [("Starting in LIMITED mode" in m, "HTTP 401" in m) for m in said] == [
        (True, False),
        (False, True),
    ]


# --- config ------------------------------------------------------------------


@pytest.fixture
def reloaded_config(monkeypatch):
    """Reload config under given env values; reload again on teardown (env restored)."""
    import config

    def _load(**env):
        for key in ("EMBEDDINGTON_LIMITED_MODE", "EMBEDDINGTON_LIMITED_REPROBE_SECONDS"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return importlib.reload(config)

    yield _load
    for key in ("EMBEDDINGTON_LIMITED_MODE", "EMBEDDINGTON_LIMITED_REPROBE_SECONDS"):
        monkeypatch.delenv(key, raising=False)
    importlib.reload(config)


@pytest.mark.parametrize("raw,expected", [("5", 15.0), ("99", 30.0), (None, 20.0), ("25", 25.0)])
def test_reprobe_interval_is_clamped(reloaded_config, raw, expected):
    env = {} if raw is None else {"EMBEDDINGTON_LIMITED_REPROBE_SECONDS": raw}
    assert reloaded_config(**env).LIMITED_REPROBE_SECONDS == expected


def test_limited_mode_flag_is_opt_in(reloaded_config):
    assert reloaded_config().LIMITED_MODE is False
    assert reloaded_config(EMBEDDINGTON_LIMITED_MODE="1").LIMITED_MODE is True
    assert reloaded_config(EMBEDDINGTON_LIMITED_MODE="true").LIMITED_MODE is False


# --- probe classification -----------------------------------------------------


def test_probe_classifiers():
    import probe

    assert probe.is_unreachable(UNREACHABLE) and not probe.is_missing_collection(UNREACHABLE)
    assert probe.is_missing_collection(NOT_RESTORED) and not probe.is_unreachable(NOT_RESTORED)
    assert probe.is_recoverable(UNREACHABLE) and probe.is_recoverable(NOT_RESTORED)
    assert not probe.is_recoverable(UNAUTHORIZED)


@pytest.mark.asyncio
async def test_classifier_matches_what_probe_with_retry_emits():
    import httpx
    import probe

    async def attempt():
        raise httpx.ConnectError("refused")

    ok, detail = await probe.probe_with_retry(attempt, target="http://q", what="Qdrant")
    assert not ok and probe.is_unreachable(detail)


# --- consumer-managed detection and repo imports ------------------------------


def _layout(tmp_path, *, consumer_env=True, mcp_env=None):
    (tmp_path / "consumer").mkdir()
    (tmp_path / "mcp").mkdir()
    if consumer_env:
        (tmp_path / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=x\n")
    if mcp_env is not None:
        (tmp_path / "mcp" / ".env").write_text(mcp_env)


def _breadcrumb(tmp_path, monkeypatch, target):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "install_path").write_text(f"{target}\n")


def test_consumer_managed_false_when_mcp_env_override_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_consumer_managed", _REAL_CONSUMER_MANAGED)
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _layout(repo, mcp_env="QDRANT_URL=http://prod-qdrant:6333\nEMBEDDINGTON_KG_SCHEMA=v2\n")
    _breadcrumb(tmp_path, monkeypatch, repo)
    monkeypatch.setattr(srv, "_REPO_ROOT", repo)
    assert srv._consumer_managed() is False


def test_consumer_managed_true_for_installer_layout(tmp_path, monkeypatch):
    _needs_installer("installer.install_record")
    monkeypatch.setattr(srv, "_consumer_managed", _REAL_CONSUMER_MANAGED)
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    # Real installs have an installer-written mcp/.env (restore/update create it).
    _layout(repo, mcp_env="EMBEDDINGTON_KG_SCHEMA=v2\n")
    _breadcrumb(tmp_path, monkeypatch, repo)
    monkeypatch.setattr(srv, "_REPO_ROOT", repo)
    assert srv._consumer_managed() is True


def test_consumer_managed_false_without_consumer_env(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_consumer_managed", _REAL_CONSUMER_MANAGED)
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _layout(repo, consumer_env=False)
    _breadcrumb(tmp_path, monkeypatch, repo)
    monkeypatch.setattr(srv, "_REPO_ROOT", repo)
    assert srv._consumer_managed() is False


def test_consumer_managed_false_when_breadcrumb_points_elsewhere(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_consumer_managed", _REAL_CONSUMER_MANAGED)
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _layout(repo)
    _breadcrumb(tmp_path, monkeypatch, tmp_path / "other")
    monkeypatch.setattr(srv, "_REPO_ROOT", repo)
    assert srv._consumer_managed() is False


def test_consumer_managed_false_without_breadcrumb(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_consumer_managed", _REAL_CONSUMER_MANAGED)
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _layout(repo)
    monkeypatch.setattr(srv, "_REPO_ROOT", repo)
    assert srv._consumer_managed() is False


def test_consumer_managed_false_and_quiet_on_undecodable_breadcrumb(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_consumer_managed", _REAL_CONSUMER_MANAGED)
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _layout(repo)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "install_path").write_bytes(b"\xff\xfe\x00bad")
    monkeypatch.setattr(srv, "_REPO_ROOT", repo)
    assert srv._consumer_managed() is False


def test_consumer_managed_false_when_breadcrumb_is_a_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_consumer_managed", _REAL_CONSUMER_MANAGED)
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _layout(repo)
    (tmp_path / "state" / "install_path").mkdir(parents=True)
    monkeypatch.setattr(srv, "_REPO_ROOT", repo)
    assert srv._consumer_managed() is False


def test_import_from_repo_does_not_shadow_the_mcp_sdk(monkeypatch):
    """The repo root must be APPENDED: after every site-packages entry, never first.

    The append happens before the import, so the ordering holds whether or not the
    installer package exists and this runs in both repos. Where the package sits at the
    repo root (embeddington), the appended root must also resolve it.
    """
    import sys

    root = str(srv.Path(srv.__file__).resolve().parent.parent)
    site = [p for p in sys.path if "site-packages" in p]
    assert site, "test needs a site-packages entry on sys.path"
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != root])
    module = srv._import_from_repo("installer.update_record")
    assert root in sys.path
    assert sys.path[0] != root
    assert sys.path.index(root) > max(i for i, p in enumerate(sys.path) if "site-packages" in p)
    if (srv.Path(root) / "installer" / "update_record.py").is_file():
        assert module is not None


def test_import_from_repo_returns_none_for_missing_module():
    assert srv._import_from_repo("installer.no_such_module") is None


# --- tool list ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_list_is_identical_in_both_modes(monkeypatch):
    full = sorted(t.name for t in await srv.mcp.list_tools())
    _limit(monkeypatch)
    limited = sorted(t.name for t in await srv.mcp.list_tools())
    assert full == limited and full


@pytest.mark.asyncio
async def test_registered_middleware_turns_limited_call_into_tool_error(monkeypatch):
    """End to end through FastMCP: the gate is registered and its ToolError reaches the client."""
    from fastmcp import Client

    _limit(monkeypatch)
    monkeypatch.setattr(srv, "_try_recover", AsyncMock(return_value=False))
    async with Client(srv.mcp) as client:
        with pytest.raises(ToolError, match="embeddington start"):
            await client.call_tool("kg_schema", {})
