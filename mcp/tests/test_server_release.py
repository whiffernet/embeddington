"""Tool-level release scoping (issue #154): vector + KG lanes, fail-loud current."""

from unittest.mock import AsyncMock, MagicMock

import pytest
import server as srv


async def _noop(*a, **k):
    return None


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Two releases present, no declaration, mocked clients."""
    embed = AsyncMock()
    embed.embed = AsyncMock(return_value=[0.1] * 4)
    qdrant = AsyncMock()
    qdrant.search = AsyncMock(
        return_value=[{"id": "1", "score": 0.9, "text": "t", "source": "s", "metadata": {}}]
    )
    qdrant.release_names = AsyncMock(return_value=["australia", "brazil"])
    arango = MagicMock()
    arango.find_entities = MagicMock(return_value=[])
    arango.neighbors = MagicMock(return_value={"nodes": [], "edges": [], "fetched": 0})
    arango.count_edges = MagicMock(return_value=0)
    arango.shortest_path = MagicMock(return_value=None)
    monkeypatch.setattr(srv, "_get_embed", lambda *a, **k: embed)
    monkeypatch.setattr(srv, "_get_qdrant", lambda *a, **k: qdrant)
    monkeypatch.setattr(srv, "_get_arango", lambda *a, **k: arango)
    monkeypatch.setattr(srv, "_maybe_reprobe", _noop)
    monkeypatch.setattr(srv, "_lexical_status", "ready")
    monkeypatch.setattr(srv.config, "DEFAULT_RELEASE", None)
    monkeypatch.setattr(srv.config, "CURRENT_RELEASE_FILE", tmp_path / "current_release")
    srv._release_present_cache.clear()
    return qdrant, arango, tmp_path / "current_release"


def _declare(path, name):
    path.write_text(name + "\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_default_uses_declared_current_on_every_vector_lane(world):
    qdrant, _, f = world
    _declare(f, "australia")
    out = await srv.vector_search(query="sys_id business rule")
    assert out["release_applied"] == "australia" and out["release_source"] == "manifest"
    assert qdrant.search.await_args_list
    assert all(c.kwargs.get("release") == "australia" for c in qdrant.search.await_args_list)


@pytest.mark.asyncio
async def test_explicit_release_beats_declared(world):
    qdrant, _, f = world
    _declare(f, "australia")
    out = await srv.vector_search(query="q", release="brazil")
    assert out["release_applied"] == "brazil"
    assert all(c.kwargs.get("release") == "brazil" for c in qdrant.search.await_args_list)


@pytest.mark.asyncio
async def test_all_adds_no_release_condition(world):
    qdrant, _, f = world
    _declare(f, "australia")
    out = await srv.vector_search(query="q", release="all")
    assert out["release_applied"] == "all"
    assert all("release" not in c.kwargs for c in qdrant.search.await_args_list)


@pytest.mark.asyncio
async def test_unknown_release_warns_listing_present_and_does_not_raise(world):
    out = await srv.vector_search(query="q", release="zzz")
    assert "Releases present: australia, brazil" in " ".join(out["warnings"])


@pytest.mark.asyncio
async def test_several_releases_and_no_declaration_fails_loudly_on_every_tool(world):
    _, arango, _ = world
    v = await srv.vector_search(query="q")
    assert v["results"] == [] and "release=" in v["error"]
    e = await srv.enrich(query="q", entity_hints=["x"])
    assert "release" in e["errors"] and e["vector_chunks"] == []
    k = await srv.kg_find_entities(text="x")
    assert "error" in k
    n = await srv.kg_neighbors(entity_id="entities/1")
    assert "error" in n
    p = await srv.kg_path(from_id="a/1", to_id="a/2")
    assert "error" in p
    arango.find_entities.assert_not_called()


@pytest.mark.asyncio
async def test_env_all_keeps_the_cross_release_default(world, monkeypatch):
    """The maintainer's local instance: release=None still spans releases."""
    qdrant, arango, f = world
    _declare(f, "australia")
    monkeypatch.setattr(srv.config, "DEFAULT_RELEASE", "all")
    out = await srv.vector_search(query="q")
    assert out["release_applied"] == "all" and out["release_source"] == "env"
    assert all("release" not in c.kwargs for c in qdrant.search.await_args_list)
    await srv.kg_find_entities(text="x")
    assert "release" not in arango.find_entities.call_args.kwargs


