"""The embeddington_status tool and the ClientRecorder middleware."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlparse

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
    assert srv._unmanaged_fix().startswith("check that http://embed.example/embed is reachable")
    status_fix = (await srv.embeddington_status())["fix"]
    assert status_fix == [srv._unmanaged_fix()]
    assert srv._unmanaged_fix() in srv._limited_message()
    assert srv.config.QDRANT_URL not in srv._unmanaged_fix()


# --- another computer's embeddington accepts only that computer, until told otherwise -------

_SWITCH = "embeddington settings set stack.network_access on"


@pytest.mark.parametrize(
    ("url", "service", "hinted"),
    [
        ("http://studio.example:6333", "QDRANT_URL", True),
        ("http://192.168.1.20:6333", "QDRANT_URL", True),
        ("http://127.0.0.1:6333", "QDRANT_URL", False),
        ("http://localhost:6333", "QDRANT_URL", False),
        ("http://studio.example:8100/embed", "EMBED_URL", True),
    ],
)
def test_an_unreachable_other_computer_names_the_switch(monkeypatch, url, service, hinted):
    down = "qdrant" if service == "QDRANT_URL" else "embed"
    _set_state(monkeypatch, "limited", qdrant="ok", consumer_managed=False)
    monkeypatch.setitem(srv._service_state, "embed", "ok")
    monkeypatch.setitem(srv._service_state, down, "down")
    monkeypatch.setattr(srv.config, service, url)
    said = srv._unmanaged_fix()
    assert (_SWITCH in said) is hinted
    if hinted:
        assert urlparse(url).hostname in said.split(_SWITCH)[0].split("reachable")[1]


def test_one_that_answered_but_refused_is_not_told_about_the_switch(monkeypatch):
    """It answered, so its ports are open."""
    _set_state(monkeypatch, "limited", qdrant="error", consumer_managed=False)
    monkeypatch.setattr(srv.config, "QDRANT_URL", "http://studio.example:6333")
    assert _SWITCH not in srv._unmanaged_fix()


def test_another_computers_qdrant_that_refuses_says_where_its_key_is(monkeypatch):
    """An update there gave it a key. Nobody typed one, so nobody here would know of it."""
    _set_state(monkeypatch, "limited", qdrant="error", consumer_managed=False)
    monkeypatch.setitem(srv._service_state, "embed", "ok")
    monkeypatch.setattr(srv.config, "QDRANT_URL", "http://studio.example:6333")
    said = srv._unmanaged_fix()
    assert "QDRANT__SERVICE__API_KEY" in said and "consumer/.env on studio.example" in said
    assert "QDRANT_API_KEY" in said.replace("QDRANT__SERVICE__API_KEY", "")
    monkeypatch.setattr(srv.config, "QDRANT_URL", "http://127.0.0.1:6333")
    assert "QDRANT__SERVICE__API_KEY" not in srv._unmanaged_fix()


def test_one_without_its_data_yet_is_not_told_about_the_switch(monkeypatch):
    """It answered that the collection is missing, so its ports are open."""
    _set_state(monkeypatch, "limited", qdrant="not-restored", consumer_managed=False)
    monkeypatch.setattr(srv.config, "QDRANT_URL", "http://studio.example:6333")
    assert _SWITCH not in srv._unmanaged_fix()


def test_a_neo4j_store_is_not_told_about_the_switch(monkeypatch):
    """embeddington doesn't run Neo4j, so its switch can't open that port."""
    _set_state(monkeypatch, "limited", qdrant="down", consumer_managed=False)
    monkeypatch.setitem(srv._service_state, "embed", "ok")
    monkeypatch.setattr(srv.config, "STORE", "neo4j")
    monkeypatch.setattr(srv.config, "NEO4J_URI", "bolt://studio.example:7687")
    monkeypatch.setattr(srv.config, "QDRANT_URL", "http://studio.example:6333")  # unused then
    assert _SWITCH not in srv._unmanaged_fix()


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
    fake = SimpleNamespace(
        record_client=lambda name, version, *, server: calls.append((name, version))
    )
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
    fake = SimpleNamespace(
        record_client=lambda name, version, *, server: calls.append((name, version))
    )
    monkeypatch.setattr(srv, "_import_from_repo", lambda m: fake)
    await srv.ClientRecorder().on_initialize(
        _init_context(field="clientInfo"), AsyncMock(return_value=None)
    )
    assert calls == [("claude-ai", "0.9")]


@pytest.mark.asyncio
async def test_client_recorder_names_the_server_by_its_resolved_repo_root(
    monkeypatch, managed, tmp_path
):
    """Two installs can share one record, and a clone can be reached through a symlink."""
    clone = tmp_path / "clone"
    clone.mkdir()
    link = tmp_path / "link"
    link.symlink_to(clone)
    monkeypatch.setattr(srv, "_REPO_ROOT", link)
    calls: list = []
    fake = SimpleNamespace(record_client=lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(srv, "_import_from_repo", lambda m: fake)
    await srv.ClientRecorder().on_initialize(_init_context(), AsyncMock(return_value=None))
    assert calls == [(("claude-ai", "0.9"), {"server": str(clone.resolve())})]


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


# --- releases and the single-release feed's retirement (issue #179) --------------------


@pytest.fixture
def state_dir(monkeypatch, tmp_path):
    """A managed clone in full mode whose state dir is ``tmp_path``; Qdrant holds australia."""
    _set_state(monkeypatch, "full")
    for attr, path in (
        ("STATE_DIR", tmp_path),
        ("CURRENT_RELEASE_FILE", tmp_path / "current_release"),
        ("NEWEST_RELEASE_FILE", tmp_path / "newest_release"),
        ("OFFERED_RELEASES_FILE", tmp_path / "releases" / "offered.json"),
        ("LEGACY_RETIRES_ON_FILE", tmp_path / "legacy_retires_on"),
    ):
        monkeypatch.setattr(srv.config, attr, path)
    qdrant = AsyncMock()
    qdrant.release_names = AsyncMock(return_value=["australia"])
    monkeypatch.setattr(srv, "_get_qdrant", lambda *a, **k: qdrant)
    srv._release_present_cache.clear()
    return tmp_path


def _consumer_release_modules():
    state = srv._import_from_repo("consumer.releases.state")
    index = srv._import_from_repo("consumer.releases.index")
    if state is None or index is None:
        pytest.skip("consumer is not importable here: no consumer package beside the server")
    return state, index


def _publish(state_dir, *held, default="current"):
    """Publish search defaults with the consumer's own writer; the index offers three."""
    state, index = _consumer_release_modules()

    def entry(name, status):
        return index.ReleaseEntry(name, name.title(), status, f"feed-{name}", 1, 2)

    idx = index.ReleaseIndex(
        "1.0",
        "brazil",
        (entry("brazil", "current"), entry("australia", "frozen"), entry("zurich", "frozen")),
    )
    st = state.ReleaseState(
        default_release=default,
        held={n: state.HeldRelease(n, "follow-current", cursor="c0") for n in held},
    )
    state.save(state_dir, st)
    state.publish_search_defaults(state_dir, st, idx)


