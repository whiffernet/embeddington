"""Tests for the Neo4j replacement of QdrantSearchClient (#149).

Unit tests use a fake async driver and run everywhere. Tests marked
``integration`` compare against the battery Qdrant (``localhost:19411``) with
the Neo4j test DB (Bolt ``localhost:19414``) and the embed endpoint
(``localhost:18100``); they skip cleanly when any of those is unreachable.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
from pathlib import Path

import config
import httpx
import neo4j_vector_client as nvc
import pytest
from neo4j_vector_client import Neo4jError, Neo4jVectorClient
from qdrant_client import QdrantError, QdrantSearchClient
from tests.neo4j_eval.safety import SCRATCH_ROOT

FIXTURES = Path(__file__).parent / "fixtures" / "neo4j_mapping"


# --- fake async driver -------------------------------------------------------


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    async def data(self):
        return list(self._rows)


class _FakeSession:
    def __init__(self, driver, kwargs):
        self._driver = driver
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def run(self, query, parameters=None, **kw):
        text = getattr(query, "text", query)
        if text == getattr(nvc, "BINDING_QUERY", None):
            self._driver.binding_calls += 1
            if self._driver.raises is not None:
                raise self._driver.raises
            return _FakeResult(self._driver.binding_rows())
        self._driver.calls.append(
            {
                "query": text,
                "params": dict(parameters or {}, **kw),
                "session": self.kwargs,
                "timeout": getattr(query, "timeout", None),
            }
        )
        if self._driver.raises is not None:
            raise self._driver.raises
        return _FakeResult(self._driver.responder(text, parameters or {}))


class FakeDriver:
    """Records every query; answers via ``responder(text, params) -> rows``.

    The collection-binding query (``nvc.BINDING_QUERY``) is answered from
    ``bound`` (the ``qdrant_collection`` the loader stamped on ``:CollectionMeta``;
    a list means several meta nodes, ``None`` means none) and logged in
    ``binding_calls`` instead of ``calls``, so per-query assertions stay exact.
    """

    def __init__(self, responder=None, raises=None, bound="technology"):
        self.calls: list[dict] = []
        self.binding_calls = 0
        self.responder = responder or (lambda text, params: [])
        self.raises = raises
        self.bound = bound
        self.closed = False

    def binding_rows(self) -> list[dict]:
        if self.bound is None:
            return []
        names = self.bound if isinstance(self.bound, list) else [self.bound]
        return [{"collection": n} for n in names]

    def session(self, **kwargs):
        return _FakeSession(self, kwargs)

    async def close(self):
        self.closed = True


def _client(driver, **kw) -> Neo4jVectorClient:
    args = dict(
        uri="bolt://localhost:19414",
        user="neo4j",
        password="pw",
        database="neo4j",
        collection="technology",
        timeout=7.0,
    )
    args.update(kw)
    return Neo4jVectorClient(**args, driver=driver)


def _point_props(**overrides) -> dict:
    """Chunk-node properties as the loader writes them (from the T3 fixture)."""
    from neo4j_mapping import point_to_chunk

    point = json.loads((FIXTURES / "point.json").read_text())
    props = point_to_chunk(point)
    props.update(overrides)
    return props


# --- error type --------------------------------------------------------------


def test_neo4j_error_is_caught_by_existing_qdrant_handlers():
    # enrich._vector_side catches QdrantError on the dense lane.
    assert issubclass(Neo4jError, QdrantError)


# --- score conversion --------------------------------------------------------


@pytest.mark.parametrize("neo, cos", [(1.0, 1.0), (0.5, 0.0), (0.0, -1.0), (0.75, 0.5)])
def test_to_cosine_inverts_neo4j_normalisation(neo, cos):
    assert nvc.to_cosine(neo) == pytest.approx(cos, abs=1e-12)


# --- float32 score precision (live-phase fix, dataset C) --------------------


def _f32_bits(x: float) -> bytes:
    import struct

    return struct.pack("<f", x)


@pytest.mark.parametrize(
    "x, expected_repr",
    [
        (0.6539943218231201, "0.6539943"),
        (0.1, "0.1"),
        (1 / 3, "0.33333334"),
        (0.5000000149011612, "0.5"),
        (-0.2718281828459045, "-0.27182817"),
        (0.9999999999, "1.0"),
        (0.65399426, "0.65399426"),
        (0.0, "0.0"),
        (-1.0, "-1.0"),
    ],
)
def test_float32_shortest_known_values(x, expected_repr):
    assert repr(nvc.float32_shortest(x)) == expected_repr


@pytest.mark.parametrize("seed", range(5))
def test_float32_shortest_matches_numpy_and_round_trips(seed):
    import random

    np = pytest.importorskip("numpy")
    rng = random.Random(seed)
    for _ in range(2000):
        x = rng.uniform(-1.0, 1.0)
        got = nvc.float32_shortest(x)
        assert repr(got) == str(np.float32(x))
        assert _f32_bits(got) == _f32_bits(x)  # same float32 value


def test_props_to_result_score_has_float32_shortest_repr():
    # Neo4j's float64 normalised score: (1 + 0.6539943218231201) / 2
    res = nvc.props_to_result({"id": "a", "text": "t"}, (1 + 0.6539943218231201) / 2)
    assert repr(res["score"]) == "0.6539943"
    assert len(repr(res["score"])) <= 11  # sign + "0." + at most 9 significant digits


@pytest.mark.asyncio
async def test_both_lanes_return_float32_scores():
    rows = [{"props": {"id": "a", "text": "t cmdb"}, "score": 0.8269971609115601}]
    drv = FakeDriver(lambda t, p: rows)
    dense = await _client(drv).search([0.0], limit=1)
    lex = await _client(drv).search([0.0], limit=1, match_text="cmdb")
    for r in dense + lex:
        assert repr(r["score"]) == "0.6539943"


@pytest.mark.parametrize("cos", [0.2, 0.49, 0.51, 0.75, 0.499999, 0.500001])
def test_threshold_unchanged_for_non_borderline_scores(cos):
    from hybrid import apply_threshold

    raw = {"id": "a", "score": cos}
    rounded = {"id": "a", "score": nvc.float32_shortest(cos)}
    assert apply_threshold([raw], 0.5) == [raw] if cos >= 0.5 else apply_threshold([raw], 0.5) == []
    assert bool(apply_threshold([rounded], 0.5)) == bool(apply_threshold([raw], 0.5))


# --- Qdrant word tokenizer reference ----------------------------------------


@pytest.mark.parametrize(
    "text, tokens",
    [
        ("cmdb_rel_ci", ["cmdb", "rel", "ci"]),
        ("com.snc.discovery", ["com", "snc", "discovery"]),
        ("CMDB-Rel CI2", ["cmdb", "rel", "ci2"]),
        ('cmdb_ci*"(', ["cmdb", "ci"]),
        ("  ", []),
        ("v1.2", ["v1", "2"]),
        ("Ünïcode_wörd", ["ünïcode", "wörd"]),
    ],
)
def test_qdrant_word_tokens(text, tokens):
    assert nvc.qdrant_word_tokens(text) == tokens


# --- Lucene escaping and full-text query ------------------------------------


def test_escape_lucene_escapes_every_special_character():
    special = '+-&|!(){}[]^"~*?:\\/'
    escaped = nvc.escape_lucene(special)
    for ch in special:
        assert "\\" + ch in escaped
    assert nvc.escape_lucene("cmdb") == "cmdb"


def test_fulltext_query_requires_every_letter_run():
    assert nvc.fulltext_query("cmdb_rel_ci") == '"cmdb" AND "rel" AND "ci"'


def test_fulltext_query_splits_alnum_tokens_into_letter_runs_and_dedups():
    # The `simple` analyzer indexes letter runs only: ci2 -> ci, sys2sys -> sys.
    assert nvc.fulltext_query("ci2 sys2sys CI") == '"ci" AND "sys"'


def test_fulltext_query_has_no_raw_lucene_syntax_for_hostile_input():
    q = nvc.fulltext_query('cmdb_ci*"( OR title:x')
    assert q == '"cmdb" AND "ci" AND "or" AND "title" AND "x"'


def test_fulltext_query_none_when_no_letters():
    assert nvc.fulltext_query("2024.1") is None
    assert nvc.fulltext_query('*"(') is None


# --- exact MatchText post-filter regexes ------------------------------------


def _py_match(regex: str, text: str) -> bool:
    """Evaluate a generated Java regex with Python's engine (same body syntax)."""
    assert regex.startswith(nvc.JAVA_REGEX_FLAGS)
    body = regex[len(nvc.JAVA_REGEX_FLAGS) :]
    return re.fullmatch(body, text, flags=re.S | re.I) is not None