@pytest.mark.asyncio
async def test_sole_release_needs_no_declaration(world):
    qdrant, _, _ = world
    qdrant.release_names = AsyncMock(return_value=["australia"])
    out = await srv.vector_search(query="q")
    assert (out["release_applied"], out["release_source"]) == ("australia", "sole-release")


@pytest.mark.asyncio
async def test_kg_tools_receive_the_release(world):
    _, arango, f = world
    _declare(f, "brazil")
    await srv.kg_find_entities(text="x")
    assert arango.find_entities.call_args.kwargs["release"] == "brazil"
    await srv.kg_neighbors(entity_id="entities/1", types=["USES"])
    assert arango.neighbors.call_args.kwargs["release"] == "brazil"
    assert arango.count_edges.call_args.kwargs["release"] == "brazil"
    await srv.kg_path(from_id="a/1", to_id="a/2")
    assert arango.shortest_path.call_args.kwargs["release"] == "brazil"


@pytest.mark.asyncio
async def test_enrich_reports_release_and_lanes(world):
    _, arango, f = world
    _declare(f, "brazil")
    arango.find_entities = MagicMock(return_value=[])
    out = await srv.enrich(query="q", entity_hints=["x"])
    assert out["release_applied"] == "brazil" and out["release_lanes"] == ["vector", "kg"]
    assert arango.find_entities.call_args.kwargs["release"] == "brazil"


@pytest.mark.asyncio
async def test_non_release_collection_is_inert(world, monkeypatch):
    qdrant, _, _ = world
    monkeypatch.setitem(srv.config.ALLOWED_QDRANT_COLLECTIONS, "extra", "technology")
    out = await srv.vector_search(query="q", collection="extra", release="brazil")
    assert "release_applied" not in out and out["warnings"] == []
    assert all("release" not in c.kwargs for c in qdrant.search.await_args_list)
    qdrant.release_names.assert_not_called()


@pytest.mark.asyncio
async def test_discovery_failure_never_guesses_a_release(world):
    qdrant, _, _ = world
    qdrant.release_names = AsyncMock(side_effect=RuntimeError("boom"))
    out = await srv.vector_search(query="q")
    assert out["results"] == [] and "cannot determine the current release" in out["error"]


@pytest.mark.asyncio
async def test_release_axis_follows_a_renamed_default_collection(world, monkeypatch):
    """Prod serves `technology_v2`: scoping must apply there, not only to 'technology'."""
    qdrant, arango, f = world
    _declare(f, "brazil")
    monkeypatch.setitem(srv.config.ALLOWED_QDRANT_COLLECTIONS, "technology_v2", "technology")
    monkeypatch.setattr(srv.config, "DEFAULT_QDRANT_COLLECTION", "technology_v2")
    monkeypatch.setattr(srv.config, "RELEASE_AXIS_COLLECTIONS", frozenset({"technology_v2"}))
    out = await srv.vector_search(query="q")
    assert out["release_applied"] == "brazil"
    assert all(c.kwargs.get("release") == "brazil" for c in qdrant.search.await_args_list)
    await srv.kg_find_entities(text="x")
    assert arango.find_entities.call_args.kwargs["release"] == "brazil"


def test_default_collection_is_on_the_release_axis_and_env_extends_it(monkeypatch):
    import importlib

    monkeypatch.setenv("EMBEDDINGTON_RELEASE_COLLECTIONS", " extra_a , extra_b ")
    cfg = importlib.reload(srv.config)
    try:
        assert cfg.DEFAULT_QDRANT_COLLECTION in cfg.RELEASE_AXIS_COLLECTIONS
        assert {"extra_a", "extra_b"} <= cfg.RELEASE_AXIS_COLLECTIONS
    finally:
        monkeypatch.delenv("EMBEDDINGTON_RELEASE_COLLECTIONS")
        importlib.reload(cfg)
