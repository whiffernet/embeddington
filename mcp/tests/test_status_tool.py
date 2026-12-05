"""The embeddington_status tool and the ClientRecorder middleware."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import server as srv


def _needs_installer(module):
    """Skip unless ``module`` imports the way the server imports it (``_import_from_repo``).

    The installer package exists only in embeddington, beside ``mcp/``; the standalone
    claudeGraph repo has none. Checking through the server's own import path means the
    test skips exactly where its assertions cannot hold, and never where they can.
    """
    if srv._import_from_repo(module) is None:
        pytest.skip(f"{module} is not importable here: no installer package beside the server")


def _set_state(monkeypatch, mode, qdrant="ok", consumer_managed=True):
    monkeypatch.setattr(srv, "_mode", mode)
    monkeypatch.setattr(srv, "_limited_reasons", ["Qdrant is down"] if mode == "limited" else [])
    monkeypatch.setattr(
        srv, "_service_state", {"qdrant": qdrant, "embed": "ok", "arango": "unknown"}
    )
    monkeypatch.setattr(srv, "_consumer_managed", lambda: consumer_managed)


KEYS = {
    "schema",
    "mode",
    "reasons",
    "services",
    "install_path",
    "version",
    "last_update",
    "staleness",
    "fix",
}


@pytest.mark.asyncio
async def test_status_answers_in_limited_mode(monkeypatch):
    _set_state(monkeypatch, "limited", qdrant="down")
    result = await srv.embeddington_status()
    assert set(result) == KEYS
    assert result["schema"] == 1
    assert result["mode"] == "limited"
    assert result["services"]["qdrant"] == "down"
    assert result["fix"] == ["embeddington start"]
    json.dumps(result)


@pytest.mark.asyncio
async def test_status_names_url_when_not_consumer_managed(monkeypatch):
    _set_state(monkeypatch, "limited", qdrant="down", consumer_managed=False)
    result = await srv.embeddington_status()
    assert len(result["fix"]) == 1
    assert result["fix"][0].startswith("check that ")
    assert "reachable" in result["fix"][0]


@pytest.mark.asyncio
async def test_gate_message_and_status_fix_name_the_same_url(monkeypatch):
    """Embed down, qdrant ok: both surfaces name EMBED_URL, from one shared helper."""
    _set_state(monkeypatch, "limited", qdrant="ok", consumer_managed=False)
    monkeypatch.setitem(srv._service_state, "embed", "down")
    monkeypatch.setattr(srv.config, "EMBED_URL", "http://embed.example/embed")
    assert srv._unreachable_fix() == "check that http://embed.example/embed is reachable"
    status_fix = (await srv.embeddington_status())["fix"]
    assert status_fix == [srv._unreachable_fix()]
    assert srv._unreachable_fix() in srv._limited_message()
    assert srv.config.QDRANT_URL not in srv._unreachable_fix()


@pytest.mark.asyncio
async def test_status_answers_in_full_mode(monkeypatch):
    _set_state(monkeypatch, "full")
    result = await srv.embeddington_status()
    assert result["mode"] == "full"
    assert result["fix"] == []
    assert result["reasons"] == []


@pytest.mark.asyncio
async def test_status_reads_update_record(monkeypatch, tmp_path):
    _needs_installer("installer.update_record")
    _set_state(monkeypatch, "full")
    (tmp_path / "last_update").write_text(
        json.dumps({"at": "2026-12-01T00:00:00Z", "version": "v9.9.9", "mode": "diffs"})
    )
    result = await srv.embeddington_status()
    assert result["version"] == "v9.9.9"
    assert result["last_update"] == "2026-12-01T00:00:00Z"
    assert result["staleness"] in {"fresh", "stale", "very-stale"}


@pytest.mark.asyncio
async def test_status_never_raises_when_repo_helpers_missing(monkeypatch):
    _set_state(monkeypatch, "full")
    monkeypatch.setattr(srv, "_import_from_repo", lambda m: None)
    result = await srv.embeddington_status()
    assert result["version"] is None and result["last_update"] is None
    assert result["install_path"] is None and result["staleness"] is None


@pytest.mark.asyncio
async def test_status_is_served_through_the_gate_in_limited_mode(monkeypatch):
    from fastmcp import Client

    _set_state(monkeypatch, "limited", qdrant="down")
    monkeypatch.setattr(srv, "_try_recover", AsyncMock(return_value=False))
    async with Client(srv.mcp) as client:
        res = await client.call_tool("embeddington_status", {})
    assert res.data["mode"] == "limited"


def _init_context(name="claude-ai", version="0.9", field="client_info"):
    info = SimpleNamespace(name=name, version=version)
    params = SimpleNamespace(**{field: info})
    return SimpleNamespace(message=SimpleNamespace(params=params))


@pytest.fixture
def managed(monkeypatch):
    """This clone is the installer's: the server may record clients and read its records."""
    monkeypatch.setattr(srv, "_consumer_managed", lambda: True)


@pytest.mark.asyncio
async def test_client_recorder_records_client_name(monkeypatch, managed):
    fake = SimpleNamespace(record_client=lambda *a, **k: calls.append(a))
    calls: list = []
    monkeypatch.setattr(srv, "_import_from_repo", lambda m: fake)
    sentinel = object()
    result = await srv.ClientRecorder().on_initialize(
        _init_context(), AsyncMock(return_value=sentinel)
    )
    assert result is sentinel
    assert calls == [("claude-ai", "0.9")]