def _qdrant_matches(match_text: str, doc: str) -> bool:
    doc_tokens = set(nvc.qdrant_word_tokens(doc))
    return all(t in doc_tokens for t in nvc.qdrant_word_tokens(match_text))


_DOCS = [
    "The cmdb_rel_ci table stores relationships.",
    "CMDB REL ci in caps, separated.",
    "cmdbx_rel_ci is a different word",
    "rel and ci but no c-m-d-b",
    "line one\ncmdb\nrel\nci2\nci",
    "com.snc.discovery plugin",
    "com_snc discovery-plugin",
    "the comsnc.discovery thing",
    "cmdb_xrel_ci and xci2 only",
    "cmdbrel ci",
    "",
]


@pytest.mark.parametrize("match_text", ["cmdb_rel_ci", "com.snc.discovery", "ci2", "rel"])
@pytest.mark.parametrize("doc", _DOCS)
def test_token_regexes_reproduce_matchtext_semantics(match_text, doc):
    regexes = nvc.token_regexes(match_text)
    got = all(_py_match(r, doc) for r in regexes)
    assert got == _qdrant_matches(match_text, doc)


def _simple_analyzer(text: str) -> set[str]:
    """Lucene SimpleAnalyzer: maximal runs of letters, lowercased."""
    out, cur = set(), []
    for ch in text:
        if ch.isalpha():
            cur.append(ch.lower())
        elif cur:
            out.add("".join(cur))
            cur = []
    if cur:
        out.add("".join(cur))
    return out


