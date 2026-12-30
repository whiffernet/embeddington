"""Tool-level tests for embeddington.

Tests each MCP tool function returns the documented JSON shape, with
clients mocked. Validates the tool surface contract.

Note on FastMCP 3.x: @mcp.tool returns the original function, not a Tool
object. The underlying FunctionTool (which has .fn) is retrieved via
``await srv.mcp.get_tool(name)``. Tests use this pattern instead of the
plan's ``srv.<tool>.fn(...)`` form, which would require FastMCP to return
a Tool wrapper from the decorator (it does not in 3.x).
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
import server as srv


async def _async_noop(*a, **k):
    """No-op async stub for monkeypatching `srv._maybe_reprobe`.

    Prevents the reprobe from overwriting a test's forced `_lexical_status`.
    """


@pytest.fixture(autouse=True)
def _mock_clients(monkeypatch):
    """Replace the lazy-init client getters with mocks for every test."""
    fake_embed = AsyncMock()
    fake_embed.embed = AsyncMock(return_value=[0.1] * 1024)

    fake_qdrant = AsyncMock()
    fake_qdrant.search = AsyncMock(
        return_value=[
            {
                "id": "p1",
                "score": 0.9,
                "text": "hello",
                "source": "x.md",
                "metadata": {},
            },
        ]
    )
    fake_qdrant.chunk_text_status = AsyncMock(return_value="ready")

    fake_arango = MagicMock()
    fake_arango.find_entities = MagicMock(
        return_value=[
            {
                "id": "entities_v2/x",
                "name": "X",
                "type": "Module",
                "description": "",
            },
        ]
    )
    fake_arango.get_entity = MagicMock(
        return_value={
            "id": "entities_v2/x",
            "name": "X",
            "type": "Module",
        }
    )
    fake_arango.neighbors = MagicMock(return_value={"nodes": [], "edges": []})
    fake_arango.shortest_path = MagicMock(return_value={"nodes": [], "edges": []})
    fake_arango.schema = MagicMock(
        return_value={"entity_types": ["Module"], "predicates": ["uses"]}
    )

    fake_embed.last_index = None
    fake_qdrant.last_collection = None

    def get_embed(index=None):
        fake_embed.last_index = index
        return fake_embed

    def get_qdrant(collection=None):
        fake_qdrant.last_collection = collection
        return fake_qdrant

    monkeypatch.setattr(srv, "_get_embed", get_embed)
    monkeypatch.setattr(srv, "_get_qdrant", get_qdrant)
    monkeypatch.setattr(srv, "_get_arango", lambda: fake_arango)

    # Hermeticity: the lexical-lane globals are process-wide state mutated by
    # _maybe_reprobe()/_isolation_sanity_check() in server.py. Without a
    # per-test reset, whichever test in this file runs first "wins" the 60s
    # reprobe guard for the rest of the session, and _lexical_status leaks
    # a Mock object forward into every later test that reads it — hence
    # chunk_text_status above returning a real string, not a bare Mock.
    monkeypatch.setattr(srv, "_lexical_status", "absent")
    # Relative offset, not a literal 0.0: time.monotonic()'s epoch is
    # unspecified (often system boot, not wall-clock zero) — in a
    # short-uptime environment 0.0 isn't guaranteed to be >60s in the past,
    # which would make the reprobe guard incorrectly no-op. See the same
    # note in test_server_main.py's test_maybe_reprobe_throttles_to_once_per_60s.
    monkeypatch.setattr(
        srv, "_lexical_last_reensure", srv.time.monotonic() - srv._LEXICAL_REENSURE_INTERVAL - 1
    )


async def _fn(tool_name: str):
    """Retrieve the underlying function from a registered FastMCP tool.

    In FastMCP 3.x, @mcp.tool returns the original function; the FunctionTool
    wrapper (with .fn) lives inside the server and is accessible via
    await mcp.get_tool(name).

    Args:
        tool_name: Registered tool name string.

    Returns:
        The raw async callable for the tool.
    """
    tool = await srv.mcp.get_tool(tool_name)
    return tool.fn


@pytest.mark.asyncio
async def test_vector_search_returns_chunks():
    fn = await _fn("vector_search")
    result = await fn(query="hello", limit=5)
    assert "results" in result
    assert len(result["results"]) == 1
    assert result["collection"] == "technology"


@pytest.mark.asyncio
async def test_kg_find_entities_returns_list():
    fn = await _fn("kg_find_entities")
    result = await fn(text="X", limit=10)
    assert "entities" in result
    assert result["entities"][0]["name"] == "X"


@pytest.mark.asyncio
async def test_kg_get_entity_returns_doc():
    fn = await _fn("kg_get_entity")
    result = await fn(entity_id="entities_v2/x")
    assert result["entity"]["name"] == "X"


@pytest.mark.asyncio
async def test_kg_get_entity_tool_schema_names_no_specific_kg_version():
    """The tool's JSON schema (its parameter description) must not spell out
    a schema version (v2 or v3, Track 2) -- kg_schema() is the source of
    truth for which collection an id belongs to."""
    import json
    import re

    tool = await srv.mcp.get_tool("kg_get_entity")
    schema_text = json.dumps(tool.parameters)
    assert not re.search(r"_v[23]\b", schema_text)


@pytest.mark.asyncio
async def test_kg_neighbors_returns_graph():
    fn = await _fn("kg_neighbors")
    result = await fn(entity_id="entities_v2/x", depth=1)
    assert "nodes" in result
    assert "edges" in result


@pytest.mark.asyncio
async def test_kg_neighbors_default_limit_is_100(monkeypatch):
    """Default cap keeps responses under Claude Code's tool-result cap."""
    captured: dict = {}
    fake = MagicMock()

    def record_neighbors(entity_id, depth=1, types=None, limit=100, coverage_only=False):
        captured["limit"] = limit
        return {"nodes": [], "edges": []}

    fake.neighbors = record_neighbors
    monkeypatch.setattr(srv, "_get_arango", lambda: fake)

    fn = await _fn("kg_neighbors")
    await fn(entity_id="entities_v2/x")
    assert captured["limit"] == 100