def _marker(state_dir, name, op=None):
    doc = {"release": name, "started_at": "2026-12-01T00:00:00Z"}
    if op:
        doc["op"] = op
    (state_dir / "releases").mkdir(parents=True, exist_ok=True)
    (state_dir / "releases" / f"{name}.restoring").write_text(json.dumps(doc) + "\n")


@pytest.mark.asyncio
async def test_status_reports_the_releases_held_offered_and_half_added(state_dir):
    _publish(state_dir, "australia")
    _marker(state_dir, "zurich")  # an add of zurich stopped part way
    result = await srv.embeddington_status()
    assert result["releases"] == {
        "present": ["australia"],
        "default": "australia",
        "newest": "brazil",
        "available": ["brazil", "zurich"],
        "partial": ["zurich"],
    }
    assert "legacy_feed_retires_on" not in result
    json.dumps(result)


@pytest.mark.asyncio
async def test_status_never_reports_a_half_added_release_as_present(state_dir, monkeypatch):
    qdrant = AsyncMock()
    qdrant.release_names = AsyncMock(return_value=["australia", "zurich"])
    monkeypatch.setattr(srv, "_get_qdrant", lambda *a, **k: qdrant)
    _publish(state_dir, "australia")
    _marker(state_dir, "zurich")
    releases = (await srv.embeddington_status())["releases"]
    assert releases["present"] == ["australia"] and releases["partial"] == ["zurich"]