@pytest.mark.parametrize("match_text", ["cmdb_rel_ci", "com.snc.discovery", "ci2", "rel"])
@pytest.mark.parametrize("doc", _DOCS)
def test_fulltext_candidates_are_a_superset_of_matchtext(match_text, doc):
    """Every chunk Qdrant MatchText accepts must be a full-text candidate."""
    if not _qdrant_matches(match_text, doc):
        return
    q = nvc.fulltext_query(match_text)
    terms = re.findall(r'"([^"]+)"', q or "")
    assert set(terms) <= _simple_analyzer(doc)


def test_loader_builds_chunk_text_ft_with_the_analyzer_the_client_requires():
    from tests.neo4j_eval import load_neo4j

    (stmt,) = [s for s in load_neo4j.INDEX_STATEMENTS if "chunk_text_ft" in s]
    assert f"`fulltext.analyzer`: '{nvc.FULLTEXT_ANALYZER}'" in stmt


# --- result-shape mapping ----------------------------------------------------


def test_props_to_result_matches_qdrant_shape():
    props = _point_props(chunk_text="materialised text")
    props.pop("embedding")
    res = nvc.props_to_result(props, 0.9)
    assert set(res) == {"id", "score", "text", "source", "metadata"}
    assert res["id"] == "point-fixture-0001"
    assert res["score"] == pytest.approx(0.8)  # (1 + cos) / 2 = 0.9 -> cos 0.8
    # text from _node_content (top-level text absent), same as Qdrant
    blob = json.loads(props["_node_content"])
    assert res["text"] == blob["text"]
    assert res["source"] == "github-sync"
    for k in ("text", "_node_content", "chunk_text", "embedding", "null_fields"):
        assert k not in res["metadata"]
    # restored nulls come back exactly like Qdrant's payload
    assert res["metadata"]["product"] is None
    assert res["metadata"]["release"] == "brazil"