@pytest.mark.asyncio
async def test_kg_neighbors_forwards_explicit_limit(monkeypatch):
    captured: dict = {}
    fake = MagicMock()

    def record_neighbors(entity_id, depth=1, types=None, limit=100, coverage_only=False):
        captured["limit"] = limit
        return {"nodes": [], "edges": []}

    fake.neighbors = record_neighbors
    monkeypatch.setattr(srv, "_get_arango", lambda: fake)

    fn = await _fn("kg_neighbors")
    await fn(entity_id="entities_v2/x", limit=25)
    assert captured["limit"] == 25


@pytest.mark.asyncio
async def test_kg_path_returns_path():
    fn = await _fn("kg_path")
    result = await fn(from_id="entities_v2/x", to_id="entities_v2/y")
    assert "nodes" in result and "abstained" not in result


@pytest.mark.asyncio
async def test_kg_path_passes_abstention_through(monkeypatch):
    fake = MagicMock()
    fake.shortest_path = MagicMock(
        return_value={
            "nodes": [],
            "edges": [],
            "abstained": True,
            "reason": "2 candidate path(s) within 4 hops, none usable: ...",
            "hubs": [
                {"id": "entities_v2/role__admin", "name": "admin", "type": "Role", "degree": 26602}
            ],
        }
    )
    monkeypatch.setattr(srv, "_get_arango", lambda: fake)
    fn = await _fn("kg_path")
    result = await fn(from_id="entities_v2/x", to_id="entities_v2/y")
    assert result["abstained"] is True and "no_path" not in result
    assert result["hubs"][0]["id"] == "entities_v2/role__admin"


@pytest.mark.asyncio
async def test_no_tool_description_is_longer_than_a_client_shows():
    """Claude Code before 2.1.296 cuts one off after 2,048 characters (now 4,096 or more)."""
    from server import mcp

    long = {t.name: len(t.description or "") for t in await mcp.list_tools()}
    assert {name: size for name, size in long.items() if size > 2048} == {}


@pytest.mark.asyncio
async def test_kg_path_description_mentions_abstention():
    from server import kg_path as tool

    doc = (getattr(tool, "description", None) or tool.__doc__ or "").lower()
    assert "abstain" in doc


@pytest.mark.asyncio
async def test_kg_schema_returns_types():
    fn = await _fn("kg_schema")
    result = await fn()
    assert "entity_types" in result
    assert "predicates" in result


@pytest.mark.asyncio
async def test_kg_schema_includes_the_active_schema_name():
    import config

    fn = await _fn("kg_schema")
    result = await fn()
    assert result["kg_schema"] == config.KG_SCHEMA