@pytest.mark.asyncio
async def test_client_recorder_accepts_the_older_clientinfo_spelling(monkeypatch, managed):
    calls: list = []
    fake = SimpleNamespace(record_client=lambda *a, **k: calls.append(a))
    monkeypatch.setattr(srv, "_import_from_repo", lambda m: fake)
    await srv.ClientRecorder().on_initialize(
        _init_context(field="clientInfo"), AsyncMock(return_value=None)
    )
    assert calls == [("claude-ai", "0.9")]


@pytest.mark.asyncio
async def test_client_recorder_failure_never_breaks_initialize(monkeypatch, managed):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(srv, "_import_from_repo", lambda m: SimpleNamespace(record_client=boom))
    sentinel = object()
    result = await srv.ClientRecorder().on_initialize(
        _init_context(), AsyncMock(return_value=sentinel)
    )
    assert result is sentinel


@pytest.mark.asyncio
async def test_client_recorder_tolerates_missing_client_info(monkeypatch, managed):
    monkeypatch.setattr(srv, "_import_from_repo", lambda m: pytest.fail("must not record"))
    ctx = SimpleNamespace(message=SimpleNamespace(params=SimpleNamespace(client_info=None)))
    sentinel = object()
    assert (
        await srv.ClientRecorder().on_initialize(ctx, AsyncMock(return_value=sentinel)) is sentinel
    )


@pytest.mark.asyncio
async def test_handshake_writes_the_record_under_the_state_dir(tmp_path, managed):
    """End to end: a real in-memory handshake lands in <EMBEDDINGTON_HOME>/mcp_clients.json.

    ``mode="legacy"`` forces the initialize handshake that Claude Desktop and Claude Code
    use today; fastmcp's default ``auto`` mode probes ``server/discover`` first.
    """
    from fastmcp import Client

    _needs_installer("installer.mcp_clients")
    async with Client(srv.mcp, mode="legacy"):
        pass
    data = json.loads((tmp_path / "mcp_clients.json").read_text())
    assert list(data) == ["fastmcp"]
    assert "last_seen" in data["fastmcp"]


# --- reads and writes only for the installer's own clone (#164 F7) --------------------


@pytest.mark.asyncio
async def test_a_deployment_the_installer_does_not_manage_records_no_client(monkeypatch):
    monkeypatch.setattr(srv, "_consumer_managed", lambda: False)
    monkeypatch.setattr(srv, "_import_from_repo", lambda m: pytest.fail("must not record"))
    sentinel = object()
    result = await srv.ClientRecorder().on_initialize(
        _init_context(), AsyncMock(return_value=sentinel)
    )
    assert result is sentinel


@pytest.mark.asyncio
async def test_a_handshake_with_a_deployment_the_installer_does_not_manage_writes_nothing(
    tmp_path, monkeypatch
):
    from fastmcp import Client

    monkeypatch.setattr(srv, "_consumer_managed", lambda: False)
    async with Client(srv.mcp, mode="legacy"):
        pass
    assert not (tmp_path / "mcp_clients.json").exists()


def _installer_records(state_dir):
    """An install breadcrumb and an update record, as another clone's installer left them."""
    (state_dir / "install_path").write_text("/elsewhere/embeddington\n")
    (state_dir / "last_update").write_text(
        json.dumps({"at": "2026-12-01T00:00:00Z", "version": "v9.9.9", "mode": "diffs"})
    )


@pytest.mark.asyncio
async def test_status_reports_no_install_fields_for_a_deployment_it_does_not_manage(
    monkeypatch, tmp_path
):
    _set_state(monkeypatch, "full", consumer_managed=False)
    _installer_records(tmp_path)
    result = await srv.embeddington_status()
    assert set(result) == KEYS
    assert result["install_path"] is None and result["version"] is None
    assert result["last_update"] is None and result["staleness"] is None


@pytest.mark.asyncio
async def test_status_reports_the_install_fields_for_its_own_clone(monkeypatch, tmp_path):
    pytest.importorskip("installer.update_record")
    _set_state(monkeypatch, "full", consumer_managed=True)
    _installer_records(tmp_path)
    result = await srv.embeddington_status()
    assert result["install_path"] == "/elsewhere/embeddington"
    assert result["version"] == "v9.9.9" and result["staleness"] is not None


def _very_stale_record(state_dir):
    (state_dir / "last_update").write_text(
        json.dumps({"at": "2025-01-01T00:00:00Z", "version": "v0.1.0", "mode": "diffs"})
    )


def test_no_staleness_notice_for_a_deployment_the_installer_does_not_manage(monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "_consumer_managed", lambda: False)
    _very_stale_record(tmp_path)
    assert srv._startup_staleness_notice() is None


def test_the_staleness_notice_still_reaches_the_installers_own_clone(monkeypatch, tmp_path):
    pytest.importorskip("installer.update_record")
    monkeypatch.setattr(srv, "_consumer_managed", lambda: True)
    _very_stale_record(tmp_path)
    notice = srv._startup_staleness_notice()
    assert notice is not None and "days ago" in notice