def test_props_to_result_equals_qdrant_client_mapping_for_same_point():
    """Same point through both clients' mapping code yields equal dicts."""
    point = json.loads((FIXTURES / "point.json").read_text())
    point["payload"]["chunk_text"] = "x"

    def handler(request):
        return httpx.Response(
            200, json={"result": [{"id": point["id"], "score": 0.42, "payload": point["payload"]}]}
        )

    async def qdrant_side():
        c = QdrantSearchClient("http://t:1", "technology", transport=httpx.MockTransport(handler))
        try:
            return (await c.search([0.0] * 4))[0]
        finally:
            await c.close()

    expected = asyncio.run(qdrant_side())
    props = _point_props(chunk_text="x")
    props.pop("embedding")
    got = nvc.props_to_result(props, (1 + 0.42) / 2)
    assert got == {**expected, "score": pytest.approx(0.42)}


def test_props_to_result_drops_chunks_without_text():
    props = {"id": "a", "source": "s", "text": "", "null_fields": ["_node_content"]}
    assert nvc.props_to_result(props, 0.9) is None


def test_props_to_result_source_falls_back_to_file_name():
    res = nvc.props_to_result({"id": "a", "text": "t", "file_name": "f.md"}, 1.0)
    assert res["source"] == "f.md"


# --- query building through the client --------------------------------------


@pytest.mark.asyncio
async def test_vector_search_uses_vector_index_and_converts_scores():
    props = _point_props()
    props["embedding"] = None  # the query projects the embedding away

    def responder(text, params):
        return [{"props": props, "score": 0.95}]

    drv = FakeDriver(responder)
    out = await _client(drv).search([0.1] * 4, limit=3)
    call = drv.calls[0]
    assert "db.index.vector.queryNodes" in call["query"]
    assert "'chunk_embedding'" in call["query"]
    assert "embedding: null" in call["query"]
    assert ":Chunk" in call["query"]
    assert call["params"]["k"] == 3
    assert call["params"]["candidates"] == 500
    assert call["params"]["vector"] == [0.1] * 4
    assert call["session"]["database"] == "neo4j"
    assert call["timeout"] == 7.0
    assert out[0]["score"] == pytest.approx(0.9)
    assert out[0]["id"] == props["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit, candidates", [(1, 500), (10, 500), (100, 500), (500, 500), (650, 650)]
)
async def test_vector_search_oversamples_hnsw_candidates(limit, candidates):
    """Lucene HNSW breadth equals k; query max(limit, 500) then rerank exactly."""
    drv = FakeDriver()
    await _client(drv).search([0.0], limit=limit)
    assert drv.calls[0]["params"]["candidates"] == candidates
    assert drv.calls[0]["params"]["k"] == limit


def test_vector_candidates_default_is_500():
    """Pin the measured default: k=100 recall@10 0.976, k=500 0.998 (#149)."""
    assert nvc.VECTOR_CANDIDATES == 500


@pytest.mark.asyncio
async def test_vector_candidates_env_override(monkeypatch):
    monkeypatch.setenv("EMBEDDINGTON_NEO4J_VECTOR_CANDIDATES", "40")
    drv = FakeDriver()
    await _client(drv).search([0.0], limit=3)
    assert drv.calls[0]["params"]["candidates"] == 40
    await _client(drv).search([0.0], limit=60)
    assert drv.calls[1]["params"]["candidates"] == 60


@pytest.mark.parametrize("bad", ["0", "-5", "many"])
def test_vector_candidates_env_invalid_raises(monkeypatch, bad):
    monkeypatch.setenv("EMBEDDINGTON_NEO4J_VECTOR_CANDIDATES", bad)
    with pytest.raises(ValueError, match="EMBEDDINGTON_NEO4J_VECTOR_CANDIDATES"):
        _client(FakeDriver())


def test_vector_query_reranks_candidates_by_exact_cosine():
    q = nvc.VECTOR_QUERY
    assert "queryNodes('chunk_embedding', $candidates, $vector) YIELD node " in q
    assert "YIELD node, score" not in q  # the approximate index score is discarded
    exact = q.index("vector.similarity.cosine(node.embedding, $vector) AS score")
    assert exact < q.index("ORDER BY score DESC, node.id") < q.index("LIMIT $k")
    assert q.index("LIMIT $k") < q.index("RETURN node {.*, embedding: null} AS props, score")