@pytest.mark.asyncio
async def test_kg_schema_on_arango_error_carries_error_and_empty_entity_types(monkeypatch):
    """The Task 6 preflight (check 8) relies on this exact shape: never a
    200-shaped payload without an `error` key on failure."""
    import config
    from arango_client import ArangoError

    fake = MagicMock()
    fake.schema = MagicMock(side_effect=ArangoError("boom"))
    monkeypatch.setattr(srv, "_get_arango", lambda: fake)
    fn = await _fn("kg_schema")
    result = await fn()
    assert result["entity_types"] == []
    assert result["error"] == "boom"
    assert result["kg_schema"] == config.KG_SCHEMA


@pytest.mark.asyncio
async def test_enrich_returns_combined(monkeypatch):
    fake_arango = MagicMock(spec=["find_entities", "neighbors_stratified", "count_edges"])
    fake_arango.find_entities = MagicMock(
        return_value=[
            {
                "id": "entities_v2/x",
                "name": "X",
                "type": "Module",
                "degree": 5,
            },
        ]
    )
    fake_arango.neighbors_stratified = MagicMock(
        return_value={
            "nodes": [
                {"id": "entities_v2/x", "name": "X", "type": "Module", "releases": []},
                {"id": "entities_v2/y", "name": "Y", "type": "Module", "releases": []},
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "entities_v2/x",
                    "target": "entities_v2/y",
                    "predicate": "USES",
                    "confidence": 0.9,
                    "extraction_type": "explicit",
                    "releases": [],
                    "source_document": "doc.md",
                    "source_quote": "X uses Y",
                },
            ],
            "fetched": 1,
        }
    )
    fake_arango.count_edges = MagicMock(return_value=1)
    monkeypatch.setattr(srv, "_get_arango", lambda: fake_arango)

    fn = await _fn("enrich")
    result = await fn(query="X", entity_hints=["X"], top_k=5)
    assert "vector_chunks" in result
    assert "kg_matches" in result
    assert "errors" in result
    assert "budget" in result
    assert "warnings" in result
    assert len(result["kg_matches"]) == 1
    match = result["kg_matches"][0]
    assert match["variants"][0]["id"] == "entities_v2/x"
    assert len(match["edges"]) == 1
    assert match["edges"][0]["predicate"] == "USES"


@pytest.mark.asyncio
async def test_vector_search_defaults_to_technology_m3():
    """No collection arg -> response echoes the default technology collection."""
    fn = await _fn("vector_search")
    result = await fn(query="hello")
    assert result["collection"] == "technology"


@pytest.mark.asyncio
async def test_vector_search_default_routes_m3_index(monkeypatch):
    captured = {}

    def get_embed(index=None):
        captured["index"] = index
        m = AsyncMock()
        m.embed = AsyncMock(return_value=[0.1] * 1024)
        return m

    def get_qdrant(collection=None):
        captured["collection"] = collection
        m = AsyncMock()
        m.search = AsyncMock(return_value=[])
        return m

    monkeypatch.setattr(srv, "_get_embed", get_embed)
    monkeypatch.setattr(srv, "_get_qdrant", get_qdrant)

    fn = await _fn("vector_search")
    await fn(query="hello")
    assert captured["index"] == "technology"
    assert captured["collection"] == "technology"


@pytest.mark.asyncio
async def test_vector_search_unknown_collection_errors_without_building_client(
    monkeypatch,
):
    """Unknown collection -> structured error; no embed/qdrant client touched."""
    touched = {"embed": False, "qdrant": False}

    def get_embed(index=None):
        touched["embed"] = True
        return AsyncMock()

    def get_qdrant(collection=None):
        touched["qdrant"] = True
        return AsyncMock()

    monkeypatch.setattr(srv, "_get_embed", get_embed)
    monkeypatch.setattr(srv, "_get_qdrant", get_qdrant)

    fn = await _fn("vector_search")
    result = await fn(query="hello", collection="unknown_collection")
    assert result["count"] == 0
    assert result["collection"] == "unknown_collection"
    assert "unknown collection" in result["error"]
    assert touched == {"embed": False, "qdrant": False}