@pytest.mark.asyncio
async def test_status_names_no_partial_release_for_a_drop_marker(state_dir, monkeypatch):
    """R96: a drop marker on a release not held means the drop failed after it was gone."""
    qdrant = AsyncMock()
    qdrant.release_names = AsyncMock(return_value=["australia", "zurich"])
    monkeypatch.setattr(srv, "_get_qdrant", lambda *a, **k: qdrant)
    _publish(state_dir, "australia")
    _marker(state_dir, "zurich", op="drop")
    releases = (await srv.embeddington_status())["releases"]
    assert releases["partial"] == []
    assert releases["present"] == ["australia", "zurich"]


@pytest.mark.asyncio
async def test_status_reports_a_chosen_default_and_no_available_when_all_are_held(state_dir):
    _publish(state_dir, "australia", "brazil", "zurich", default="australia")
    releases = (await srv.embeddington_status())["releases"]
    assert releases["default"] == "australia" and releases["newest"] == "brazil"
    assert releases["available"] == [] and releases["partial"] == []


@pytest.mark.asyncio
async def test_status_reads_the_release_files_on_every_call(state_dir):
    assert "releases" not in await srv.embeddington_status()
    _publish(state_dir, "australia")
    assert (await srv.embeddington_status())["releases"]["newest"] == "brazil"


@pytest.mark.asyncio
async def test_status_in_limited_mode_reports_releases_without_asking_qdrant(
    state_dir, monkeypatch
):
    _publish(state_dir, "australia")
    _set_state(monkeypatch, "limited", qdrant="down")
    qdrant = AsyncMock()
    qdrant.release_names = AsyncMock(return_value=["australia"])
    monkeypatch.setattr(srv, "_get_qdrant", lambda *a, **k: qdrant)
    releases = (await srv.embeddington_status())["releases"]
    qdrant.release_names.assert_not_called()  # a down Qdrant would stall the call
    assert releases["present"] is None
    assert releases["newest"] == "brazil" and releases["available"] == ["brazil", "zurich"]


@pytest.mark.asyncio
async def test_status_reports_present_as_unknown_when_qdrant_fails(state_dir, monkeypatch):
    _publish(state_dir, "australia")
    qdrant = AsyncMock()
    qdrant.release_names = AsyncMock(side_effect=RuntimeError("facet down"))
    monkeypatch.setattr(srv, "_get_qdrant", lambda *a, **k: qdrant)
    result = await srv.embeddington_status()
    assert result["releases"]["present"] is None and result["mode"] == "full"


@pytest.mark.asyncio
async def test_status_skips_an_unreadable_offered_list(state_dir):
    _publish(state_dir, "australia")
    (state_dir / "releases" / "offered.json").write_text("[{torn")
    releases = (await srv.embeddington_status())["releases"]
    assert releases["available"] is None and releases["newest"] == "brazil"


@pytest.mark.asyncio
async def test_status_names_the_legacy_feed_retirement_on_a_legacy_install(state_dir):
    (state_dir / "legacy_retires_on").write_text("2099-01-01\n")
    result = await srv.embeddington_status()
    assert result["legacy_feed_retires_on"] == "2099-01-01"
    assert "releases" not in result
    assert result["warnings"] == [
        "This install follows the single-release feed, which stops updating on 2099-01-01. "
        "Run `embeddington releases migrate` to move to per-release feeds."
    ]


@pytest.mark.asyncio
async def test_status_drops_the_retirement_once_the_install_holds_releases(state_dir):
    """R95: the retires-on file can outlive a migrate."""
    _publish(state_dir, "australia")
    (state_dir / "legacy_retires_on").write_text("2099-01-01\n")
    result = await srv.embeddington_status()
    assert "legacy_feed_retires_on" not in result and "warnings" not in result


@pytest.mark.asyncio
async def test_status_reports_no_release_fields_for_a_deployment_it_does_not_manage(
    state_dir, monkeypatch
):
    _publish(state_dir, "australia")
    _marker(state_dir, "zurich")
    (state_dir / "legacy_retires_on").write_text("2099-01-01\n")
    monkeypatch.setattr(srv, "_consumer_managed", lambda: False)
    assert set(await srv.embeddington_status()) == KEYS
    (state_dir / "releases" / "state.json").unlink()  # the shape of a legacy install
    assert set(await srv.embeddington_status()) == KEYS