@pytest.mark.asyncio
async def test_vector_search_returns_exact_cosine_scores():
    # The row score is the exact (1+cos)/2 from vector.similarity.cosine.
    rows = [
        {"props": {"id": "a", "text": "t"}, "score": 0.8125},
        {"props": {"id": "b", "text": "t"}, "score": 0.5},
    ]
    out = await _client(FakeDriver(lambda t, p: rows)).search([0.0], limit=2)
    assert [r["score"] for r in out] == [0.625, 0.0]


@pytest.mark.asyncio
async def test_vector_search_skips_textless_rows():
    rows = [
        {"props": {"id": "a", "text": ""}, "score": 0.9},
        {"props": {"id": "b", "text": "ok"}, "score": 0.8},
    ]
    out = await _client(FakeDriver(lambda t, p: rows)).search([0.0], limit=2)
    assert [r["id"] for r in out] == ["b"]


@pytest.mark.asyncio
async def test_lexical_search_uses_fulltext_candidates_regex_filter_and_exact_cosine():
    drv = FakeDriver(lambda t, p: [{"props": {"id": "a", "text": "t"}, "score": 1.0}])
    await _client(drv).search([0.2] * 4, limit=25, match_text="cmdb_rel_ci")
    call = drv.calls[0]
    q = call["query"]
    assert "db.index.fulltext.queryNodes('chunk_text_ft'" in q
    assert "WHERE node:Chunk" in q
    assert "vector.similarity.cosine" in q
    assert "=~" in q and "$regexes" in q
    assert "ORDER BY score DESC" in q and "LIMIT $k" in q
    assert call["params"]["lucene"] == '"cmdb" AND "rel" AND "ci"'
    assert call["params"]["regexes"] == nvc.token_regexes("cmdb_rel_ci")
    assert call["params"]["k"] == 25
    # every value is a parameter -- the hostile token never reaches the text
    assert "cmdb" not in q


@pytest.mark.asyncio
async def test_lexical_search_with_hostile_text_returns_list_and_parameterises():
    drv = FakeDriver(lambda t, p: [])
    out = await _client(drv).search([0.0], limit=5, match_text='cmdb_ci*"(')
    assert out == []
    assert drv.calls[0]["params"]["lucene"] == '"cmdb" AND "ci"'
    assert '*"(' not in drv.calls[0]["query"]


@pytest.mark.asyncio
async def test_lexical_search_digit_only_tokens_scan_with_regex_filter():
    drv = FakeDriver(lambda t, p: [])
    await _client(drv).search([0.0], limit=5, match_text="7.4")
    q = drv.calls[0]["query"]
    assert "fulltext" not in q
    assert "MATCH (node:Chunk)" in q
    assert drv.calls[0]["params"]["regexes"] == nvc.token_regexes("7.4")


@pytest.mark.asyncio
async def test_lexical_search_without_any_token_returns_empty_without_query():
    drv = FakeDriver()
    assert await _client(drv).search([0.0], limit=5, match_text='*"(') == []
    assert drv.calls == []


@pytest.mark.asyncio
async def test_empty_match_text_is_vector_only_like_qdrant():
    drv = FakeDriver()
    await _client(drv).search([0.0], limit=5, match_text="")
    assert "db.index.vector.queryNodes" in drv.calls[0]["query"]


@pytest.mark.asyncio
async def test_driver_errors_raise_neo4j_error():
    from neo4j.exceptions import ServiceUnavailable

    with pytest.raises(Neo4jError):
        await _client(FakeDriver(raises=ServiceUnavailable("down"))).search([0.0])


# --- chunk_text_status -------------------------------------------------------