@pytest.mark.asyncio
async def test_vector_search_embed_error_returns_structured_error(monkeypatch):
    from embedding_client import EmbeddingError

    def get_embed(index=None):
        m = AsyncMock()
        m.embed = AsyncMock(side_effect=EmbeddingError("embed boom"))
        return m

    monkeypatch.setattr(srv, "_get_embed", get_embed)

    fn = await _fn("vector_search")
    result = await fn(query="hello", collection="technology")
    assert result["count"] == 0
    assert result["results"] == []
    assert result["collection"] == "technology"
    assert "embed boom" in result["error"]


@pytest.mark.asyncio
async def test_enrich_tool_normalizes_and_validates_predicates(monkeypatch):
    captured_kwargs: dict = {}

    async def fake_enrich_impl(**kwargs):
        captured_kwargs.update(kwargs)
        return {
            "vector_chunks": [],
            "kg_matches": [],
            "errors": {},
            "budget": {"edge_budget": kwargs.get("edge_budget"), "returned": 0, "truncated": False},
            "warnings": [],
        }

    monkeypatch.setattr(srv, "_enrich_impl", fake_enrich_impl)
    monkeypatch.setattr(srv, "_get_known_predicates", lambda: {"CONTAINS", "REQUIRES_ROLE"})

    fn = await _fn("enrich")
    result = await fn(query="X", predicates=["contains", "bogus_pred"])

    assert captured_kwargs["predicates"] == ["CONTAINS", "BOGUS_PRED"]
    assert any("bogus_pred" in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_enrich_tool_skips_predicate_validation_when_schema_unavailable(monkeypatch):
    """_get_known_predicates() -> None (Arango down) must not crash or warn
    spuriously; predicates still forwarded UPPER-cased to the impl."""
    captured_kwargs: dict = {}

    async def fake_enrich_impl(**kwargs):
        captured_kwargs.update(kwargs)
        return {
            "vector_chunks": [],
            "kg_matches": [],
            "errors": {},
            "budget": {"edge_budget": kwargs.get("edge_budget"), "returned": 0, "truncated": False},
            "warnings": [],
        }

    monkeypatch.setattr(srv, "_enrich_impl", fake_enrich_impl)
    monkeypatch.setattr(srv, "_get_known_predicates", lambda: None)

    fn = await _fn("enrich")
    result = await fn(query="X", predicates=["contains"])

    assert captured_kwargs["predicates"] == ["CONTAINS"]
    assert not any("contains" in w.lower() for w in result["warnings"])
    assert not any("unknown predicates" in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_enrich_tool_default_top_k_is_5():
    import inspect

    from server import enrich as tool

    fn = tool.fn if hasattr(tool, "fn") else tool  # FastMCP wraps the coroutine
    assert inspect.signature(fn).parameters["top_k"].default == 5


@pytest.mark.asyncio
async def test_enrich_tool_defaults_match_tuned_values():
    """The shipped enrich defaults must match the sweep-chosen knee (edge_budget=60, top_k=5).

    Guards against the wired tool default silently drifting from the value
    the PR 6 (#44) re-tune picked (see
    battery_results/2026-07-20-pr6-final-sweep.md and
    mcp/tests/gold/PR6-EVIDENCE.md).
    """
    import inspect

    from server import enrich as tool

    fn = tool.fn if hasattr(tool, "fn") else tool  # FastMCP wraps the coroutine
    params = inspect.signature(fn).parameters
    assert params["edge_budget"].default == 60
    assert params["top_k"].default == 5


def test_coverage_only_tool_defaults():
    """enrich defaults coverage_only True; kg_neighbors and kg_path default
    False (spec §2/§9.2 R2) -- guards the three tool-level defaults directly
    against a drift that every functional test above would miss, since they
    all pass an explicit fake and never exercise the parameter default."""
    import inspect

    from server import enrich, kg_neighbors, kg_path

    for tool, expected in ((enrich, True), (kg_neighbors, False), (kg_path, False)):
        fn = tool.fn if hasattr(tool, "fn") else tool
        assert inspect.signature(fn).parameters["coverage_only"].default is expected


@pytest.mark.asyncio
async def test_enrich_tool_forwards_coverage_only(monkeypatch):
    captured: dict = {}

    async def fake_enrich_impl(**kwargs):
        captured.update(kwargs)
        return {
            "vector_chunks": [],
            "kg_matches": [],
            "errors": {},
            "budget": {"edge_budget": 60},
            "warnings": [],
            "grounding": {"tier": "none", "reasons": []},
        }

    monkeypatch.setattr(srv, "_enrich_impl", fake_enrich_impl)
    fn = await _fn("enrich")
    await fn(query="q", entity_hints=["X"], top_k=5, coverage_only=False)
    assert captured["coverage_only"] is False


@pytest.mark.asyncio
async def test_kg_neighbors_forwards_coverage_only(monkeypatch):
    captured: dict = {}
    fake = MagicMock()

    def record_neighbors(entity_id, depth=1, types=None, limit=100, coverage_only=False):
        captured["coverage_only"] = coverage_only
        return {"nodes": [], "edges": []}

    fake.neighbors = record_neighbors
    monkeypatch.setattr(srv, "_get_arango", lambda: fake)
    fn = await _fn("kg_neighbors")
    await fn(entity_id="entities_v2/x", coverage_only=True)
    assert captured["coverage_only"] is True


@pytest.mark.asyncio
async def test_kg_path_forwards_coverage_only(monkeypatch):
    captured: dict = {}
    fake = MagicMock()

    def record_shortest_path(from_id, to_id, max_hops=4, coverage_only=False):
        captured["coverage_only"] = coverage_only
        return {"nodes": [], "edges": []}

    fake.shortest_path = record_shortest_path
    monkeypatch.setattr(srv, "_get_arango", lambda: fake)
    fn = await _fn("kg_path")
    await fn(from_id="entities_v2/x", to_id="entities_v2/y", coverage_only=True)
    assert captured["coverage_only"] is True


@pytest.mark.asyncio
async def test_kg_neighbors_reports_truncation(monkeypatch):
    fake = MagicMock()
    fake.neighbors = MagicMock(
        return_value={
            "nodes": [],
            "edges": [{"id": f"e{i}"} for i in range(100)],
            "fetched": 100,
        }
    )
    monkeypatch.setattr(srv, "_get_arango", lambda: fake)

    fn = await _fn("kg_neighbors")
    result = await fn(entity_id="entities_v2/x", limit=100)
    assert result["truncation"] == {"truncated": True, "available": None, "returned": 100}


@pytest.mark.asyncio
async def test_kg_neighbors_available_none_when_depth_not_1(monkeypatch):
    """count_edges is a depth-1-only count; it isn't a valid ceiling for a
    multi-hop `returned`, so `available` must stay None at depth > 1 even
    when `types` is given."""
    fake = MagicMock()
    fake.neighbors = MagicMock(return_value={"nodes": [], "edges": [{"id": "e1"}], "fetched": 1})
    fake.count_edges = MagicMock(return_value=1)
    monkeypatch.setattr(srv, "_get_arango", lambda: fake)

    fn = await _fn("kg_neighbors")
    result = await fn(entity_id="entities_v2/x", depth=2, types=["USES"])
    assert result["truncation"]["available"] is None
    fake.count_edges.assert_not_called()


@pytest.mark.asyncio
async def test_kg_neighbors_count_edges_failure_keeps_payload(monkeypatch):
    """A count_edges error is secondary enrichment failing, not a neighbors()
    failure — the already-fetched nodes/edges must survive."""
    from arango_client import ArangoError

    fake = MagicMock()
    fake.neighbors = MagicMock(
        return_value={
            "nodes": [{"id": "entities_v2/y", "name": "Y", "type": "Module"}],
            "edges": [{"id": "e1", "predicate": "USES"}],
            "fetched": 1,
        }
    )
    fake.count_edges = MagicMock(side_effect=ArangoError("count boom"))
    monkeypatch.setattr(srv, "_get_arango", lambda: fake)

    fn = await _fn("kg_neighbors")
    result = await fn(entity_id="entities_v2/x", depth=1, types=["USES"])
    assert result["edges"] == [{"id": "e1", "predicate": "USES"}]
    assert result["nodes"] == [{"id": "entities_v2/y", "name": "Y", "type": "Module"}]
    assert result["truncation"]["available"] is None
    assert "error" not in result


@pytest.mark.asyncio
async def test_vector_search_warns_when_lexical_degraded(monkeypatch):
    monkeypatch.setattr(srv, "_lexical_status", "absent")
    monkeypatch.setattr(srv, "_maybe_reprobe", _async_noop)
    out = await srv.vector_search(query="q")
    assert out["warnings"] == ["lexical lane degraded — chunk_text index not ready"]


@pytest.mark.asyncio
async def test_vector_search_no_warnings_when_ready(monkeypatch):
    monkeypatch.setattr(srv, "_lexical_status", "ready")
    out = await srv.vector_search(query="q")
    assert out["warnings"] == []


@pytest.mark.asyncio
async def test_vector_search_error_and_unknown_collection_paths_carry_warnings(monkeypatch):
    monkeypatch.setattr(srv, "_lexical_status", "ready")
    out = await srv.vector_search(query="q", collection="nope")
    assert out["warnings"] == [] and "error" in out


@pytest.mark.asyncio
async def test_enrich_carries_degraded_note_even_without_identifier_tokens(monkeypatch):
    monkeypatch.setattr(srv, "_lexical_status", "absent")
    monkeypatch.setattr(srv, "_maybe_reprobe", _async_noop)
    out = await srv.enrich(query="plain prose question")
    assert any("lexical lane degraded" in w for w in out["warnings"])


@pytest.mark.asyncio
async def test_kg_path_description_carries_the_hub_caveat():
    """A tool's description is the only guidance that reaches EVERY caller.

    The slash command and the README carry this caveat, but neither travels to Claude
    Desktop or to a model that simply picks the tool itself from a plain prompt — which is
    the common case. Every other tool here already states its own trap (enrich the
    do-not-fabricate contract, kg_neighbors the depth/predicate warning); kg_path was the
    one that did not.
    """
    from server import kg_path as tool

    fn = tool.fn if hasattr(tool, "fn") else tool  # FastMCP wraps the coroutine
    doc = " ".join((fn.__doc__ or "").split())
    assert "hub" in doc.lower(), "kg_path must warn that hub-mediated paths are weak evidence"
    assert "no_path" in doc, "kg_path must present no_path as a legitimate answer"


# --- staleness notice (see specs/2026-08-25-embeddington-update-staleness-design) ---


@pytest.mark.asyncio
async def test_a_very_stale_install_is_mentioned_once(monkeypatch):
    """The person whose updates stopped is not running the installer — they are here.
    This is the only surface that reaches them, so it fires; and it fires ONCE, because a
    query response is not a notification bus."""
    monkeypatch.setattr(srv, "_stale_notice", "unchecked")
    monkeypatch.setattr(srv, "_startup_staleness_notice", lambda: "install is 47 days stale")
    monkeypatch.setattr(srv, "_maybe_reprobe", _async_noop)

    tool = await srv.mcp.get_tool("enrich")
    first = await tool.fn(query="anything")
    assert any("47 days stale" in w for w in first["warnings"])

    second = await tool.fn(query="anything")
    assert not any("47 days stale" in w for w in second["warnings"])


@pytest.mark.asyncio
async def test_a_current_install_is_never_mentioned(monkeypatch):
    monkeypatch.setattr(srv, "_stale_notice", "unchecked")
    monkeypatch.setattr(srv, "_startup_staleness_notice", lambda: None)
    monkeypatch.setattr(srv, "_maybe_reprobe", _async_noop)

    tool = await srv.mcp.get_tool("enrich")
    result = await tool.fn(query="anything")
    assert not any("stale" in w for w in result["warnings"])


def test_a_broken_record_lookup_never_breaks_a_query(monkeypatch):
    """An advisory line is never a reason for a tool call to fail — a missing, unreadable,
    or corrupt state directory must degrade to silence, not to an error in the response."""
    update_record = pytest.importorskip(
        "installer.update_record",
        reason="the MCP suite runs without the installer package installed, which is the "
        "deployment shape test_a_server_without_the_installer_package_stays_quiet covers",
    )

    def boom():
        raise RuntimeError("state dir on fire")

    monkeypatch.setattr(update_record, "read_record", boom)
    monkeypatch.setattr(srv, "_consumer_managed", lambda: True)  # past the clone gate
    monkeypatch.setattr(srv, "_stale_notice", "unchecked")
    assert srv._startup_staleness_notice() is None
    assert srv._consume_stale_notice() is None


def test_a_server_without_the_installer_package_stays_quiet(monkeypatch):
    """The server can be deployed with only mcp/requirements.txt — CI's own unit-mcp job
    is exactly that shape. With no installer package there is no record to read, and the
    right behaviour is silence rather than an import error mid-query."""
    import sys

    monkeypatch.setitem(sys.modules, "installer", None)
    monkeypatch.setattr(srv, "_consumer_managed", lambda: True)  # past the clone gate
    monkeypatch.setattr(srv, "_stale_notice", "unchecked")
    assert srv._startup_staleness_notice() is None