def _index_rows(state="ONLINE", analyzer="simple"):
    return [
        {
            "name": "chunk_text_ft",
            "state": state,
            "options": {"indexConfig": {"fulltext.analyzer": analyzer}},
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows, expected",
    [
        (_index_rows(), "ready"),
        (_index_rows(state="POPULATING"), "building"),
        ([], "absent"),
        (_index_rows(analyzer="standard-no-stop-words"), "absent"),
        (_index_rows(state="FAILED"), "unavailable"),
    ],
)
async def test_chunk_text_status(rows, expected):
    drv = FakeDriver(lambda t, p: rows)
    assert await _client(drv).chunk_text_status() == expected
    assert "SHOW INDEXES" in drv.calls[0]["query"]


@pytest.mark.asyncio
async def test_chunk_text_status_unavailable_on_error():
    from neo4j.exceptions import ServiceUnavailable

    assert (
        await _client(FakeDriver(raises=ServiceUnavailable("x"))).chunk_text_status()
        == "unavailable"
    )


# --- probes ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_probe_collection_ok_when_vector_index_online():
    drv = FakeDriver(lambda t, p: [{"name": "chunk_embedding", "state": "ONLINE"}])
    assert await _client(drv).probe_collection("technology") == (True, "")
    assert await _client(drv).can_read_collection("technology") is True


@pytest.mark.asyncio
async def test_probe_collection_reports_missing_index():
    ok, detail = await _client(FakeDriver(lambda t, p: [])).probe_collection("technology")
    assert not ok and "chunk_embedding" in detail and "technology" in detail


@pytest.mark.asyncio
async def test_probe_collection_retries_unavailable_then_reports():
    from neo4j.exceptions import ServiceUnavailable

    drv = FakeDriver(raises=ServiceUnavailable("down"))
    ok, detail = await _client(drv).probe_collection("technology", retries=2, backoff=0.0)
    assert not ok and "no response" in detail
    assert len(drv.calls) == 3


@pytest.mark.asyncio
async def test_probe_collection_auth_error_is_not_retried():
    from neo4j.exceptions import AuthError

    drv = FakeDriver(raises=AuthError("bad creds"))
    ok, detail = await _client(drv).probe_collection("technology", retries=3, backoff=0.0)
    assert not ok and "NEO4J" in detail
    assert len(drv.calls) == 1


# --- collection binding (fail closed) ------------------------------------------

ONLINE = [{"name": "chunk_embedding", "state": "ONLINE"}]


@pytest.mark.asyncio
async def test_probe_collection_refuses_a_collection_the_db_was_not_loaded_with():
    # dataset C loaded (meta stamped technology_c): 'technology' must not probe OK
    drv = FakeDriver(lambda t, p: ONLINE, bound="technology_c")
    ok, detail = await _client(drv).probe_collection("technology")
    assert not ok
    assert "'technology_c'" in detail and "'technology'" in detail
    assert await _client(drv).can_read_collection("technology") is False


@pytest.mark.asyncio
async def test_probe_collection_accepts_the_loaded_collection():
    # the sweep's dataset C: DEFAULT_QDRANT_COLLECTION=technology_c on a C load
    drv = FakeDriver(lambda t, p: ONLINE, bound="technology_c")
    assert await _client(drv, collection="technology_c").probe_collection("technology_c") == (
        True,
        "",
    )
    assert drv.binding_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [None, ["technology", "technology"], ""])
async def test_probe_collection_refuses_missing_or_ambiguous_binding(bound):
    drv = FakeDriver(lambda t, p: ONLINE, bound=bound)
    ok, detail = await _client(drv).probe_collection("technology")
    assert not ok and "CollectionMeta" in detail


@pytest.mark.asyncio
async def test_search_fails_closed_on_wrong_collection_before_any_search_query():
    drv = FakeDriver(lambda t, p: [{"props": {"id": "a", "text": "t"}, "score": 0.9}])
    drv.bound = "technology_c"
    with pytest.raises(Neo4jError, match="technology_c"):
        await _client(drv).search([0.0], limit=1)
    with pytest.raises(Neo4jError):
        await _client(drv).search([0.0], limit=1, match_text="cmdb")
    assert drv.calls == []  # no vector / lexical query ran


@pytest.mark.asyncio
async def test_search_verifies_binding_once_per_client():
    drv = FakeDriver(lambda t, p: [{"props": {"id": "a", "text": "t"}, "score": 0.9}])
    c = _client(drv)
    await c.search([0.0], limit=1)
    await c.search([0.0], limit=1, match_text="cmdb")
    assert drv.binding_calls == 1 and len(drv.calls) == 2


@pytest.mark.asyncio
async def test_close_closes_driver():
    drv = FakeDriver()
    await _client(drv).close()
    assert drv.closed


def test_constructor_does_not_connect():
    c = Neo4jVectorClient("bolt://localhost:1", "u", "p", "neo4j", "technology", 1.0)
    assert c.collection == "technology"


# --- server factory wiring ---------------------------------------------------


def test_get_qdrant_returns_neo4j_client_when_store_neo4j(monkeypatch):
    import server

    monkeypatch.setattr(config, "STORE", "neo4j")
    monkeypatch.setattr(config, "NEO4J_URI", "bolt://localhost:19414")
    monkeypatch.setattr(config, "NEO4J_USER", "neo4j")
    monkeypatch.setattr(config, "NEO4J_PASSWORD", "pw")
    monkeypatch.setattr(config, "NEO4J_DATABASE", "neo4j")
    monkeypatch.setattr(server, "_qdrant_clients", {})
    client = server._get_qdrant("technology")
    assert isinstance(client, Neo4jVectorClient)
    assert client.collection == "technology"
    assert client.uri == "bolt://localhost:19414"
    assert server._get_qdrant("technology") is client


def test_get_qdrant_returns_qdrant_client_by_default(monkeypatch):
    import server

    monkeypatch.setattr(config, "STORE", "arango_qdrant")
    monkeypatch.setattr(server, "_qdrant_clients", {})
    assert isinstance(server._get_qdrant("technology"), QdrantSearchClient)


# --- integration (live phase) ------------------------------------------------

QDRANT_URL = "http://localhost:19411"
NEO4J_URI = "bolt://localhost:19414"
EMBED_URL = "http://localhost:18100/embed"
DATASET = os.environ.get("NEO4J_EVAL_DATASET", "P")
SCRATCH = SCRATCH_ROOT
N_QUERIES = 30


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _live_settings() -> dict:
    """Collection + password for the live stack, or skip."""
    from tests.neo4j_eval.safety import assert_test_endpoint

    for url in (QDRANT_URL, NEO4J_URI, EMBED_URL):
        assert_test_endpoint(url)
    for port in (19411, 19413, 19414, 18100):
        if not _port_open(port):
            pytest.skip(f"test stack not reachable (port {port})")
    try:
        from tests.neo4j_eval.stage_data import load_test_env

        password = load_test_env()["NEO4J_PASSWORD"]
    except (OSError, KeyError) as exc:
        pytest.skip(f"no Neo4j test credentials: {type(exc).__name__}")
    manifest = SCRATCH / DATASET / "manifest.json"
    collection = (
        json.loads(manifest.read_text()).get("qdrant_collection")
        if manifest.exists()
        else "technology"
    ) or "technology"
    return {"collection": collection, "password": password}


@pytest.fixture
def live():
    """Matched (neo4j, qdrant, embed) clients on the test stack."""
    from embedding_client import EmbeddingClient

    s = _live_settings()
    index = config.ALLOWED_QDRANT_COLLECTIONS.get(s["collection"], "technology")
    return {
        "neo": lambda: Neo4jVectorClient(
            NEO4J_URI, "neo4j", s["password"], "neo4j", s["collection"], 60.0
        ),
        "qdrant": lambda: QdrantSearchClient(QDRANT_URL, s["collection"], timeout=60.0),
        "embed": lambda: EmbeddingClient(EMBED_URL, index=index, timeout=60.0),
        "collection": s["collection"],
    }


def _battery_texts() -> list[str]:
    """Up to 30 fixed, deterministic query texts: battery queries, then hints."""
    from tests.battery_queries import IDENTIFIER_QUERIES, QUERIES

    texts: list[str] = []
    for q in [*QUERIES, *IDENTIFIER_QUERIES]:
        for t in [q["query"], *(q.get("entity_hints") or [])]:
            if t not in texts:
                texts.append(t)
    return texts[:N_QUERIES]


async def _query_vectors(live) -> list[list[float]]:
    """30 fixed vectors: embedded battery texts, padded with stored chunk vectors."""
    embed = live["embed"]()
    try:
        vecs = await embed.embed_batch(_battery_texts())
    finally:
        await embed.close()
    if len(vecs) < N_QUERIES:
        neo = live["neo"]()
        try:
            rows = await neo._run(
                "MATCH (c:Chunk) RETURN c.embedding AS v ORDER BY c.id LIMIT $n",
                {"n": N_QUERIES - len(vecs)},
            )
        finally:
            await neo.close()
        vecs += [list(r["v"]) for r in rows]
    return vecs


@pytest.mark.integration
@pytest.mark.asyncio
async def test_search_parity_vector_only(live):
    vecs = await _query_vectors(live)
    neo, qd = live["neo"](), live["qdrant"]()
    jaccards, score_gaps = [], []
    try:
        for v in vecs:
            a = {r["id"]: r for r in await neo.search(v, limit=10)}
            b = {r["id"]: r for r in await qd.search(v, limit=10)}
            union = set(a) | set(b)
            jaccards.append(len(set(a) & set(b)) / len(union) if union else 1.0)
            for cid in set(a) & set(b):
                score_gaps.append(abs(a[cid]["score"] - b[cid]["score"]))
                assert a[cid]["text"] == b[cid]["text"]
                assert a[cid]["source"] == b[cid]["source"]
                assert a[cid]["metadata"] == b[cid]["metadata"]
    finally:
        await neo.close()
        await qd.close()
    assert len(vecs) == N_QUERIES
    assert sum(jaccards) / len(jaccards) >= 0.95, jaccards
    assert max(score_gaps, default=0.0) <= 1e-4


def _identifier_tokens() -> list[str]:
    from hybrid import extract_identifier_tokens
    from tests.battery_queries import IDENTIFIER_QUERIES, QUERIES

    toks: list[str] = []
    for q in [*IDENTIFIER_QUERIES, *QUERIES]:
        for t in extract_identifier_tokens(q["query"]):
            if t not in toks:
                toks.append(t)
    return toks


@pytest.mark.integration
@pytest.mark.asyncio
async def test_lexical_lane_parity(live):
    tokens = _identifier_tokens()
    assert tokens, "identifier cohort produced no tokens"
    embed = live["embed"]()
    try:
        vecs = await embed.embed_batch([f"What is {t}?" for t in tokens])
    finally:
        await embed.close()
    neo, qd = live["neo"](), live["qdrant"]()
    try:
        for tok, v in zip(tokens, vecs):
            limit = 25  # enrich's lexical depth max(top_k*2, 25) at battery top_k
            a = [r["id"] for r in await neo.search(v, limit=limit, match_text=tok)]
            b = [r["id"] for r in await qd.search(v, limit=limit, match_text=tok)]
            assert set(a) == set(b), (tok, sorted(set(a) ^ set(b)))
    finally:
        await neo.close()
        await qd.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_lexical_lane_escapes_lucene_syntax(live):
    neo = live["neo"]()
    try:
        out = await neo.search([0.01] * 1024, limit=5, match_text='cmdb_ci*"(')
    finally:
        await neo.close()
    assert isinstance(out, list)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_meta_never_returned(live):
    neo = live["neo"]()
    try:
        meta = await neo._run("MATCH (m:CollectionMeta) RETURN m.id AS id", {})
        meta_ids = {r["id"] for r in meta}
        hits = await neo.search([0.0] * 1023 + [1.0], limit=50)
        lex = await neo.search([0.0] * 1023 + [1.0], limit=50, match_text="collection_meta")
    finally:
        await neo.close()
    assert not meta_ids & {r["id"] for r in hits + lex}


@pytest.mark.integration
@pytest.mark.asyncio
async def test_empty_text_chunk_searchable(live):
    """A chunk with empty/missing chunk_text is still in the vector index."""
    neo, qd = live["neo"](), live["qdrant"]()
    try:
        rows = await neo._run(
            "MATCH (c:Chunk) WHERE c.chunk_text IS NULL OR c.chunk_text = '' "
            "RETURN c.id AS id, c.embedding AS v ORDER BY c.id LIMIT 1",
            {},
        )
        if not rows:
            pytest.skip("dataset has no empty-chunk_text chunk")
        cid, v = rows[0]["id"], list(rows[0]["v"])
        a = await neo.search(v, limit=5)
        b = await qd.search(v, limit=5)
    finally:
        await neo.close()
        await qd.close()
    # Both clients drop chunks with no recoverable text; when the text is
    # recoverable (e.g. from _node_content) the chunk must come back first.
    assert [r["id"] for r in a][:1] == [r["id"] for r in b][:1]
    if b and b[0]["id"] == cid:
        assert a[0]["id"] == cid
