"""Tests for the Neo4j replacement of ArangoKGClient (#149, tasks 6, 7 and 8).

Unit tests use a fake sync driver whose records carry exactly the RETURN
aliases of the client's Cypher, and run everywhere. Tests marked
``integration`` compare the battery Arango (``localhost:19412``) against the
Neo4j test DB (Bolt ``localhost:19414``) loaded from the same dataset; they
skip cleanly when either is unreachable or the test credentials are absent.
"""

from __future__ import annotations

import json
import os
import random
import re
import socket
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import arango_client as ac
import config
import neo4j_kg_client as nkc
import neo4j_mapping as m
import pytest
from arango_client import (
    COVERAGE_ONLY_EDGE_FILTER,
    FIND_CANDIDATE_CAP,
    NEIGHBORS_POOL_CAP,
    PATH_CANDIDATE_CAP,
    PATH_EXCLUDED_INTERMEDIATE_TYPES,
    PATH_HUB_DEGREE_CEILING,
    ArangoError,
    ArangoKGClient,
    _apply_edge_view,
)
from neo4j_kg_client import Neo4jKGClient, Neo4jKGError
from tests.neo4j_eval.safety import SCRATCH_ROOT

FIXTURES = Path(__file__).parent / "fixtures" / "neo4j_mapping"


# --- fake sync driver ----------------------------------------------------------


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def data(self):
        return list(self._rows)


class _FakeSession:
    def __init__(self, driver, kwargs):
        self._driver = driver
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, query, parameters=None, **kw):
        text = getattr(query, "text", query)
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
    """Records every query; answers via ``responder(text, params) -> rows``."""

    def __init__(self, responder=None, raises=None):
        self.calls: list[dict] = []
        self.responder = responder or (lambda text, params: [])
        self.raises = raises
        self.closed = False

    def session(self, **kwargs):
        return _FakeSession(self, kwargs)

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _v3(monkeypatch):
    monkeypatch.setattr(config, "KG_SCHEMA", "v3")


def _client(responder=None, raises=None) -> tuple[Neo4jKGClient, FakeDriver]:
    drv = FakeDriver(responder, raises)
    return (
        Neo4jKGClient("bolt://localhost:19414", "neo4j", "pw", "neo4j", 7.0, driver=drv),
        drv,
    )


def _entity() -> dict:
    return json.loads((FIXTURES / "entity.json").read_text())


# --- error contract --------------------------------------------------------------


def test_error_is_caught_by_existing_arango_handlers():
    assert issubclass(Neo4jKGError, ArangoError)


def test_constructor_does_not_connect():
    c = Neo4jKGClient("bolt://localhost:1", "u", "p", "neo4j", 1.0)
    assert c.uri == "bolt://localhost:1" and c.database == "neo4j"


def test_driver_errors_raise_kg_error_for_every_method():
    from neo4j.exceptions import ServiceUnavailable

    c, _ = _client(raises=ServiceUnavailable("down"))
    calls = [
        lambda: c.find_entities("incident"),
        lambda: c.get_entity("entities_v3/x"),
        lambda: c.count_edges("entities_v3/x"),
        lambda: c.schema(),
        lambda: c.probe_read(),
        lambda: c.neighbors("entities_v3/x"),
        lambda: c.neighbors_stratified("entities_v3/x"),
        lambda: c.shortest_path("entities_v3/x", "entities_v3/y"),
        lambda: c.shortest_path("entities_v3/x", "entities_v3/x"),
    ]
    for call in calls:
        with pytest.raises(ArangoError, match="ServiceUnavailable"):
            call()


def test_queries_run_read_only_with_timeout_and_database():
    c, drv = _client(lambda t, p: [])
    c.find_entities("x")
    (call,) = drv.calls
    assert call["timeout"] == 7.0
    assert call["session"]["database"] == "neo4j"
    assert call["session"]["default_access_mode"] == "READ"


# --- find_entities ---------------------------------------------------------------

_FIND_KEYS = {"id", "name", "type", "source_documents", "releases", "updated_at", "degree"}


def _find_row(**over) -> dict:
    row = {
        "id": "entities_v3/table__incident",
        "name": "incident",
        "type": "Table",
        "source_documents": ["a.pdf"],
        "releases": ["zurich"],
        "updated_at": "2026-09-09T00:00:00+00:00",
        "degree": 12,
    }
    row.update(over)
    return row


def test_find_query_returns_exactly_arango_keys():
    for alias in _FIND_KEYS:
        assert f" AS {alias}" in nkc.FIND_QUERY
        assert f" AS {alias}" in nkc.FIND_ALL_QUERY


def test_find_entities_parameters_mirror_arango_bind_vars():
    c, drv = _client(lambda t, p: [_find_row()])
    out = c.find_entities("Incident Rules", limit=7)
    assert out == [_find_row()]
    (call,) = drv.calls
    assert call["query"] == nkc.FIND_QUERY
    p = call["params"]
    assert p["needle_lc"] == "incident rules"
    assert p["limit"] == 7
    assert p["cand_cap"] == FIND_CANDIDATE_CAP == 200
    assert p["ft_query"] == '+"incid" +"rule"'
    assert p["loop_weight"] == nkc.SELF_LOOP_DEGREE_WEIGHT


def test_find_entities_returns_only_contract_keys():
    c, _ = _client(lambda t, p: [_find_row(extra="leak")])
    (row,) = c.find_entities("incident")
    assert set(row) == _FIND_KEYS


def test_find_entities_without_tokens_matches_every_entity_like_empty_all():
    # TOKENS(needle) == [] makes ArangoSearch's `[] ALL == c.name` vacuously true.
    c, drv = _client(lambda t, p: [])
    assert c.find_entities('+-&&||!(){}[]^"~*?:\\/') == []
    (call,) = drv.calls
    assert call["query"] == nkc.FIND_ALL_QUERY
    assert "ft_query" not in call["params"]


@pytest.mark.parametrize(
    "hostile",
    ["role:admin AND (x OR y)", 'foo* "bar" baz~2', "a\\b", 'x" OR "1"="1', "c++ -NOT"],
)
def test_find_entities_never_puts_raw_text_in_query(hostile):
    c, drv = _client(lambda t, p: [])
    c.find_entities(hostile)
    (call,) = drv.calls
    assert hostile not in call["query"]
    assert call["params"]["needle_lc"] == hostile.lower()


@pytest.mark.parametrize(
    "text, expected",
    [
        ("incident", '+"incid"'),
        ("Incidents incident", '+"incid"'),  # deduplicated
        ('a"b', '+"a" +"b"'),
        ("role:admin", '+"role:admin"'),  # ':' is MidLetter in Arango's text_en
        ("x\\y", '+"x" +"y"'),
        ("", None),
        ("+-!", None),
    ],
)
def test_fulltext_query_requires_every_text_en_token(text, expected):
    assert nkc.fulltext_query(text) == expected


def test_fulltext_query_escapes_quote_and_backslash_inside_a_token():
    # text_en never emits these, but the builder must still be safe if it did.
    assert nkc._quote_term('a"b\\c') == '"a\\"b\\\\c"'


def test_find_query_shape_mirrors_arango_view_query():
    q = nkc.FIND_QUERY
    # candidate union: norm_en substring (== / STARTS_WITH / escaped LIKE) OR text_en ALL
    assert "e.name_norm CONTAINS $needle_lc" in q
    assert f"db.index.fulltext.queryNodes('{nkc.NAME_FULLTEXT_INDEX}', $ft_query)" in q
    # rank, cap BEFORE degree, then degree sort and limit
    assert q.index("LIMIT $cand_cap") < q.index("loop_weight") < q.index("LIMIT $limit")
    assert "source_documents[0..5]" in q


# --- get_entity ------------------------------------------------------------------


def test_get_entity_without_slash_raises_arango_message():
    c, drv = _client()
    with pytest.raises(ArangoError, match=r"invalid entity_id \(must include collection\): x"):
        c.get_entity("x")
    assert drv.calls == []


def test_get_entity_missing_returns_none():
    c, _ = _client(lambda t, p: [])
    assert c.get_entity("entities_v3/does_not_exist") is None


def test_get_entity_returns_arango_shape():
    e = _entity()
    e["note"] = None
    props = m.entity_to_node(e)
    props["degree"] = 4
    c, drv = _client(lambda t, p: [{"props": props}])
    got = c.get_entity(e["_id"])
    expected = {"id": e["_id"], **{k: v for k, v in e.items() if not k.startswith("_")}}
    assert got == expected
    assert drv.calls[0]["params"] == {"id": e["_id"]}


def test_get_entity_ignores_collection_prefix_like_arango():
    # Arango: collection(entities).get(id.split("/", 1)[1]) -- the prefix is never checked.
    c, drv = _client(lambda t, p: [])
    c.get_entity("entities_v2/x")
    assert drv.calls[0]["params"] == {"id": "entities_v3/x"}


def test_get_entity_key_with_slash_follows_python_arango_id_rules():
    c, drv = _client(lambda t, p: [])
    c.get_entity("zzz/entities_v3/k")  # python-arango treats "entities_v3/k" as an _id
    assert drv.calls[0]["params"] == {"id": "entities_v3/k"}
    with pytest.raises(ArangoError, match="get_entity failed: bad collection name"):
        c.get_entity("entities_v3/other/k")


# --- count_edges -----------------------------------------------------------------


def test_count_edges_unfiltered():
    c, drv = _client(lambda t, p: [{"c": 5}])
    assert c.count_edges("entities_v3/a") == 5
    p = drv.calls[0]["params"]
    assert p == {
        "start": "entities_v3/a",
        "preds": None,
        "loop_weight": nkc.SELF_LOOP_DEGREE_WEIGHT,
    }


@pytest.mark.parametrize("preds", [None, []])
def test_count_edges_empty_filter_is_unfiltered_like_arango(preds):
    c, drv = _client(lambda t, p: [{"c": 1}])
    c.count_edges("entities_v3/a", preds)
    assert drv.calls[0]["params"]["preds"] is None


def test_count_edges_uppercases_predicates():
    c, drv = _client(lambda t, p: [{"c": 2}])
    assert c.count_edges("entities_v3/a", ["uses_table", "Requires_Plugin"]) == 2
    assert drv.calls[0]["params"]["preds"] == ["USES_TABLE", "REQUIRES_PLUGIN"]
    assert "toUpper(r.predicate) IN $preds" in nkc.COUNT_EDGES_QUERY


def test_count_edges_unknown_vertex_is_zero():
    c, _ = _client(lambda t, p: [])
    assert c.count_edges("entities_v3/does_not_exist") == 0


# --- schema / probes ---------------------------------------------------------------


def _schema_responder(labels, rel_types, counts, calls=None):
    """Fake catalog + count store. ``counts`` maps (kind, name) -> count."""

    def responder(text, params):
        if calls is not None:
            calls.append(text)
        if text == nkc.SCHEMA_LABELS_QUERY:
            return [{"label": x} for x in labels]
        if text == nkc.SCHEMA_REL_TYPES_QUERY:
            return [{"t": x} for x in rel_types]
        if text.startswith("CALL () { MATCH "):
            row = {}
            for m_ in re.finditer(
                r"CALL \(\) \{ MATCH (\(n:|\(\)-\[r:)`([^`]+)`\]?(?:->\(\))?\)? RETURN "
                r"count\([nr]\) AS (c\d+) \}",
                text,
            ):
                kind = "label" if m_.group(1) == "(n:" else "type"
                row[m_.group(3)] = counts.get((kind, m_.group(2)), 0)
            assert text.endswith("RETURN " + ", ".join(row)), text
            return [row]
        if text == nkc.SCHEMA_TYPES_QUERY:
            return [{"t": "ScanType"}]
        if text == nkc.SCHEMA_PREDICATES_QUERY:
            return [{"p": "SCAN_PRED"}]
        raise AssertionError(text)

    return responder


def test_schema_sorted_distinct_types_and_predicates():
    counts = {
        ("label", "Table"): 5,
        ("label", "Module"): 2,
        ("type", "USES_TABLE"): 7,
        ("type", "PART_OF"): 1,
    }
    c, _ = _client(
        _schema_responder(["Table", "Entity", "Module"], ["USES_TABLE", "PART_OF"], counts)
    )
    assert c.schema() == {
        "entity_types": ["Module", "Table"],
        "predicates": ["PART_OF", "USES_TABLE"],
    }


def test_schema_reads_catalog_and_count_store_never_scans():
    calls: list[str] = []
    counts = {("label", "Table"): 5, ("type", "USES_TABLE"): 7}
    c, _ = _client(_schema_responder(["Table"], ["USES_TABLE"], counts, calls))
    c.schema()
    joined = "\n".join(calls)
    for scan in ("DISTINCT", "e.type", "r.predicate", "MATCH (e:Entity)"):
        assert scan not in joined
    # Exactly the count-store-backed shapes: one label / one type, a bare count with
    # no grouping key (a `RETURN 'X' AS name, count(n)` branch plans as a label scan),
    # no WHERE, no properties.
    assert calls[2] == (
        "CALL () { MATCH (n:`Table`) RETURN count(n) AS c0 } "
        "CALL () { MATCH ()-[r:`USES_TABLE`]->() RETURN count(r) AS c1 } RETURN c0, c1"
    )
    assert "WHERE" not in joined
    assert len(calls) == 3  # labels, relationship types, one count-store query


def test_schema_drops_zero_count_catalog_leftovers():
    # A wipe + reload leaves labels/types in the catalog with no nodes/rels behind them.
    counts = {
        ("label", "Table"): 5,
        ("label", "Gone"): 0,
        ("type", "USES_TABLE"): 7,
        ("type", "WAS_DELETED"): 0,
    }
    c, _ = _client(_schema_responder(["Table", "Gone"], ["USES_TABLE", "WAS_DELETED"], counts))
    assert c.schema() == {"entity_types": ["Table"], "predicates": ["USES_TABLE"]}


def test_schema_excludes_reserved_labels():
    calls: list[str] = []
    labels = ["Entity", "Chunk", "CollectionMeta", "Product"]
    counts = {("label", x): 9 for x in labels}
    c, _ = _client(_schema_responder(labels, [], counts, calls))
    assert c.schema() == {"entity_types": ["Product"], "predicates": []}
    assert not any("`Entity`" in q or "`Chunk`" in q or "`CollectionMeta`" in q for q in calls)


def test_schema_empty_catalog_runs_no_count_query():
    calls: list[str] = []
    c, _ = _client(_schema_responder(["Entity"], [], {}, calls))
    assert c.schema() == {"entity_types": [], "predicates": []}
    assert calls == [nkc.SCHEMA_LABELS_QUERY, nkc.SCHEMA_REL_TYPES_QUERY]


@pytest.mark.parametrize("bad", ["lower", "Has Space", "Tick`) DETACH DELETE n//"])
def test_schema_unsafe_catalog_name_falls_back_to_scan(bad):
    # A name the loader could never have written is never spliced into Cypher.
    calls: list[str] = []
    c, _ = _client(_schema_responder(["Table", bad], ["USES_TABLE"], {}, calls))
    assert c.schema() == {"entity_types": ["ScanType"], "predicates": ["SCAN_PRED"]}
    assert not any(bad in q for q in calls)


def test_probe_read_runs_a_limit_one_read():
    c, drv = _client(lambda t, p: [{"ok": 1}])
    assert c.probe_read() is None
    assert "LIMIT 1" in drv.calls[0]["query"]


def test_can_read_collection_true_when_present():
    c, drv = _client(lambda t, p: [{"present": True}])
    assert c.can_read_collection("entities_v3") is True
    assert drv.calls[0]["params"] == {"prefix": "entities_v3/"}


def test_can_read_collection_false_when_absent_or_failing():
    from neo4j.exceptions import AuthError

    c, _ = _client(lambda t, p: [{"present": False}])
    assert c.can_read_collection("entities_v2") is False
    c, _ = _client(raises=AuthError("no"))
    assert c.can_read_collection("entities_v3") is False


def test_close_closes_driver():
    c, drv = _client()
    c.close()
    assert drv.closed


# --- loader indexes the client depends on ------------------------------------------


def test_loader_builds_the_indexes_find_entities_requires():
    from tests.neo4j_eval import load_neo4j

    (ft,) = [s for s in load_neo4j.INDEX_STATEMENTS if nkc.NAME_FULLTEXT_INDEX in s]
    assert "e.name_text_en" in ft and "`fulltext.analyzer`: 'whitespace'" in ft
    assert any("TEXT INDEX" in s and "e.name_norm" in s for s in load_neo4j.INDEX_STATEMENTS)


# --- server factory wiring -----------------------------------------------------------


def test_get_arango_returns_neo4j_client_when_store_neo4j(monkeypatch):
    import server

    monkeypatch.setattr(config, "STORE", "neo4j")
    monkeypatch.setattr(config, "NEO4J_URI", "bolt://localhost:19414")
    monkeypatch.setattr(config, "NEO4J_USER", "neo4j")
    monkeypatch.setattr(config, "NEO4J_PASSWORD", "pw")
    monkeypatch.setattr(config, "NEO4J_DATABASE", "neo4j")
    monkeypatch.setattr(server, "_arango", None)
    client = server._get_arango()
    assert isinstance(client, Neo4jKGClient)
    assert client.uri == "bolt://localhost:19414"
    assert server._get_arango() is client


def test_get_arango_returns_arango_client_by_default(monkeypatch):
    import server

    monkeypatch.setattr(config, "STORE", "arango_qdrant")
    monkeypatch.setattr(server, "_arango", None)
    assert isinstance(server._get_arango(), ArangoKGClient)


# --- integration (live phase) ----------------------------------------------------------

ARANGO_URL = "http://localhost:19412"
NEO4J_URI = "bolt://localhost:19414"
DATASET = os.environ.get("NEO4J_EVAL_DATASET", "P")
SCRATCH = SCRATCH_ROOT
N_SAMPLE = 200
N_NAMES = 50
PRED_FILTER = ["USES_TABLE", "REQUIRES_PLUGIN"]

# Every way find_entities may legitimately differ between the stores. Each class
# is detected precisely by `_assert_find_parity`; nothing else may differ.
KNOWN_FIND_DIFFS = {
    "cap_boundary_bm25": (
        "When Arango's candidate pool exceeds FIND_CANDIDATE_CAP, the survivors of the "
        "lowest match_rank that reaches the cap are chosen by ArangoSearch BM25 over the "
        "norm_en+text_en terms. Lucene's BM25 (different analyzers per field, lossy norms) "
        "cannot reproduce that score, so rows of that boundary rank may differ in identity "
        "and degree. Ranks above the boundary survive whole in both stores and must match."
    ),
    "tie_truncation_at_limit": (
        "Rows sharing (match_rank, degree) have no specified order in Arango's SORT; when "
        "LIMIT cuts through such a tie group, which members are returned is arbitrary in "
        "either store. Only the cut group may differ in membership, never in size or key."
    ),
}


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _staged_database(manifest: Path, dataset: str) -> str:
    """Arango database of a staged dataset, or skip when the dataset is not staged.

    An up-but-unloaded stack must skip, not fail; a staged dataset whose stores
    disagree still fails in the parity tests themselves.

    Args:
        manifest: ``SCRATCH/<dataset>/manifest.json`` written by the stage step.
        dataset: Dataset name (for the skip message).

    Returns:
        The manifest's ``arango_database``.
    """
    if not manifest.exists():
        pytest.skip(f"dataset {dataset} not staged ({manifest} missing)")
    db = json.loads(manifest.read_text()).get("arango_database")
    if not db:
        pytest.skip(f"dataset {dataset} not staged (manifest has no arango_database)")
    return db


def _require_loaded(neo: Neo4jKGClient, dataset: str) -> None:
    """Skip when Neo4j holds no :Entity node (dataset not loaded yet)."""
    if not neo._run(nkc.PROBE_QUERY, {}, "probe_read"):
        pytest.skip(f"dataset {dataset} not staged (Neo4j holds no :Entity node)")


@pytest.fixture
def stores(monkeypatch):
    """(arango, neo4j) KG clients on the test stack, or skip."""
    from tests.neo4j_eval.safety import assert_test_endpoint

    for url in (ARANGO_URL, NEO4J_URI):
        assert_test_endpoint(url)
    for port in (19412, 19414):
        if not _port_open(port):
            pytest.skip(f"test stack not reachable (port {port})")
    try:
        from tests.neo4j_eval.stage_data import load_test_env

        env = load_test_env()
        arango_pw, neo_pw = env["ARANGO_ROOT_PASSWORD"], env["NEO4J_PASSWORD"]
    except (OSError, KeyError) as exc:
        pytest.skip(f"no test credentials: {type(exc).__name__}")
    db = _staged_database(SCRATCH / DATASET / "manifest.json", DATASET)
    monkeypatch.setattr(config, "KG_SCHEMA", "v3")
    arango = ArangoKGClient(ARANGO_URL, db, "root", arango_pw, timeout=120.0)
    neo = Neo4jKGClient(NEO4J_URI, "neo4j", neo_pw, "neo4j", 120.0)
    try:
        _require_loaded(neo, DATASET)
        yield arango, neo
    finally:
        neo.close()


# --- dangling source edges -------------------------------------------------------------
#
# A source edge whose endpoint entity does not exist is stored by Arango (it keeps the
# edge; a traversal over it yields v == null) but cannot exist in Neo4j, so the loader
# skips it and lists it in SCRATCH/<dataset>/dangling_edges.json. Every comparator that
# reads a count, degree, fetched, edge set or path through such an edge adjusts Arango's
# side by EXACTLY the dangling edges involved and records the adjustment; nothing else
# is relaxed and no tolerance exists.


@dataclass
class Dangling:
    """The loader's skipped dangling edges plus the adjustments they explained.

    Attributes:
        edges: ``[{id, from, to, predicate, missing_endpoint}]``.
        explained: One dict per adjustment made (printed by the ``dangling`` fixture).
    """

    edges: list
    explained: list = field(default_factory=list)

    @property
    def ids(self) -> list:
        return [d["id"] for d in self.edges]

    def incident(self, eid: str, predicates=None) -> list:
        """Dangling edges incident to ``eid`` (optionally predicate-filtered, any case)."""
        preds = {p.upper() for p in predicates} if predicates else None
        return [
            d
            for d in self.edges
            if eid in (d["from"], d["to"])
            and (preds is None or (d.get("predicate") or "").upper() in preds)
        ]

    def expected_count(self, eid: str, arango_value: int, what: str, predicates=None) -> int:
        """Arango's count/degree minus exactly the incident dangling edges (recorded)."""
        inc = self.incident(eid, predicates)
        if inc:
            self.explained.append(
                {
                    "entity": eid,
                    "what": what,
                    "arango": arango_value,
                    "expected_neo4j": arango_value - len(inc),
                    "dangling": [d["id"] for d in inc],
                }
            )
        return arango_value - len(inc)

    def adjust_degrees(self, degrees: dict, what: str) -> dict:
        """``{id: degree}`` with every degree adjusted by :meth:`expected_count`."""
        return {i: self.expected_count(i, d, what) for i, d in degrees.items()}

    def touches(self, path: dict) -> bool:
        """Whether an Arango path doc uses a dangling edge or a missing (null) vertex."""
        ids = set(self.ids)
        return any(v is None for v in path["vertices"]) or any(
            e is not None and e.get("_id") in ids for e in path["edges"]
        )


def _load_dangling(path: Path) -> Dangling:
    """The loader's dangling list for a dataset; empty when the file is absent."""
    return Dangling(json.loads(path.read_text()) if path.exists() else [])


@pytest.fixture
def dangling():
    """Dataset-aware dangling list; prints ``explained_dangling`` after the test."""
    d = _load_dangling(SCRATCH / DATASET / "dangling_edges.json")
    yield d
    print(f"explained_dangling ({len(d.edges)} dangling edges in {DATASET}): ")
    print(json.dumps(d.explained, indent=1, sort_keys=True))


def _assert_count(neo_value: int, arango_value: int, eid: str, d: Dangling, what: str, preds=None):
    """Neo4j's count/degree equals Arango's minus exactly the incident dangling edges."""
    expected = d.expected_count(eid, arango_value, what, preds)
    assert neo_value == expected, (what, eid, neo_value, arango_value, expected)


@contextmanager
def _arango_without(d: Dangling):
    """ArangoKGClient.neighbors/neighbors_stratified with the dangling edges filtered out.

    Both AQL templates interpolate ``arango_client.COVERAGE_ONLY_EDGE_FILTER`` at call
    time; appending ``FILTER e._id NOT IN [...]`` removes every emitted row whose edge is
    dangling. Every row that involves a dangling edge or a missing vertex emits one
    (the only edges of a missing vertex are dangling), so the result is Arango's own
    engine on the graph Neo4j holds -- ranks and caps included, not an edit after the fact.
    """
    orig = ac.COVERAGE_ONLY_EDGE_FILTER
    ac.COVERAGE_ONLY_EDGE_FILTER = orig + f"\nFILTER e._id NOT IN {json.dumps(d.ids)}"
    try:
        yield
    finally:
        ac.COVERAGE_ONLY_EDGE_FILTER = orig


def _explained_result(raw: dict, excl: Callable[[], dict], dangling_rows: int, d, label) -> dict:
    """Arango's result for the graph without dangling edges, adjustment recorded.

    Args:
        raw: Arango's actual result.
        excl: () -> Arango's result with the dangling edges filtered out.
        dangling_rows: Rows of Arango's (filtered) traversal whose edge is dangling.
        d: The Dangling record.
        label: Call description for the record.

    Returns:
        ``raw`` when no dangling row is involved, else the filtered result.
    """
    if dangling_rows == 0:
        return raw
    out = excl()
    if out != raw:
        ids = set(d.ids)
        d.explained.append(
            {
                "call": repr(label),
                "dangling_rows": dangling_rows,
                "fetched": [raw["fetched"], out["fetched"]],
                "dangling_edges_in_arango_result": sorted(
                    e["id"] for e in raw["edges"] if f"{_rels()}/{e['id']}" in ids
                ),
                "null_vertex_in_arango_result": any(v["id"] is None for v in raw["nodes"]),
                "edges_only_without_dangling": sorted(
                    {e["id"] for e in out["edges"]} - {e["id"] for e in raw["edges"]}
                ),
            }
        )
    return out


def _rels() -> str:
    return config.kg_collections()["relationships"]


def test_stores_skip_when_dataset_not_staged(tmp_path):
    with pytest.raises(pytest.skip.Exception, match="dataset P not staged"):
        _staged_database(tmp_path / "P" / "manifest.json", "P")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"arango_database": "knowledge_graph"}))
    assert _staged_database(manifest, "P") == "knowledge_graph"


def test_stores_fixture_wires_both_skip_checks():
    import inspect

    src = inspect.getsource(stores.__wrapped__ if hasattr(stores, "__wrapped__") else stores)
    assert '_staged_database(SCRATCH / DATASET / "manifest.json", DATASET)' in src
    assert "_require_loaded(neo, DATASET)" in src
    assert "DATASETS[" not in src  # no silent fallback to defaults


def test_stores_skip_when_neo4j_has_no_entities():
    empty, _ = _client(lambda t, p: [])
    with pytest.raises(pytest.skip.Exception, match="no :Entity node"):
        _require_loaded(empty, "P")
    loaded, drv = _client(lambda t, p: [{"ok": 1}])
    _require_loaded(loaded, "P")
    assert drv.calls[0]["query"] == nkc.PROBE_QUERY


def _aql(arango: ArangoKGClient, query: str, **bind) -> list:
    return list(arango._db.aql.execute(query, bind_vars=bind))


def _sample_ids(arango: ArangoKGClient, n: int = N_SAMPLE) -> list[str]:
    """``n`` deterministic ids: a seeded random sample plus the 20 highest-degree hubs."""
    names = config.kg_collections()
    ids = sorted(_aql(arango, f"FOR e IN {names['entities']} RETURN e._id"))
    hubs = _aql(
        arango,
        f"FOR r IN {names['relationships']} COLLECT v = r._from WITH COUNT INTO n "
        "SORT n DESC LIMIT 20 RETURN v",
    )
    rest = random.Random(149).sample(ids, min(len(ids), n - len(hubs)))
    return list(dict.fromkeys([*hubs, *rest]))[:n]


def _outcome(fn):
    try:
        return ("ok", fn())
    except ArangoError:
        return ("raise", "ArangoError")


def _rank(name, needle_lc: str) -> int:
    """Arango's match_rank, recomputed from a returned row."""
    nm = (name or "").lower()
    if nm == needle_lc:
        return 3
    if nm.startswith(needle_lc):
        return 2
    return 1 if needle_lc in nm else 0


def _arango_search_aql(arango: ArangoKGClient, tail: str) -> str:
    """The view query's SEARCH + match_rank (as ``r``), uncapped, followed by ``tail``."""
    names = config.kg_collections()
    return f"""
        FOR c IN {names["search_view"]}
            SEARCH ANALYZER(
                    c.name == @needle_lc
                    OR STARTS_WITH(c.name, @needle_lc)
                    OR LIKE(c.name, @needle_like),
                "{arango._database}::norm_en")
                OR ANALYZER(TOKENS(@needle, "text_en") ALL == c.name, "text_en")
            LET nm = LOWER(c.name)
            LET r = nm == @needle_lc ? 3
                : (STARTS_WITH(nm, @needle_lc) ? 2 : (CONTAINS(nm, @needle_lc) ? 1 : 0))
            {tail}
        """


def _arango_search_bind(arango: ArangoKGClient, text: str) -> dict:
    bind = arango._find_entities_bind_vars(text, 1, True)
    return {k: bind[k] for k in ("needle", "needle_lc", "needle_like")}


def _arango_rank_histogram(arango: ArangoKGClient, text: str) -> dict[int, int]:
    """Candidate counts per match_rank for the view query, uncapped."""
    rows = _aql(
        arango,
        _arango_search_aql(arango, "COLLECT rank = r WITH COUNT INTO n RETURN [rank, n]"),
        **_arango_search_bind(arango, text),
    )
    return {int(r): int(n) for r, n in rows}


def _boundary_rank(hist: dict[int, int]) -> int | None:
    """The match_rank whose candidates overflow FIND_CANDIDATE_CAP, or None."""
    total = 0
    for rank in sorted(hist, reverse=True):
        total += hist[rank]
        if total > FIND_CANDIDATE_CAP:
            return rank
    return None


WIDE_EXTRA = 50  # wide window = limit + 50 (<= FIND_CANDIDATE_CAP for limits 10 and 25)


@dataclass
class FindOracle:
    """Arango-side evidence the comparator needs beyond the two result lists.

    Attributes:
        a_wide: Arango find_entities at ``wide_limit``.
        n_wide: Neo4j find_entities at ``wide_limit``.
        wide_limit: The larger limit (> the compared limit).
        candidate_rank: id -> match_rank if the id is an uncapped Arango
            candidate for the needle, else None.
        expected_row: id -> the 7-key row Arango would return for that id
            (get_entity projected + Arango's degree), or None if absent.
    """

    a_wide: list
    n_wide: list
    wide_limit: int
    candidate_rank: Callable[[str], Optional[int]]
    expected_row: Callable[[str], Optional[dict]]


def _adjust_find(rows: list, text: str, d: Dangling) -> list:
    """Arango find rows with each degree minus exactly its incident dangling edges.

    Re-sorted (stably) by ``match_rank DESC, degree DESC`` -- the order Arango's SORT
    produces on the adjusted degrees; only rows of an entity with an incident dangling
    edge change.
    """
    lc = text.lower()
    out = [
        {**r, "degree": d.expected_count(r["id"], r["degree"], f"find_entities({text!r})")}
        for r in rows
    ]
    return sorted(out, key=lambda r: (_rank(r["name"], lc), r["degree"]), reverse=True)


def _live_oracle(
    arango: ArangoKGClient, neo: Neo4jKGClient, text: str, limit: int, d: Dangling
) -> FindOracle:
    """Build a FindOracle from the live stores (Arango degrees dangling-adjusted)."""
    wide = limit + WIDE_EXTRA
    bind = _arango_search_bind(arango, text)

    def candidate_rank(eid: str) -> Optional[int]:
        rows = _aql(
            arango, _arango_search_aql(arango, "FILTER c._id == @id RETURN r"), id=eid, **bind
        )
        return int(rows[0]) if rows else None

    def expected_row(eid: str) -> Optional[dict]:
        doc = arango.get_entity(eid)
        if doc is None:
            return None
        sd = doc.get("source_documents")
        return {
            "id": doc["id"],
            "name": doc.get("name"),
            "type": doc.get("type"),
            "source_documents": sd[:5] if isinstance(sd, list) else None,  # AQL SLICE
            "releases": doc.get("releases"),
            "updated_at": doc.get("updated_at"),
            "degree": d.expected_count(
                eid, arango._degrees([eid]).get(eid, 0), f"find_entities({text!r})"
            ),
        }

    return FindOracle(
        _adjust_find(arango.find_entities(text, wide), text, d),
        neo.find_entities(text, wide),
        wide,
        candidate_rank,
        expected_row,
    )


def _dump(row: dict) -> str:
    return json.dumps(row, sort_keys=True)


def _assert_find_parity(
    a: list[dict], n: list[dict], text: str, limit: int, boundary, oracle: FindOracle
) -> None:
    """Exact parity modulo the two KNOWN_FIND_DIFFS classes, each proven, nothing looser."""
    lc = text.lower()
    assert len(a) == len(n), (text, "row count")
    ranks_a = [_rank(r["name"], lc) for r in a]
    ranks_n = [_rank(r["name"], lc) for r in n]
    assert ranks_a == ranks_n, (text, "match_rank sequence")
    # Rows are sorted by rank desc, so the strict rows (above the boundary) are a prefix.
    n_strict = sum(1 for r in ranks_a if boundary is None or r > boundary)

    def key(row: dict) -> tuple:
        return (_rank(row["name"], lc), row["degree"])

    keys_a = [key(r) for r in a[:n_strict]]
    keys_n = [key(r) for r in n[:n_strict]]
    assert keys_a == keys_n, (text, "(match_rank, degree) sequence above the cap boundary")
    groups: dict[tuple, tuple[list, list]] = {}
    for ra, rn, k in zip(a[:n_strict], n[:n_strict], keys_a):
        groups.setdefault(k, ([], []))
        groups[k][0].append(_dump(ra))
        groups[k][1].append(_dump(rn))
    last_key = keys_a[-1] if keys_a else None
    may_cut = len(a) == limit and n_strict == len(a)  # LIMIT may cut the last strict group
    for k, (ga, gn) in groups.items():
        if sorted(ga) == sorted(gn):
            continue
        assert may_cut and k == last_key, (text, k, "rows of a tie group")
        _assert_tie_truncation(text, k, ga, gn, key, oracle)
    # Boundary rows: identity may differ (cap_boundary_bm25), content may not.
    for row, rank in zip(n[n_strict:], ranks_n[n_strict:]):
        assert oracle.candidate_rank(row["id"]) == rank, (text, row["id"], "not a candidate")
        assert row == oracle.expected_row(row["id"]), (text, row["id"], "boundary row content")


def _assert_tie_truncation(text, k, ga, gn, key, oracle: FindOracle) -> None:
    """Accept a differing last group only if it truly continues past ``limit`` in both."""
    full_a = [_dump(r) for r in oracle.a_wide if key(r) == k]
    full_n = [_dump(r) for r in oracle.n_wide if key(r) == k]
    for wide in (oracle.a_wide, oracle.n_wide):
        assert not (len(wide) == oracle.wide_limit and key(wide[-1]) == k), (
            text,
            k,
            "tie group may extend past the wide window; widen it",
        )
    assert len(full_a) > len(ga), (text, k, "tie group does not continue past limit")
    assert sorted(full_a) == sorted(full_n), (text, k, "full tie group differs")
    assert set(gn) <= set(full_a) and set(ga) <= set(full_n), (text, k, "cut members")
    # KNOWN_FIND_DIFFS["tie_truncation_at_limit"], proven.


def _find_texts(arango: ArangoKGClient) -> list[str]:
    from tests.battery_queries import IDENTIFIER_QUERIES, QUERIES

    texts: list[str] = []
    for q in [*QUERIES, *IDENTIFIER_QUERIES]:
        for t in q.get("entity_hints") or []:
            if t not in texts:
                texts.append(t)
    names = config.kg_collections()
    all_names = sorted(
        {
            n
            for n in _aql(arango, f"FOR e IN {names['entities']} RETURN e.name")
            if isinstance(n, str) and n
        }
    )
    texts += random.Random(149).sample(all_names, min(N_NAMES, len(all_names)))
    return texts


@pytest.mark.integration
def test_get_entity_parity(stores):
    arango, neo = stores
    for eid in _sample_ids(arango):
        assert neo.get_entity(eid) == arango.get_entity(eid), eid


@pytest.mark.integration
def test_count_edges_parity(stores, dangling):
    arango, neo = stores
    for eid in _sample_ids(arango):
        _assert_count(neo.count_edges(eid), arango.count_edges(eid), eid, dangling, "count_edges")
        _assert_count(
            neo.count_edges(eid, PRED_FILTER),
            arango.count_edges(eid, PRED_FILTER),
            eid,
            dangling,
            "count_edges[preds]",
            PRED_FILTER,
        )


@pytest.mark.integration
def test_self_loop_degree_parity(stores, dangling):
    """SELF_LOOP_DEGREE_WEIGHT must equal what Arango's `1..1 ANY` yields for a loop."""
    arango, neo = stores
    names = config.kg_collections()
    loops = _aql(
        arango,
        f"FOR r IN {names['relationships']} FILTER r._from == r._to LIMIT 25 RETURN r._from",
    )
    if not loops:
        pytest.skip("dataset has no self-loop edge")
    for eid in loops:
        _assert_count(neo.count_edges(eid), arango.count_edges(eid), eid, dangling, "count_edges")
        _assert_count(neo._degree(eid), arango._degrees([eid])[eid], eid, dangling, "degree")


@pytest.mark.integration
def test_schema_parity(stores):
    arango, neo = stores
    assert neo.schema() == arango.schema()


@pytest.mark.integration
def test_schema_catalog_equals_property_scan(stores):
    """Labels/types (catalog + count store) == distinct `type` / `predicate` values."""
    _, neo = stores
    types = sorted(r["t"] for r in neo._run(nkc.SCHEMA_TYPES_QUERY, {}, "schema"))
    preds = sorted(r["p"] for r in neo._run(nkc.SCHEMA_PREDICATES_QUERY, {}, "schema"))
    assert neo.schema() == {"entity_types": types, "predicates": preds}


@pytest.mark.integration
def test_find_entities_parity(stores, dangling):
    arango, neo = stores
    assert arango._view_available(), "battery Arango lacks the search view"
    for text in _find_texts(arango):
        for limit in (10, 25):
            boundary = _boundary_rank(_arango_rank_histogram(arango, text))
            _assert_find_parity(
                _adjust_find(arango.find_entities(text, limit), text, dangling),
                neo.find_entities(text, limit),
                text,
                limit,
                boundary,
                _live_oracle(arango, neo, text, limit, dangling),
            )


@pytest.mark.integration
def test_find_candidate_sets_parity(stores):
    """Uncapped candidate set (no BM25 involved) must be identical: the matching itself."""
    arango, neo = stores
    for text in _find_texts(arango):
        hist = _arango_rank_histogram(arango, text)
        assert neo._rank_histogram(text) == hist, text


@pytest.mark.integration
@pytest.mark.parametrize(
    "text",
    [
        "role:admin",
        "sys_user (admin)",
        'incident "rules"',
        "c++",
        "foo* bar~2",
        "AND OR NOT",
        "a\\b/c",
        'x" OR "1"="1',
        '+-&&||!(){}[]^"~*?:\\/',
    ],
)
def test_find_entities_escapes_lucene_syntax(stores, dangling, text):
    arango, neo = stores
    got = neo.find_entities(text, 10)  # must not raise a Lucene parse error
    boundary = _boundary_rank(_arango_rank_histogram(arango, text))
    _assert_find_parity(
        _adjust_find(arango.find_entities(text, 10), text, dangling),
        got,
        text,
        10,
        boundary,
        _live_oracle(arango, neo, text, 10, dangling),
    )


@pytest.mark.integration
@pytest.mark.parametrize("eid", ["entities_v3/does_not_exist", "entities_v2/x", "no_slash"])
def test_unknown_ids_match_arango(stores, eid):
    arango, neo = stores
    assert _outcome(lambda: neo.get_entity(eid)) == _outcome(lambda: arango.get_entity(eid))
    assert _outcome(lambda: neo.count_edges(eid)) == _outcome(lambda: arango.count_edges(eid))


# --- the parity comparator itself (proves the live check is not vacuous) ---------------


def _r(eid, name, degree):
    return _find_row(id=eid, name=name, degree=degree)


def _oracle(a_wide=(), n_wide=(), wide_limit=60, truth=(), needle="incident") -> FindOracle:
    """Fake Arango evidence: ``truth`` is Arango's full candidate pool as rows."""
    by_id = {r["id"]: r for r in truth}
    return FindOracle(
        list(a_wide),
        list(n_wide),
        wide_limit,
        lambda eid: _rank(by_id[eid]["name"], needle) if eid in by_id else None,
        lambda eid: by_id.get(eid),
    )


def test_parity_comparator_accepts_tie_permutation_and_rejects_real_diffs():
    a = [_r("e/1", "incident", 9), _r("e/2", "incident x", 5), _r("e/3", "incident y", 5)]
    perm = [a[0], a[2], a[1]]
    _assert_find_parity(a, perm, "incident", 10, None, _oracle())  # tie order unspecified
    swapped_degree = [a[0], _r("e/2", "incident x", 4), a[2]]
    with pytest.raises(AssertionError):
        _assert_find_parity(a, swapped_degree, "incident", 10, None, _oracle())
    other_member = [a[0], a[1], _r("e/9", "incident z", 5)]
    with pytest.raises(AssertionError):  # not cut by LIMIT: membership must match
        _assert_find_parity(a, other_member, "incident", 10, None, _oracle())
    with pytest.raises(AssertionError):
        _assert_find_parity(a, a[:2], "incident", 10, None, _oracle())


def test_tie_truncation_accepted_only_when_group_continues_past_limit():
    a = [_r("e/1", "incident", 9), _r("e/2", "incident x", 5), _r("e/3", "incident y", 5)]
    e9 = _r("e/9", "incident z", 5)
    n = [a[0], a[1], e9]
    full = [*a, e9, _r("e/4", "incident w", 2)]  # the (1, 5) group really has 3 members
    _assert_find_parity(a, n, "incident", 3, None, _oracle(full, [a[0], e9, a[2], a[1], full[4]]))


def test_tie_truncation_rejects_wrong_id_in_non_continuing_last_group():
    a = [_r("e/1", "incident", 9), _r("e/2", "incident x", 5), _r("e/3", "incident y", 5)]
    wrong = _r("e/9", "incident z", 5)  # Neo4j invents a same-rank, same-degree member
    n = [a[0], a[1], wrong]
    # Arango's group ends at the limit: nothing tied lies beyond it.
    tail = _r("e/4", "incident w", 2)
    with pytest.raises(AssertionError, match="does not continue past limit"):
        _assert_find_parity(a, n, "incident", 3, None, _oracle([*a, tail], [*n, tail]))


def test_tie_truncation_rejects_cut_member_outside_arangos_group():
    a = [_r("e/1", "incident", 9), _r("e/2", "incident x", 5), _r("e/3", "incident y", 5)]
    e8, e9 = _r("e/8", "incident q", 5), _r("e/9", "incident z", 5)
    n = [a[0], a[1], e9]
    a_wide = [*a, e8]  # Arango's group continues, but with e/8, not e/9
    with pytest.raises(AssertionError):
        _assert_find_parity(a, n, "incident", 3, None, _oracle(a_wide, [*n, e8]))


def test_tie_truncation_rejects_group_overflowing_the_wide_window():
    a = [_r("e/1", "incident", 9), _r("e/2", "incident x", 5)]
    n = [a[0], _r("e/9", "incident z", 5)]
    wide = [*a, _r("e/3", "incident y", 5)]
    with pytest.raises(AssertionError, match="wide window"):
        _assert_find_parity(a, n, "incident", 2, None, _oracle(wide, wide, wide_limit=3))


def test_parity_comparator_relaxes_only_the_identity_of_cap_boundary_rows():
    a = [_r("e/1", "incident", 9), _r("e/2", "incident x", 5), _r("e/3", "my incident", 3)]
    e7 = _r("e/7", "old incident", 8)
    truth = [*a, e7]
    n = [a[0], a[1], e7]  # rank-1 rows differ (boundary = 1)
    _assert_find_parity(a, n, "incident", 10, 1, _oracle(truth=truth))
    with pytest.raises(AssertionError):  # ...but not when there is no boundary
        _assert_find_parity(a, n, "incident", 10, None, _oracle(truth=truth))
    n2 = [a[0], _r("e/8", "incident q", 5), a[2]]  # rank-2 row differs: above boundary
    with pytest.raises(AssertionError):
        _assert_find_parity(a, n2, "incident", 10, 1, _oracle(truth=[*truth, n2[1]]))


def test_boundary_row_with_wrong_degree_fails():
    a = [_r("e/1", "incident", 9), _r("e/3", "my incident", 3)]
    e7 = _r("e/7", "old incident", 8)
    n = [a[0], _r("e/7", "old incident", 7)]  # Arango says degree 8
    with pytest.raises(AssertionError, match="boundary row content"):
        _assert_find_parity(a, n, "incident", 10, 1, _oracle(truth=[*a, e7]))


def test_boundary_row_with_wrong_content_or_non_candidate_fails():
    a = [_r("e/1", "incident", 9), _r("e/3", "my incident", 3)]
    e7 = _r("e/7", "old incident", 8)
    stale = [a[0], {**e7, "releases": ["yokohama"]}]
    with pytest.raises(AssertionError, match="boundary row content"):
        _assert_find_parity(a, stale, "incident", 10, 1, _oracle(truth=[*a, e7]))
    ghost = [a[0], _r("e/404", "lost incident", 1)]  # not in Arango's candidate pool
    with pytest.raises(AssertionError, match="not a candidate"):
        _assert_find_parity(a, ghost, "incident", 10, 1, _oracle(truth=[*a, e7]))


def test_boundary_rank():
    assert _boundary_rank({3: 1, 2: 50, 1: 100}) is None
    assert _boundary_rank({3: 1, 2: 50, 1: 300, 0: 9}) == 1
    assert _boundary_rank({0: 359_000}) == 0


# =====================================================================================
# neighbors / neighbors_stratified (task 7)
# =====================================================================================
#
# Offline strategy. ``_aql_neighbors``/``_aql_stratified`` below are brute-force
# re-implementations of ArangoKGClient's AQL on an in-memory graph: real path
# enumeration (``1..depth ANY``, uniqueEdges "path", uniqueVertices "none", a
# self-loop found once per edge index), the edge filters on the emitted edge only,
# the pool SORT/LIMIT, COLLECT-INTO per-predicate rank, final SORT/LIMIT and the
# Python dedup. ``_CypherEmulator`` answers the client's Cypher the way the Cypher
# is written (occurrence lists, per-neighbor multiplicities instead of paths, top-K
# before aggregation). Comparing the two over random graphs with loops, parallel
# edges, nulls and ties proves the multiplicity algebra and the Python ranking
# against the AQL semantics; the live tests prove the Cypher text itself.
#
# Ties: AQL leaves rows equal on every sort key in unspecified order. The reference
# simulators break such ties with the same deterministic order the client uses
# (edge key, vertex id, then pool position), so offline results must match exactly.

ENT = "entities_v3"


@dataclass
class _Graph:
    """In-memory v3 KG: entity docs by ``_id`` and edge docs in Arango shape."""

    entities: dict
    edges: list


def _ent_doc(key: str, **over) -> dict:
    doc = {
        "_key": key,
        "_id": f"{ENT}/{key}",
        "name": key,
        "type": "Table",
        "releases": ["zurich"],
        "updated_at": "2026-09-09T00:00:00+00:00",
        "name_variants": [key],
    }
    doc.update(over)
    return doc


def _prov(n: int, origin: str = "markdown") -> list:
    return [
        {
            "origin": origin,
            "source_document": f"doc{i}.md",
            "confidence": 0.9,
            "extraction_type": "explicit",
            "source_quote": "q" * 300,
            "chunk_ids": [f"c{j}" for j in range(7)],
            "extracted_at": f"2026-09-0{i + 1}T00:00:00+00:00",
        }
        for i in range(n)
    ]


def _edge_doc(key: str, frm: str, to: str, **over) -> dict:
    doc = {
        "_key": key,
        "_id": f"relationships_v3/{key}",
        "_from": f"{ENT}/{frm}",
        "_to": f"{ENT}/{to}",
        "predicate": "USES_TABLE",
        "confidence": 0.9,
        "extraction_type": "explicit",
        "source_document": "a.md",
        "source_quote": "x" * 300,
        "updated_at": "2026-09-09T00:00:00+00:00",
        "origins": ["markdown"],
        "provenance": _prov(1),
    }
    doc.update(over)
    return doc


def _ck(c) -> tuple:
    """AQL order of a confidence value: null sorts below every number."""
    return (0, 0) if c is None else (1, c)


def _tb(s: str) -> bytes:
    """The deterministic tiebreak order (Java/Neo4j string order = UTF-16 units)."""
    return s.encode("utf-16-be")


def _occ(g: _Graph, x: str, loop_weight: int) -> list:
    """(edge, other end) for every way an ANY expansion of ``x`` finds an edge."""
    out = []
    for e in g.edges:
        if e["_from"] == x and e["_to"] == x:
            out += [(e, x)] * loop_weight
        elif e["_from"] == x:
            out.append((e, e["_to"]))
        elif e["_to"] == x:
            out.append((e, e["_from"]))
    return out


def _passes(e: dict, types, coverage_only: bool) -> bool:
    """``FILTER e.predicate IN @types`` + COVERAGE_ONLY_EDGE_FILTER on one edge."""
    if types and e.get("predicate") not in types:
        return False
    if coverage_only:
        origins = e.get("origins") or []
        if origins and not any(o != "pdf-legacy" for o in origins):
            return False
    return True


_NULL_VERTEX = {"id": None, "name": None, "type": None, "releases": None, "updated_at": None}


def _vview(doc: dict) -> dict:
    return {
        "id": doc["_id"],
        "name": doc.get("name"),
        "type": doc.get("type"),
        "releases": doc.get("releases"),
        "updated_at": doc.get("updated_at"),
    }


def _eview(e: dict) -> dict:
    """The AQL edge projection followed by ``_apply_edge_view``."""
    sq = e.get("source_quote")
    out = {
        "id": e["_key"],
        "source": e["_from"],
        "target": e["_to"],
        "predicate": e.get("predicate"),
        "confidence": e.get("confidence"),
        "extraction_type": e.get("extraction_type"),
        "releases": e.get("releases"),
        "source_document": e.get("source_document"),
        "source_quote": "" if sq is None else sq[:240],  # SUBSTRING(null, ...) == ""
        "updated_at": e.get("updated_at"),
        "origins": e.get("origins"),
        "provenance": e.get("provenance"),
    }
    _apply_edge_view(out)
    return out


def _pc(e: dict) -> int:
    return len(e.get("provenance") or [])


def _aql_neighbors(g, start, depth=1, types=None, limit=100, coverage_only=False, pool_cap=None):
    """Brute-force ArangoKGClient.neighbors (v3) on ``g``."""
    pool_cap = NEIGHBORS_POOL_CAP if pool_cap is None else pool_cap
    depth = max(1, min(depth, 3))
    limit = max(1, min(limit, 500))
    w = nkc.SELF_LOOP_DEGREE_WEIGHT
    rows: list = []

    def walk(x, used, d):
        for e, y in _occ(g, x, w):
            if e["_key"] in used:  # uniqueEdges: "path"
                continue
            if _passes(e, types, coverage_only):  # filters the emitted row only
                rows.append((y, e))
            if d + 1 < depth:
                walk(y, used | {e["_key"]}, d + 1)

    if start in g.entities:
        walk(start, frozenset(), 0)
    rows.sort(key=lambda r: (_tb(r[1]["_key"]), _tb(r[0])))
    rows.sort(key=lambda r: (_ck(r[1].get("confidence")), _pc(r[1])), reverse=True)
    pool = rows[:pool_cap]
    seen: dict = {}
    ranked = []
    for v, e in pool:  # COLLECT p = predicate INTO grp keeps pool order: grp[i] -> rank i
        rank = seen.get(e.get("predicate"), 0)
        seen[e.get("predicate")] = rank + 1
        ranked.append((rank, v, e))
    ranked.sort(key=lambda t: t[0])
    ranked.sort(key=lambda t: (_ck(t[2].get("confidence")), _pc(t[2])), reverse=True)
    final = ranked[:limit]
    nodes: dict = {}
    edges: dict = {}
    for _, v, e in final:
        vv = _vview(g.entities[v]) if v in g.entities else _NULL_VERTEX  # AQL: v == null
        nodes.setdefault(vv["id"], dict(vv))
        if e["_key"] not in edges:
            edges[e["_key"]] = _eview(e)
    return {"nodes": list(nodes.values()), "edges": list(edges.values()), "fetched": len(final)}


def _aql_stratified(
    g, start, per_predicate=2, overall=50, predicates=None, coverage_only=False, pool_cap=5000
):
    """Brute-force ArangoKGClient.neighbors_stratified (v3) on ``g``."""
    pp = max(1, min(per_predicate, 10))
    overall = max(1, min(overall, 500))
    preds = [p.upper() for p in predicates] if predicates else None
    rows = []
    if start in g.entities:
        for e, y in _occ(g, start, nkc.SELF_LOOP_DEGREE_WEIGHT):
            if preds is not None and (e.get("predicate") or "").upper() not in preds:
                continue
            if _passes(e, None, coverage_only):
                rows.append((y, e))

    def cc(e):
        return 0.5 if e.get("confidence") is None else e["confidence"]

    rows.sort(key=lambda r: (_tb(r[1]["_key"]), _tb(r[0])))
    rows.sort(key=lambda r: cc(r[1]), reverse=True)
    pool = rows[:pool_cap]
    groups: dict = {}
    for r in pool:
        groups.setdefault(r[1].get("predicate"), []).append(r)
    picked = [r for grp in groups.values() for r in grp[:pp]] + pool[:overall]
    first: dict = {}
    for v, e in picked:
        first.setdefault(e["_key"], (v, e))
    nodes: dict = {}
    edges = []
    for k in sorted(first):  # COLLECT eid = ... emits groups sorted by eid
        v, e = first[k]
        vv = _vview(g.entities[v]) if v in g.entities else _NULL_VERTEX
        nodes.setdefault(vv["id"], dict(vv))
        edges.append(_eview(e))
    return {"nodes": list(nodes.values()), "edges": edges, "fetched": len(pool) if edges else 0}


class _CypherEmulator:
    """Answers the client's Cypher on an in-memory graph, as the Cypher is written."""

    def __init__(self, g: _Graph):
        self.g = g
        self.by_key = {e["_key"]: e for e in g.edges}

    def __call__(self, text, params):
        for d, q in nkc.NEIGHBORS_QUERIES.items():
            if text == q:
                return self.neighbors(params, d)
        if text == nkc.STRATIFIED_QUERY:
            return self.stratified(params)
        if text == nkc.DETAIL_QUERY:
            return self.detail(params)
        raise AssertionError(f"unexpected query: {text[:80]}")

    def _filter(self, e, params):
        types = params.get("types")
        if types is not None and e.get("predicate") not in types:
            return False
        if params.get("coverage_only"):
            origins = e.get("origins") or []
            if origins and not any(o is None or o != "pdf-legacy" for o in origins):
                return False
        return True

    def neighbors(self, params, depth):
        s = params["start"]
        if s not in self.g.entities:
            return []
        lw = params["loop_weight"]
        by_a: dict = {}
        for e1, a in _occ(self.g, s, lw):
            by_a.setdefault(a, []).append(e1)
        rows = []
        for a, e1s in by_a.items():
            for e in e1s:
                if self._filter(e, params):
                    rows.append((a, e, 1))
            if depth >= 2:
                for e2, b in _occ(self.g, a, lw):
                    w = sum(1 for x in e1s if x is not e2)
                    if w > 0 and self._filter(e2, params):
                        rows.append((b, e2, w))
            if depth >= 3:
                for e2, b in _occ(self.g, a, lw):
                    if not any(x is not e2 for x in e1s):
                        continue
                    for e3, c in _occ(self.g, b, lw):
                        if e3 is e2:
                            continue
                        w = sum(1 for x in e1s if x is not e2 and x is not e3)
                        if w > 0 and self._filter(e3, params):
                            rows.append((c, e3, w))
        rows.sort(key=lambda r: (_tb(r[1]["_key"]), _tb(r[0])))
        rows.sort(key=lambda r: (_ck(r[1].get("confidence")), _pc(r[1])), reverse=True)
        agg: dict = {}
        for v, e, w in rows[: params["pool_cap"]]:
            agg[(v, e["_key"])] = agg.get((v, e["_key"]), 0) + w
        out = []
        for (v, k), w in agg.items():
            e = self.by_key[k]
            out.append(
                {
                    "eid": f"el:{k}",
                    "key": k,
                    "vid": v,
                    "predicate": e.get("predicate"),
                    "confidence": e.get("confidence"),
                    "prov": _pc(e),
                    "w": w,
                }
            )
        random.Random(len(out)).shuffle(out)  # aggregation loses order; client must re-sort
        return out

    def stratified(self, params):
        s = params["start"]
        if s not in self.g.entities:
            return []
        preds = params.get("preds")
        rows = []
        for e, v in _occ(self.g, s, params["loop_weight"]):
            if preds is not None and (e.get("predicate") or "").upper() not in preds:
                continue
            if self._filter(e, {"coverage_only": params["coverage_only"]}):
                cc = 0.5 if e.get("confidence") is None else e["confidence"]
                rows.append((v, e, cc))
        rows.sort(key=lambda r: (_tb(r[1]["_key"]), _tb(r[0])))
        rows.sort(key=lambda r: r[2], reverse=True)
        return [
            {
                "eid": f"el:{e['_key']}",
                "key": e["_key"],
                "vid": v,
                "predicate": e.get("predicate"),
                "cconf": cc,
            }
            for v, e, cc in rows[: params["pool_cap"]]
        ]

    def detail(self, params):
        out = []
        for ref in params["eids"]:
            out.append({"kind": "edge", "ref": ref, "props": m.edge_to_rel(self.by_key[ref[3:]])})
        for ref in params["vids"]:
            out.append(
                {"kind": "node", "ref": ref, "props": m.entity_to_node(self.g.entities[ref])}
            )
        return out


def _graph_client(g: _Graph) -> tuple[Neo4jKGClient, FakeDriver]:
    return _client(_CypherEmulator(g))


def _random_graph(seed: int, n_nodes: int = 7, n_edges: int = 22) -> _Graph:
    rnd = random.Random(seed)
    keys = [f"n{i}" for i in range(n_nodes)]
    ents = {f"{ENT}/{k}": _ent_doc(k) for k in keys}
    ents[f"{ENT}/n1"]["releases"] = None
    edges = []
    for i in range(n_edges):
        frm = rnd.choice(keys[:3]) if rnd.random() < 0.6 else rnd.choice(keys)
        to = frm if rnd.random() < 0.12 else rnd.choice(keys)  # self-loops
        over: dict = {
            "predicate": rnd.choice(["USES_TABLE", "PART_OF", "REQUIRES_ROLE", None]),
            "confidence": rnd.choice([None, 0.7, 0.9, 0.9, 0.95, 1.0, 1]),
        }
        roll = rnd.random()
        if roll < 0.15:
            over["origins"], over["provenance"] = ["pdf-legacy"], _prov(1, "pdf-legacy")
        elif roll < 0.25:
            over["origins"] = []
            over["provenance"] = []
        elif roll < 0.35:
            del_keys = ("origins", "provenance")  # v2-shaped edge
            edge = _edge_doc(f"k{i:03d}", frm, to, **over)
            for k in del_keys:
                edge.pop(k)
            edges.append(edge)
            continue
        else:
            over["provenance"] = _prov(rnd.randint(0, 3))
        if rnd.random() < 0.1:
            over["source_quote"] = None
        edges.append(_edge_doc(f"k{i:03d}", frm, to, **over))
        if rnd.random() < 0.15:  # parallel edge, same endpoints
            edges.append(_edge_doc(f"p{i:03d}", frm, to, **over))
    return _Graph(ents, edges)


# --- query text: the shape the emulator relies on --------------------------------------


def test_neighbors_queries_exist_for_every_clamped_depth():
    assert set(nkc.NEIGHBORS_QUERIES) == {1, 2, 3}


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_neighbors_query_shape(depth):
    q = nkc.NEIGHBORS_QUERIES[depth]
    assert q.startswith("MATCH (s:Entity {id: $start})")
    # ANY occurrences: non-loop edges once, a self-loop $loop_weight times
    assert "WHERE a <> s" in q and "MATCH (s)-[e1]->(s)" in q
    assert "UNWIND range(1, $loop_weight)" in q
    assert "collect(e1) AS e1s" in q
    # the type and coverage filters apply to the emitted edge, never the first hop
    assert "$types IS NULL OR e.predicate IN $types" in q
    assert "NOT $coverage_only" in q and "'pdf-legacy'" in q
    assert "e1.predicate" not in q
    # top-K over weighted rows BEFORE aggregation, nulls last, provenance_count tiebreak
    tail = q[q.index("ORDER BY") :]
    assert tail.index("LIMIT $pool_cap") < tail.index("sum(w) AS w")
    assert "CASE WHEN e.confidence IS NULL THEN 0 ELSE 1 END DESC, e.confidence DESC" in q
    assert "coalesce(e.provenance_count, 0) AS prov" in q
    assert "e.key ASC, v.id ASC" in q
    for alias in ("eid", "key", "vid", "predicate", "confidence", "prov", "w"):
        assert f" AS {alias}" in tail
    assert "provenance_json" not in q  # parsed only for returned edges (DETAIL_QUERY)
    assert ("size([x IN e1s WHERE x <> e2])" in q) == (depth >= 2)
    assert ("size([x IN e1s WHERE x <> e2 AND x <> e3])" in q) == (depth >= 3)
    if depth == 3:
        assert "WHERE e3 <> e2" in q


def test_stratified_query_shape():
    q = nkc.STRATIFIED_QUERY
    assert "UNWIND range(1, $loop_weight)" in q
    assert "$preds IS NULL OR toUpper(e.predicate) IN $preds" in q
    assert "NOT $coverage_only" in q
    assert "coalesce(e.confidence, 0.5) AS cconf" in q
    assert "ORDER BY cconf DESC, e.key ASC, v.id ASC" in q
    assert "LIMIT $pool_cap" in q and "sum(" not in q  # duplicate loop rows stay rows
    for alias in ("eid", "key", "vid", "predicate", "cconf"):
        assert f" AS {alias}" in q


def test_detail_query_fetches_by_element_id_and_entity_id():
    q = nkc.DETAIL_QUERY
    assert "elementId(r) IN $eids" in q and "MATCH (n:Entity) WHERE n.id IN $vids" in q
    assert q.startswith("CALL () {")
    assert "properties(r)" in q and "properties(n)" in q


def test_neighbors_queries_contain_no_caller_text():
    c, drv = _client(lambda t, p: [])
    hostile = "entities_v3/x' OR 1=1 //"
    c.neighbors(hostile, types=["A`B"], depth=2)
    c.neighbors_stratified(hostile, predicates=["a`b"])
    for call in drv.calls:
        assert hostile not in call["query"] and "A`B" not in call["query"]


# --- parameters mirror Arango's bind vars ----------------------------------------------


def test_neighbors_params_and_clamps():
    c, drv = _client(lambda t, p: [])
    out = c.neighbors("entities_v3/x")
    assert out == {"nodes": [], "edges": [], "fetched": 0}
    (call,) = drv.calls  # no detail query for an empty result
    assert call["query"] == nkc.NEIGHBORS_QUERIES[1]
    assert call["params"] == {
        "start": "entities_v3/x",
        "types": None,
        "coverage_only": False,
        "pool_cap": NEIGHBORS_POOL_CAP,
        "loop_weight": nkc.SELF_LOOP_DEGREE_WEIGHT,
    }
    assert call["session"]["default_access_mode"] == "READ"
    for depth, used in ((0, 1), (-4, 1), (2, 2), (3, 3), (9, 3)):
        c.neighbors("entities_v3/x", depth=depth)
        assert drv.calls[-1]["query"] == nkc.NEIGHBORS_QUERIES[used]
    c.neighbors("entities_v3/x", types=[], coverage_only=True)
    assert drv.calls[-1]["params"]["types"] is None  # `if types:` in Arango
    assert drv.calls[-1]["params"]["coverage_only"] is True
    c.neighbors("entities_v3/x", types=["USES_TABLE"])
    assert drv.calls[-1]["params"]["types"] == ["USES_TABLE"]  # case-sensitive, as AQL


def test_neighbors_limit_clamped_like_arango():
    g = _Graph(
        {f"{ENT}/{k}": _ent_doc(k) for k in ["hub", *[f"l{i}" for i in range(600)]]},
        [_edge_doc(f"e{i:03d}", "hub", f"l{i}") for i in range(600)],
    )
    c, _ = _graph_client(g)
    assert c.neighbors(f"{ENT}/hub", limit=0)["fetched"] == 1
    assert c.neighbors(f"{ENT}/hub", limit=10_000)["fetched"] == 500


def test_stratified_params_and_clamps():
    c, drv = _client(lambda t, p: [])
    out = c.neighbors_stratified("entities_v3/x", predicates=["uses_table", "Part_Of"])
    assert out == {"nodes": [], "edges": [], "fetched": 0}
    (call,) = drv.calls
    assert call["query"] == nkc.STRATIFIED_QUERY
    assert call["params"] == {
        "start": "entities_v3/x",
        "preds": ["USES_TABLE", "PART_OF"],
        "coverage_only": False,
        "pool_cap": nkc.STRATIFIED_POOL_CAP,
        "loop_weight": nkc.SELF_LOOP_DEGREE_WEIGHT,
    }
    assert nkc.STRATIFIED_POOL_CAP == 5000
    c.neighbors_stratified("entities_v3/x", predicates=[])
    assert drv.calls[-1]["params"]["preds"] is None


# --- shapes ----------------------------------------------------------------------------


def _small_graph() -> _Graph:
    ents = {f"{ENT}/{k}": _ent_doc(k) for k in ("a", "b", "c")}
    ents[f"{ENT}/b"]["type"] = None
    edges = [
        _edge_doc("e1", "a", "b", confidence=1.0, provenance=_prov(2)),
        _edge_doc("e2", "c", "a", predicate="PART_OF", source_quote=None),
        _edge_doc("e3", "a", "c", origins=None, provenance=None),  # v2-shaped row
    ]
    edges[2].pop("origins")
    edges[2].pop("provenance")
    return _Graph(ents, edges)


def test_neighbors_returns_arango_node_and_edge_shapes():
    g = _small_graph()
    c, drv = _graph_client(g)
    out = c.neighbors(f"{ENT}/a")
    assert out == _aql_neighbors(g, f"{ENT}/a")
    e1 = out["edges"][0]
    assert set(e1) == {
        "id",
        "source",
        "target",
        "predicate",
        "confidence",
        "extraction_type",
        "releases",
        "source_document",
        "source_quote",
        "updated_at",
        "origins",
        "best_provenance",
    }
    assert e1["id"] == "e1" and e1["source"] == f"{ENT}/a" and e1["target"] == f"{ENT}/b"
    assert len(e1["source_quote"]) == 240
    assert e1["best_provenance"]["chunk_ids"] == ["c0", "c1", "c2", "c3", "c4"]
    assert len(e1["best_provenance"]["source_quote"]) == 240
    by_id = {e["id"]: e for e in out["edges"]}
    assert by_id["e2"]["source_quote"] == ""
    assert "origins" not in by_id["e3"] and "best_provenance" not in by_id["e3"]
    assert {n["id"]: n for n in out["nodes"]}[f"{ENT}/b"] == {
        "id": f"{ENT}/b",
        "name": "b",
        "type": None,
        "releases": ["zurich"],
        "updated_at": "2026-09-09T00:00:00+00:00",
    }
    detail = drv.calls[-1]
    assert detail["query"] == nkc.DETAIL_QUERY
    assert sorted(detail["params"]["eids"]) == ["el:e1", "el:e2", "el:e3"]


def test_provenance_json_parsed_only_for_returned_edges(monkeypatch):
    hub = ["hub", *[f"l{i}" for i in range(40)]]
    g = _Graph(
        {f"{ENT}/{k}": _ent_doc(k) for k in hub},
        [_edge_doc(f"e{i:02d}", "hub", f"l{i}", provenance=_prov(i % 4)) for i in range(40)],
    )
    parsed = []
    real = nkc.rel_to_edge

    def spy(props):
        parsed.append(props["key"])
        return real(props)

    monkeypatch.setattr(nkc, "rel_to_edge", spy)
    c, drv = _graph_client(g)
    out = c.neighbors(f"{ENT}/hub", limit=5)
    assert len(out["edges"]) == 5 and sorted(parsed) == sorted(e["id"] for e in out["edges"])
    assert len(drv.calls[-1]["params"]["eids"]) == 5


def test_neighbors_unknown_vertex_is_empty():
    c, _ = _graph_client(_small_graph())
    assert c.neighbors(f"{ENT}/nope", depth=2) == {"nodes": [], "edges": [], "fetched": 0}
    assert c.neighbors_stratified(f"{ENT}/nope") == {"nodes": [], "edges": [], "fetched": 0}


def test_detail_missing_row_raises_kg_error():
    def responder(text, params):
        if text == nkc.DETAIL_QUERY:
            return []
        return [
            {
                "eid": "el:e1",
                "key": "e1",
                "vid": f"{ENT}/b",
                "predicate": "P",
                "confidence": 0.9,
                "prov": 1,
                "w": 1,
            }
        ]

    c, _ = _client(responder)
    with pytest.raises(Neo4jKGError, match="neighbors failed"):
        c.neighbors(f"{ENT}/a")


# --- ranking semantics ----------------------------------------------------------------


def _star(spec: list[tuple], center: str = "hub") -> _Graph:
    """Star graph: spec rows are (key, predicate, confidence, n_provenance)."""
    ents = {f"{ENT}/{center}": _ent_doc(center)}
    edges = []
    for key, pred, conf, nprov in spec:
        ents[f"{ENT}/t_{key}"] = _ent_doc(f"t_{key}")
        edges.append(
            _edge_doc(
                key, center, f"t_{key}", predicate=pred, confidence=conf, provenance=_prov(nprov)
            )
        )
    return _Graph(ents, edges)


def test_neighbors_orders_confidence_then_provenance_count_then_predicate_rank():
    g = _star(
        [
            ("a1", "A", 0.9, 1),
            ("a2", "A", 0.9, 1),
            ("a3", "A", 0.9, 1),
            ("b1", "B", 0.9, 1),
            ("b2", "B", 0.9, 1),
            ("hp", "A", 0.9, 3),  # more provenance beats predicate rank
            ("top", "B", 1.0, 0),  # higher confidence beats provenance
            ("nul", "A", None, 9),  # null confidence sorts last (AQL DESC)
        ]
    )
    c, _ = _graph_client(g)
    out = c.neighbors(f"{ENT}/hub", limit=100)
    # ranks: top is B#0 and hp is A#0, so the 0.9/1 band is a1 A#1, b1 B#1, a2 A#2,
    # b2 B#2, a3 A#3 (equal ranks keep pool order)
    assert [e["id"] for e in out["edges"]] == ["top", "hp", "a1", "b1", "a2", "b2", "a3", "nul"]
    assert out == _aql_neighbors(g, f"{ENT}/hub", limit=100)
    assert [e["id"] for e in c.neighbors(f"{ENT}/hub", limit=4)["edges"]] == [
        "top",
        "hp",
        "a1",
        "b1",
    ]


def test_neighbors_self_loop_rows_count_twice_and_consume_rank():
    g = _Graph(
        {f"{ENT}/{k}": _ent_doc(k) for k in ("hub", "x", "y")},
        [
            _edge_doc("aa_loop", "hub", "hub", predicate="A"),
            _edge_doc("b", "hub", "x", predicate="A"),
            _edge_doc("c", "hub", "y", predicate="B"),
        ],
    )
    c, _ = _graph_client(g)
    out = c.neighbors(f"{ENT}/hub", limit=3)
    # rows: loop (rank 0), loop (rank 1), c (B rank 0), b (A rank 2) -> cap 3 drops b
    assert out["fetched"] == 3
    assert [e["id"] for e in out["edges"]] == ["aa_loop", "c"]
    assert out == _aql_neighbors(g, f"{ENT}/hub", limit=3)


def test_neighbors_depth_2_multiplicity_from_parallel_edges():
    # hub has 3 parallel edges to x; x has one more edge to y. Depth-2 rows (y, xy)
    # exist once per first hop: weight 3. Each parallel edge also re-emerges at
    # depth 2 via its two siblings (rows (hub, p_i) twice each).
    g = _Graph(
        {f"{ENT}/{k}": _ent_doc(k) for k in ("hub", "x", "y")},
        [
            _edge_doc("p1", "hub", "x", predicate="A", confidence=0.5),
            _edge_doc("p2", "x", "hub", predicate="A", confidence=0.5),
            _edge_doc("p3", "hub", "x", predicate="A", confidence=0.5),
            _edge_doc("xy", "x", "y", predicate="B", confidence=0.9),
        ],
    )
    c, _ = _graph_client(g)
    out = c.neighbors(f"{ENT}/hub", depth=2, limit=500)
    assert out["fetched"] == 3 + 3 + 3 * 2  # xy x3, p_i at depth 1, p_i x2 at depth 2
    assert out == _aql_neighbors(g, f"{ENT}/hub", depth=2, limit=500)
    top3 = c.neighbors(f"{ENT}/hub", depth=2, limit=3)
    assert [e["id"] for e in top3["edges"]] == ["xy"] and top3["fetched"] == 3


def test_neighbors_filters_apply_to_emitted_edge_only():
    # The first hop is a pdf-legacy USES_TABLE edge; at depth 2 the PART_OF edge
    # behind it is still reached, exactly as AQL's row filter (not a PRUNE) does.
    g = _Graph(
        {f"{ENT}/{k}": _ent_doc(k) for k in ("s", "a", "b")},
        [
            _edge_doc(
                "legacy", "s", "a", origins=["pdf-legacy"], provenance=_prov(1, "pdf-legacy")
            ),
            _edge_doc("deep", "a", "b", predicate="PART_OF"),
        ],
    )
    c, _ = _graph_client(g)
    out = c.neighbors(f"{ENT}/s", depth=2, types=["PART_OF"], coverage_only=True)
    assert [e["id"] for e in out["edges"]] == ["deep"]
    assert out == _aql_neighbors(g, f"{ENT}/s", depth=2, types=["PART_OF"], coverage_only=True)


def test_coverage_only_keeps_edges_without_origins_and_mixed_origins():
    g = _Graph(
        {f"{ENT}/{k}": _ent_doc(k) for k in ("s", "a", "b", "c", "d")},
        [
            _edge_doc("legacy", "s", "a", origins=["pdf-legacy"]),
            _edge_doc("mixed", "s", "b", origins=["pdf-legacy", "markdown"]),
            _edge_doc("empty", "s", "c", origins=[]),
            _edge_doc("absent", "s", "d"),
        ],
    )
    g.edges[3].pop("origins")
    c, _ = _graph_client(g)
    got = {e["id"] for e in c.neighbors(f"{ENT}/s", coverage_only=True)["edges"]}
    assert got == {"mixed", "empty", "absent"}
    got_s = {e["id"] for e in c.neighbors_stratified(f"{ENT}/s", coverage_only=True)["edges"]}
    assert got_s == got


def test_neighbors_pool_cap_ranks_only_the_top_band():
    # 5200 rows at 0.9 of predicate A outrank 10 B rows at 0.8 -> B never reaches the
    # pool, so no predicate interleaving happens for it.
    spec = [(f"a{i:04d}", "A", 0.9, 1) for i in range(5200)]
    spec += [(f"b{i:02d}", "B", 0.8, 1) for i in range(10)]
    g = _star(spec)
    c, _ = _graph_client(g)
    out = c.neighbors(f"{ENT}/hub", limit=500)
    assert out["fetched"] == 500
    assert all(e["predicate"] == "A" for e in out["edges"])
    assert out == _aql_neighbors(g, f"{ENT}/hub", limit=500)


def test_neighbors_pool_cut_inside_weighted_group_is_exact():
    # Weighted candidate rows can straddle the pool cap: only the remaining slots count.
    g = _Graph(
        {f"{ENT}/{k}": _ent_doc(k) for k in ("hub", "x", "y")},
        [_edge_doc(f"p{i}", "hub", "x", confidence=0.5) for i in range(4)]
        + [_edge_doc("xy", "x", "y", predicate="B", confidence=0.9)],
    )
    c, _ = _graph_client(g)
    for cap in (1, 2, 3, 5, 6, 9):
        exp = _aql_neighbors(g, f"{ENT}/hub", depth=2, limit=500, pool_cap=cap)
        rows = _CypherEmulator(g).neighbors(
            {
                "start": f"{ENT}/hub",
                "types": None,
                "coverage_only": False,
                "pool_cap": cap,
                "loop_weight": nkc.SELF_LOOP_DEGREE_WEIGHT,
            },
            2,
        )
        ranked = nkc.rank_neighbor_rows(rows, cap, 500)
        assert len(ranked) == exp["fetched"], cap
        assert [r["key"] for r in ranked][:1] == [e["id"] for e in exp["edges"]][:1], cap


@pytest.mark.parametrize("seed", range(60))
def test_neighbors_match_brute_force_aql_on_random_graphs(seed):
    g = _random_graph(seed)
    c, _ = _graph_client(g)
    rnd = random.Random(1000 + seed)
    for start in (f"{ENT}/n0", f"{ENT}/n1", f"{ENT}/n{rnd.randint(2, 6)}"):
        for depth in (1, 2, 3):
            for types in (None, ["USES_TABLE", "PART_OF"]):
                for cov in (False, True):
                    for limit in (1, 3, 7, 100):
                        kw = dict(depth=depth, types=types, limit=limit, coverage_only=cov)
                        assert c.neighbors(start, **kw) == _aql_neighbors(g, start, **kw), (
                            seed,
                            start,
                            kw,
                        )


@pytest.mark.parametrize("seed", range(60))
def test_stratified_match_brute_force_aql_on_random_graphs(seed):
    g = _random_graph(seed, n_edges=30)
    c, _ = _graph_client(g)
    for start in (f"{ENT}/n0", f"{ENT}/n1", f"{ENT}/n2"):
        for pp, overall in ((2, 50), (1, 1), (3, 2), (1, 4)):
            for preds in (None, ["uses_table"], ["Part_Of", "REQUIRES_ROLE"]):
                for cov in (False, True):
                    kw = dict(
                        per_predicate=pp, overall=overall, predicates=preds, coverage_only=cov
                    )
                    got = c.neighbors_stratified(start, **kw)
                    assert got == _aql_stratified(g, start, **kw), (seed, start, kw)


def test_stratified_union_of_per_predicate_and_overall_sorted_by_key():
    g = _star(
        [
            ("z_a1", "A", 1.0, 0),
            ("y_a2", "A", 0.99, 0),
            ("x_a3", "A", 0.98, 0),
            ("w_b1", "B", 0.1, 0),
            ("v_n", "B", None, 0),  # null -> 0.5 for ordering, null in the output
        ]
    )
    c, _ = _graph_client(g)
    out = c.neighbors_stratified(f"{ENT}/hub", per_predicate=1, overall=2)
    # by_pred: z_a1 (A), v_n (B: 0.5 > 0.1); overall top 2: z_a1, y_a2
    assert [e["id"] for e in out["edges"]] == ["v_n", "y_a2", "z_a1"]
    assert {e["id"]: e for e in out["edges"]}["v_n"]["confidence"] is None
    assert out["fetched"] == 5
    assert [n["id"] for n in out["nodes"]] == [f"{ENT}/t_v_n", f"{ENT}/t_y_a2", f"{ENT}/t_z_a1"]


def test_stratified_self_loop_takes_two_per_predicate_slots():
    g = _Graph(
        {f"{ENT}/{k}": _ent_doc(k) for k in ("hub", "x")},
        [
            _edge_doc("loop", "hub", "hub", predicate="A", confidence=1.0),
            _edge_doc("ax", "hub", "x", predicate="A", confidence=0.9),
        ],
    )
    c, _ = _graph_client(g)
    out = c.neighbors_stratified(f"{ENT}/hub", per_predicate=2, overall=1)
    assert [e["id"] for e in out["edges"]] == ["loop"] and out["fetched"] == 3
    assert out == _aql_stratified(g, f"{ENT}/hub", per_predicate=2, overall=1)


def test_stratified_pool_cap():
    spec = [(f"a{i:04d}", "A", 0.9, 0) for i in range(5100)] + [("b0", "B", 0.1, 0)]
    g = _star(spec)
    c, _ = _graph_client(g)
    out = c.neighbors_stratified(f"{ENT}/hub")
    assert out["fetched"] == 5000
    assert "b0" not in {e["id"] for e in out["edges"]}  # outside the 5000-row pool
    assert out == _aql_stratified(g, f"{ENT}/hub")


# =====================================================================================
# parity comparators (live) and their own tests
# =====================================================================================


def _band(conf, prov) -> tuple:
    return (_ck(conf), prov)


def _straddling_bands(hist, row_cap: int, pool_cap: int = NEIGHBORS_POOL_CAP):
    """Tie bands the final LIMIT cuts through, and the expected ``fetched``.

    Args:
        hist: ``[(confidence, provenance_count, [predicate,] rows)]`` over Arango's whole
            filtered traversal (rows, not distinct edges).
        row_cap: The clamped ``limit``.
        pool_cap: The pool LIMIT.

    Returns:
        ``(bands, fetched)``. A band is ``_band(conf, prov)``; it straddles when rows of
        it fall on both sides of the final cut. The pool cut needs no separate check:
        it is the lowest pool band, and the final list is a prefix of the pool.
    """
    agg: dict = {}
    for conf, prov, *_, n in hist:
        b = _band(conf, prov)
        agg[b] = agg.get(b, 0) + int(n)
    total = sum(agg.values())
    final = min(row_cap, min(pool_cap, total))
    out, lo = set(), 0
    for b in sorted(agg, reverse=True):
        hi = lo + agg[b]
        if lo < final < hi:
            out.add(b)
        lo = hi
    return out, final


@dataclass
class NeighborsOracle:
    """Arango-side evidence for ``_assert_neighbors_parity`` (all lazy).

    Attributes:
        hist: () -> [(confidence, provenance_count, predicate, rows)] of the filtered
            traversal.
        band_of: keys -> {key: band} from the Arango edge documents.
        band_rows: band -> [(key, predicate, rows)]: every edge of that band in the
            filtered traversal with its row multiplicity.
        rows_for: keys -> {key: set(vertex ids emitted with it by the traversal)}.
        expected_edges: keys -> {key: edge dict as ArangoKGClient builds it}.
        expected_nodes: ids -> {id: node dict as ArangoKGClient builds it}.
    """

    hist: Callable[[], list]
    band_of: Callable[[list], dict]
    band_rows: Callable[[tuple], list]
    rows_for: Callable[[list], dict]
    expected_edges: Callable[[list], dict]
    expected_nodes: Callable[[list], dict]


def _min_edges(mults: list, rows: int) -> int:
    """Fewest distinct edges whose row multiplicities cover ``rows`` rows."""
    count = 0
    for m_ in sorted(mults, reverse=True):
        if rows <= 0:
            break
        rows -= m_
        count += 1
    return count


def _pred_count_bounds(hist, band, row_cap: int, band_rows, pool_cap: int = NEIGHBORS_POOL_CAP):
    """Feasible per-predicate DISTINCT-edge counts selected from a straddling band.

    Inside ``band`` predicate P holds pred_rank values ``c_P .. c_P + n_P - 1``
    whatever the tie order (``c_P``: P's rows in better bands, ``n_P``: P's rows in
    the band). The final sort takes the band's rows by rank, so with boundary rank
    ``r*`` P gets every rank below ``r*`` -- exact -- plus possibly one row at ``r*``
    when more predicates hold ``r*`` than slots remain. Which of P's rows (and so
    how many distinct edges, when an edge has several rows) is tie order; the edge
    range covers that.

    Args:
        hist: ``[(confidence, provenance_count, predicate, rows)]``.
        band: The straddling band.
        row_cap: The clamped ``limit``.
        band_rows: ``band -> [(key, predicate, rows)]``.
        pool_cap: The pool LIMIT.

    Returns:
        ``{predicate: (lo, hi)}`` distinct-edge bounds, or ``None`` when the pool cut
        also falls inside ``band`` (which rows enter the pool is tie order, so the
        per-predicate rank ranges are not determined).
    """
    agg: dict = {}
    for conf, prov, pred, n in hist:
        per = agg.setdefault(_band(conf, prov), {})
        per[pred] = per.get(pred, 0) + int(n)
    total = sum(sum(v.values()) for v in agg.values())
    pool = min(pool_cap, total)
    final = min(row_cap, pool)
    above: dict = {}
    better = 0
    for b in sorted(agg, reverse=True):
        if b == band:
            break
        for pred, n in agg[b].items():
            above[pred] = above.get(pred, 0) + n
            better += n
    held = agg[band]
    if better < pool < better + sum(held.values()):
        return None
    k = final - better

    def below(r: int) -> int:
        return sum(max(0, min(r - above.get(p_, 0), n_)) for p_, n_ in held.items())

    r_star = 0
    while below(r_star + 1) < k:
        r_star += 1
    slots = k - below(r_star)
    holders = [p_ for p_, n_ in held.items() if above.get(p_, 0) <= r_star < above.get(p_, 0) + n_]
    mults: dict = {}
    for _key, pred, rows in band_rows(band):
        mults.setdefault(pred, []).append(int(rows))
    out = {}
    for pred, n in held.items():
        lo = max(0, min(r_star - above.get(pred, 0), n))
        hi = lo + (1 if pred in holders else 0)
        if pred in holders and slots == len(holders):
            lo = hi
        ms = mults.get(pred, [])
        out[pred] = (_min_edges(ms, lo), min(hi, len(ms)))
    return out


def _assert_neighbors_parity(a: dict, n: dict, limit: int, oracle: NeighborsOracle, label) -> None:
    """Exact parity except inside a tie band the LIMIT provably cuts through."""
    limit = max(1, min(limit, 500))
    ea = {e["id"]: e for e in a["edges"]}
    en = {e["id"]: e for e in n["edges"]}
    assert len(ea) == len(a["edges"]) and len(en) == len(n["edges"]), (label, "duplicate edge")
    for k in ea.keys() & en.keys():
        assert ea[k] == en[k], (label, k, "edge content")
    na = {v["id"]: v for v in a["nodes"]}
    nn = {v["id"]: v for v in n["nodes"]}
    for v in na.keys() & nn.keys():
        assert na[v] == nn[v], (label, v, "node content")
    assert a["fetched"] == n["fetched"], (label, "fetched")
    edge_diff = ea.keys() ^ en.keys()
    node_diff = na.keys() ^ nn.keys()
    ids_a, ids_n = list(ea), list(en)
    if not edge_diff and not node_diff and ids_a == ids_n:
        return
    straddling, final = _straddling_bands(oracle.hist(), limit)
    assert a["fetched"] == final, (label, "Arango fetched disagrees with the row model")
    bands = oracle.band_of(sorted(ea.keys() | en.keys()))
    for name, ids in (("arango", ids_a), ("neo4j", ids_n)):
        seq = [bands.get(k) for k in ids]
        assert None not in seq, (label, name, "edge missing from Arango")
        assert seq == sorted(seq, reverse=True), (label, name, "edge order not band-sorted")
    for k in edge_diff:
        assert bands.get(k) in straddling, (label, k, "edge differs outside a straddling tie band")
    hist = oracle.hist()
    for band in straddling:
        bounds = _pred_count_bounds(hist, band, limit, oracle.band_rows)
        if bounds is None:  # pool cut inside this band: per-predicate counts are tie order
            continue
        for name, side in (("arango", ea), ("neo4j", en)):
            counts: dict = {}
            for k, e in side.items():
                if bands.get(k) == band:
                    counts[e["predicate"]] = counts.get(e["predicate"], 0) + 1
            for pred in bounds.keys() | counts.keys():
                lo, hi = bounds.get(pred, (0, 0))
                got = counts.get(pred, 0)
                assert lo <= got <= hi, (
                    "per-predicate count in tie band (pred_rank)",
                    label,
                    name,
                    band,
                    pred,
                    got,
                    (lo, hi),
                )
    only_n = sorted(en.keys() - ea.keys())
    if only_n:
        rows = oracle.rows_for(only_n)
        exp = oracle.expected_edges(only_n)
        for k in only_n:
            assert rows.get(k), (label, k, "edge not emitted by Arango's traversal")
            assert en[k] == exp[k], (label, k, "tie-band edge content")
    if node_diff:
        tie_edges = sorted(k for k in ea.keys() | en.keys() if bands[k] in straddling)
        assert tie_edges, (label, "nodes differ but no tie band straddles the limit")
        vids = set().union(*oracle.rows_for(tie_edges).values())
        for v in node_diff:
            assert v in vids, (label, v, "node differs outside a straddling tie band")
        only_nn = sorted(nn.keys() - na.keys())
        exp_nodes = oracle.expected_nodes(only_nn) if only_nn else {}
        for v in only_nn:
            assert nn[v] == exp_nodes[v], (label, v, "tie-band node content")
    # Differences, if any, are confined to straddling tie bands: proven, not waved through.


def _strat_bounds(rows, pp: int, overall: int, pool_cap: int = 5000):
    """(must, may) edge-key sets for neighbors_stratified under every legal tie order.

    Args:
        rows: ``[(key, predicate, coalesced_confidence, vertex_id)]`` -- Arango's full
            filtered depth-1 traversal (a self-loop appears twice).
        pp: Clamped per_predicate.
        overall: Clamped overall.
        pool_cap: The pool LIMIT.

    Returns:
        ``must``: edges returned whatever order AQL picks among equal confidences;
        ``may``: edges some legal order returns. ``must == may`` without ties at a cut.
    """
    scores = sorted((r[2] for r in rows), reverse=True)
    if len(rows) > pool_cap and scores[pool_cap] == scores[pool_cap - 1]:
        b0 = scores[pool_cap - 1]
        certain = [r for r in rows if r[2] > b0]
        possible = [r for r in rows if r[2] >= b0]
    elif len(rows) > pool_cap:
        b0 = scores[pool_cap - 1]
        certain = possible = [r for r in rows if r[2] >= b0]
    else:
        certain = possible = list(rows)
    certain_ids = {id(r) for r in certain}
    must, may = set(), set()
    for r in possible:
        same = [x for x in certain if x[1] == r[1]]
        gt_p = sum(1 for x in same if x[2] > r[2])
        gt_all = sum(1 for x in certain if x[2] > r[2])
        if gt_p < pp or gt_all < overall:
            may.add(r[0])
        if id(r) in certain_ids:
            ge_p = sum(1 for x in same if x[2] >= r[2])
            ge_all = sum(1 for x in certain if x[2] >= r[2])
            if ge_p <= pp or ge_all <= overall:
                must.add(r[0])
    return must, may


def _strat_count_bounds(rows, pp: int, overall: int, pool_cap: int = 5000):
    """Size and per-predicate DISTINCT-edge bounds for neighbors_stratified.

    The union is at most ``min(pp, n_P)`` rows per predicate plus ``overall`` rows,
    so it can never hold every "may" edge when ties leave several candidates. Per
    predicate P: at least ``min(pp, certain P rows)`` rows come from by_pred (as few
    distinct edges as multiplicities allow); at most ``min(pp, n_P)`` plus the P rows
    that could reach the overall top.

    Args:
        rows: ``[(key, predicate, coalesced_confidence, vertex_id)]`` (full traversal).
        pp: Clamped per_predicate.
        overall: Clamped overall.
        pool_cap: The pool LIMIT.

    Returns:
        ``(max_edges, {predicate: (lo, hi)})``.
    """
    scores = sorted((r[2] for r in rows), reverse=True)
    if len(rows) > pool_cap:
        b0 = scores[pool_cap - 1]
        straddles = scores[pool_cap] == b0
        certain = [r for r in rows if r[2] > b0] if straddles else [r for r in rows if r[2] >= b0]
        possible = [r for r in rows if r[2] >= b0]
    else:
        certain = possible = list(rows)
    preds = {r[1] for r in possible}
    max_edges = sum(min(pp, sum(1 for r in possible if r[1] == p_)) for p_ in preds) + overall
    bounds = {}
    for p_ in preds:
        mine = [r for r in possible if r[1] == p_]
        n_cert = sum(1 for r in certain if r[1] == p_)
        mult: dict = {}
        for r in mine:
            mult[r[0]] = mult.get(r[0], 0) + 1
        in_top = sum(1 for r in mine if sum(1 for x in certain if x[2] > r[2]) < overall)
        lo = _min_edges(list(mult.values()), min(pp, n_cert))
        hi = min(len(mult), min(pp, len(mine)) + min(overall, in_top))
        bounds[p_] = (lo, hi)
    return max_edges, bounds


@dataclass
class StratOracle:
    """Arango-side evidence for ``_assert_strat_parity``.

    Attributes:
        rows: ``[(key, predicate, coalesced_confidence, vertex_id)]`` (full traversal).
        expected_edges: keys -> {key: edge dict as ArangoKGClient builds it}.
        expected_nodes: ids -> {id: node dict as ArangoKGClient builds it}.
    """

    rows: list
    expected_edges: Callable[[list], dict]
    expected_nodes: Callable[[list], dict]


def _assert_strat_parity(a: dict, n: dict, pp: int, overall: int, oracle: StratOracle, label):
    """Exact parity except edges whose selection provably depends on a confidence tie."""
    pp = max(1, min(pp, 10))
    overall = max(1, min(overall, 500))
    must, may = _strat_bounds(oracle.rows, pp, overall)
    max_edges, pred_bounds = _strat_count_bounds(oracle.rows, pp, overall)
    pred_of = {r[0]: r[1] for r in oracle.rows}
    fetched = min(5000, len(oracle.rows)) if oracle.rows else 0
    for name, side in (("arango", a), ("neo4j", n)):
        ids = [e["id"] for e in side["edges"]]
        assert ids == sorted(ids), (label, name, "edges not in COLLECT key order")
        got = set(ids)
        assert must <= got, (label, name, "missing", sorted(must - got))
        assert got <= may, (label, name, "unexpected", sorted(got - may))
        assert side["fetched"] == fetched, (label, name, "fetched")
        assert len(got) <= max_edges, ("over-full union", label, name, len(got), max_edges)
        counts: dict = {}
        for k in got:
            counts[pred_of[k]] = counts.get(pred_of[k], 0) + 1
        for pred in pred_bounds.keys() | counts.keys():
            lo, hi = pred_bounds.get(pred, (0, 0))
            assert lo <= counts.get(pred, 0) <= hi, (
                "per-predicate count",
                label,
                name,
                pred,
                counts.get(pred, 0),
                (lo, hi),
            )
    ids_a = {e["id"] for e in a["edges"]}
    ids_n = {e["id"] for e in n["edges"]}
    if ids_a == ids_n:
        assert n == a, (label, "same edges, different response")
        return
    # Membership differs only inside may - must: tie-dependent by construction.
    vid_of = {r[0]: r[3] for r in oracle.rows}
    exp_e = oracle.expected_edges(sorted(ids_n))
    for e in n["edges"]:
        assert e == exp_e[e["id"]], (label, e["id"], "edge content")
    order = list(dict.fromkeys(vid_of[e["id"]] for e in n["edges"]))
    assert [v["id"] for v in n["nodes"]] == order, (label, "node order")
    exp_n = oracle.expected_nodes(order)
    for v in n["nodes"]:
        assert v == exp_n[v["id"]], (label, v["id"], "node content")


# --- comparator unit tests (the live checks are not vacuous) ---------------------------


def test_straddling_bands():
    hist = [(1.0, 2, 3), (0.9, 1, 4), (0.9, 0, 2), (None, 5, 1)]
    assert _straddling_bands(hist, 3) == (set(), 3)  # cut on a band boundary
    assert _straddling_bands(hist, 5) == ({_band(0.9, 1)}, 5)
    assert _straddling_bands(hist, 100) == (set(), 10)
    assert _straddling_bands(hist, 8) == ({_band(0.9, 0)}, 8)
    assert _straddling_bands(hist, 9) == (set(), 9)
    # pool cut inside a band: final == pool, the band straddles the final cut too
    assert _straddling_bands(hist, 100, pool_cap=6) == ({_band(0.9, 1)}, 6)
    # null confidence ranks last, and 1 == 1.0 is one band
    assert _straddling_bands([(1, 0, 2), (1.0, 0, 2), (None, 9, 3)], 3) == ({_band(1.0, 0)}, 3)


def _toy_oracle(g: _Graph, start: str, depth: int, types=None, cov=False) -> NeighborsOracle:
    """NeighborsOracle computed from the brute-force traversal of ``g``."""
    rows: list = []
    w = nkc.SELF_LOOP_DEGREE_WEIGHT

    def walk(x, used, d):
        for e, y in _occ(g, x, w):
            if e["_key"] in used:
                continue
            if _passes(e, types, cov):
                rows.append((y, e))
            if d + 1 < depth:
                walk(y, used | {e["_key"]}, d + 1)

    walk(start, frozenset(), 0)
    by_key = {e["_key"]: e for e in g.edges}

    def hist():
        h: dict = {}
        for _, e in rows:
            k = (e.get("confidence"), _pc(e), e.get("predicate"))
            h[k] = h.get(k, 0) + 1
        return [(c, p, pred, n) for (c, p, pred), n in h.items()]

    def band_rows(band):
        out: dict = {}
        for _, e in rows:
            if _band(e.get("confidence"), _pc(e)) == band:
                k = (e["_key"], e.get("predicate"))
                out[k] = out.get(k, 0) + 1
        return [(k, pred, n) for (k, pred), n in out.items()]

    def rows_for(keys):
        out: dict = {}
        for v, e in rows:
            if e["_key"] in keys:
                out.setdefault(e["_key"], set()).add(v)
        return out

    return NeighborsOracle(
        hist,
        lambda keys: {
            k: _band(by_key[k].get("confidence"), _pc(by_key[k])) for k in keys if k in by_key
        },
        band_rows,
        rows_for,
        lambda keys: {k: _eview(by_key[k]) for k in keys},
        lambda ids: {i: _vview(g.entities[i]) for i in ids},
    )


def _tie_star() -> _Graph:
    spec = [("top", "A", 1.0, 0)] + [(f"t{i}", "B", 0.9, 1) for i in range(4)]
    spec += [("low", "C", 0.5, 0)]
    return _star(spec)


def test_neighbors_comparator_accepts_swap_inside_straddling_band():
    g = _tie_star()
    s = f"{ENT}/hub"
    a = _aql_neighbors(g, s, limit=3)  # top + 2 of the 4 tied t* -> band straddles
    n = json.loads(json.dumps(a))
    swap = _eview(next(e for e in g.edges if e["_key"] == "t3"))
    n["edges"][2] = swap
    n["nodes"][2] = _vview(g.entities[f"{ENT}/t_t3"])
    _assert_neighbors_parity(a, n, 3, _toy_oracle(g, s, 1), "swap")


def test_neighbors_comparator_rejects_swap_when_band_fits():
    g = _tie_star()
    s = f"{ENT}/hub"
    a = _aql_neighbors(g, s, limit=5)  # top + all four t*: nothing straddles
    n = json.loads(json.dumps(a))
    n["edges"][4] = _eview(next(e for e in g.edges if e["_key"] == "low"))
    with pytest.raises(AssertionError, match="outside a straddling tie band"):
        _assert_neighbors_parity(a, n, 5, _toy_oracle(g, s, 1), "fits")


def test_neighbors_comparator_rejects_edge_outside_the_traversal_and_bad_content():
    g = _tie_star()
    s = f"{ENT}/hub"
    a = _aql_neighbors(g, s, limit=3)
    ghost = _edge_doc("t9", "elsewhere", "far", predicate="B", confidence=0.9, provenance=_prov(1))
    g2 = _Graph(dict(g.entities), [*g.edges, ghost])  # Arango knows the doc, not as a neighbor
    n = json.loads(json.dumps(a))
    n["edges"][2] = _eview(ghost)
    with pytest.raises(AssertionError, match="not emitted"):
        _assert_neighbors_parity(a, n, 3, _toy_oracle(g2, s, 1), "ghost")
    n = json.loads(json.dumps(a))
    n["edges"][1] = {**n["edges"][1], "confidence": 0.91}
    with pytest.raises(AssertionError, match="edge content"):
        _assert_neighbors_parity(a, n, 3, _toy_oracle(g, s, 1), "content")


def test_neighbors_comparator_rejects_fetched_and_order_errors():
    g = _tie_star()
    s = f"{ENT}/hub"
    a = _aql_neighbors(g, s, limit=6)
    n = json.loads(json.dumps(a))
    n["fetched"] = 5
    with pytest.raises(AssertionError, match="fetched"):
        _assert_neighbors_parity(a, n, 6, _toy_oracle(g, s, 1), "fetched")
    n = json.loads(json.dumps(a))
    n["edges"] = [n["edges"][-1], *n["edges"][:-1]]  # low before top
    with pytest.raises(AssertionError, match="band-sorted"):
        _assert_neighbors_parity(a, n, 6, _toy_oracle(g, s, 1), "order")
    n = json.loads(json.dumps(a))  # permutation inside the 0.9 band: legal
    n["edges"][1], n["edges"][2] = n["edges"][2], n["edges"][1]
    _assert_neighbors_parity(a, n, 6, _toy_oracle(g, s, 1), "perm")


def test_neighbors_comparator_node_diff_needs_a_straddling_band():
    g = _tie_star()
    s = f"{ENT}/hub"
    a = _aql_neighbors(g, s, limit=6)
    n = json.loads(json.dumps(a))
    n["nodes"][0] = _vview(g.entities[f"{ENT}/hub"])
    with pytest.raises(AssertionError, match="no tie band"):
        _assert_neighbors_parity(a, n, 6, _toy_oracle(g, s, 1), "nodes")


def test_strat_bounds():
    rows = [("a1", "A", 0.9, "v"), ("a2", "A", 0.9, "v"), ("a3", "A", 0.8, "v")]
    assert _strat_bounds(rows, 1, 1) == (set(), {"a1", "a2"})  # tie for the one slot
    assert _strat_bounds(rows, 2, 1) == ({"a1", "a2"}, {"a1", "a2"})
    rows2 = [*rows, ("b1", "B", 0.1, "v")]
    assert _strat_bounds(rows2, 1, 1) == ({"b1"}, {"a1", "a2", "b1"})
    # pool cut inside a band: the band rows are only "may"
    pool = [(f"x{i}", "X", 0.9, "v") for i in range(3)] + [("y", "Y", 1.0, "v")]
    assert _strat_bounds(pool, 10, 500, pool_cap=2) == ({"y"}, {"y", "x0", "x1", "x2"})


def test_strat_comparator_accepts_tie_swap_and_rejects_real_diffs():
    g = _star([("a1", "A", 0.9, 0), ("a2", "A", 0.9, 0), ("b1", "B", 0.5, 0)])
    s = f"{ENT}/hub"
    rows = [(e["_key"], e["predicate"], e["confidence"], y) for e, y in _occ(g, s, 2)]
    by_key = {e["_key"]: e for e in g.edges}
    oracle = StratOracle(
        rows,
        lambda keys: {k: _eview(by_key[k]) for k in keys},
        lambda ids: {i: _vview(g.entities[i]) for i in ids},
    )
    a = _aql_stratified(g, s, per_predicate=1, overall=1)  # a1 (tie with a2) + b1
    assert [e["id"] for e in a["edges"]] == ["a1", "b1"]
    n = {
        "nodes": [_vview(g.entities[f"{ENT}/t_a2"]), _vview(g.entities[f"{ENT}/t_b1"])],
        "edges": [_eview(by_key["a2"]), _eview(by_key["b1"])],
        "fetched": 3,
    }
    _assert_strat_parity(a, n, 1, 1, oracle, "swap")
    bad = json.loads(json.dumps(n))
    bad["edges"] = [_eview(by_key["a2"])]  # b1 is a must
    bad["nodes"] = bad["nodes"][:1]
    with pytest.raises(AssertionError, match="missing"):
        _assert_strat_parity(a, bad, 1, 1, oracle, "missing")
    unsorted = json.loads(json.dumps(a))
    unsorted["edges"].reverse()
    with pytest.raises(AssertionError, match="COLLECT key order"):
        _assert_strat_parity(a, unsorted, 1, 1, oracle, "order")
    stale = json.loads(json.dumps(n))
    stale["edges"][0]["extraction_type"] = "inferred"
    with pytest.raises(AssertionError, match="edge content"):
        _assert_strat_parity(a, stale, 1, 1, oracle, "content")
    a2 = _aql_stratified(g, s, per_predicate=2, overall=1)  # no tie at any cut
    with pytest.raises(AssertionError, match="missing"):
        _assert_strat_parity(a2, n, 2, 1, oracle, "no tie")


def test_pred_count_bounds():
    # band X=(0.9,1): A rows a0..a2, B rows b0..b2; better band holds one A row (c_A=1)
    hist = [(1.0, 0, "A", 1), (0.9, 1, "A", 3), (0.9, 1, "B", 3), (0.5, 0, "C", 1)]
    band = _band(0.9, 1)
    singles = [(f"a{i}", "A", 1) for i in range(3)] + [(f"b{i}", "B", 1) for i in range(3)]
    rows_of = {band: singles}.get
    # limit 4 -> k=3 from the band: B ranks 0,1,2; A ranks 1,2,3 -> r*=1: B#0 below,
    # rank 1 held by A and B with 2 slots -> exact: A 1, B 2
    assert _pred_count_bounds(hist, band, 4, rows_of) == {"A": (1, 1), "B": (2, 2)}
    # limit 3 -> k=2: B#0, then one slot at rank 1 for A or B
    assert _pred_count_bounds(hist, band, 3, rows_of) == {"A": (0, 1), "B": (1, 2)}
    # multiplicity: one B edge with 2 rows can cover both B rows (depth-2 duplicates)
    multi = [(f"a{i}", "A", 1) for i in range(3)] + [("bb", "B", 2), ("b2", "B", 1)]
    assert _pred_count_bounds(hist, band, 4, {band: multi}.get) == {"A": (1, 1), "B": (1, 2)}
    # pool cut inside the band: undetermined
    assert _pred_count_bounds(hist, band, 4, rows_of, pool_cap=4) is None


def _two_pred_band(n: int = 6) -> _Graph:
    spec = [(f"a{i}", "A", 0.9, 1) for i in range(n)] + [(f"b{i}", "B", 0.9, 1) for i in range(n)]
    return _star(spec)


def test_neighbors_comparator_rejects_ignored_pred_rank():
    g = _two_pred_band()
    s = f"{ENT}/hub"
    a = _aql_neighbors(g, s, limit=4)
    assert sorted(e["predicate"] for e in a["edges"]) == ["A", "A", "B", "B"]
    by_key = {e["_key"]: e for e in g.edges}
    broken = {  # same band, every member a legal neighbor, but pool order without pred_rank
        "edges": [_eview(by_key[k]) for k in ("a0", "a1", "a2", "a3")],
        "nodes": [_vview(g.entities[f"{ENT}/t_a{i}"]) for i in range(4)],
        "fetched": 4,
    }
    with pytest.raises(AssertionError, match="pred_rank"):
        _assert_neighbors_parity(a, broken, 4, _toy_oracle(g, s, 1), "broken")
    legal = {  # limit 3: one rank-1 slot for A or B -- a tie, accepted
        "edges": [_eview(by_key[k]) for k in ("a0", "b0", "b1")],
        "nodes": [_vview(g.entities[f"{ENT}/t_{k}"]) for k in ("a0", "b0", "b1")],
        "fetched": 3,
    }
    _assert_neighbors_parity(_aql_neighbors(g, s, limit=3), legal, 3, _toy_oracle(g, s, 1), "ok")


def test_neighbors_comparator_catches_client_without_pred_rank(monkeypatch):
    g = _two_pred_band(8)
    s = f"{ENT}/hub"
    real = nkc.rank_neighbor_rows

    def no_rank(cands, pool_cap, row_cap):
        ordered = real(cands, pool_cap, pool_cap)  # full pool, ranked
        ordered.sort(key=lambda c: (_tb(c["key"]), _tb(c["vid"])))  # drop pred_rank order
        ordered.sort(key=lambda c: (_ck(c["confidence"]), c["prov"]), reverse=True)
        return ordered[:row_cap]

    monkeypatch.setattr(nkc, "rank_neighbor_rows", no_rank)
    c, _ = _graph_client(g)
    with pytest.raises(AssertionError, match="pred_rank"):
        _assert_neighbors_parity(
            _aql_neighbors(g, s, limit=6), c.neighbors(s, limit=6), 6, _toy_oracle(g, s, 1), "x"
        )


def test_strat_count_bounds_and_overfull_result():
    rows = [("a1", "A", 0.9, "v"), ("a2", "A", 0.9, "v"), ("a3", "A", 0.9, "v")]
    rows += [("b1", "B", 0.5, "v")]
    assert _strat_count_bounds(rows, 1, 1) == (3, {"A": (1, 2), "B": (1, 1)})
    must, may = _strat_bounds(rows, 1, 1)
    assert must == {"b1"} and may == {"a1", "a2", "a3", "b1"}
    g = _star([("a1", "A", 0.9, 0), ("a2", "A", 0.9, 0), ("a3", "A", 0.9, 0), ("b1", "B", 0.5, 0)])
    s = f"{ENT}/hub"
    by_key = {e["_key"]: e for e in g.edges}
    oracle = StratOracle(
        [(e["_key"], e["predicate"], e["confidence"], y) for e, y in _occ(g, s, 2)],
        lambda keys: {k: _eview(by_key[k]) for k in keys},
        lambda ids: {i: _vview(g.entities[i]) for i in ids},
    )
    a = _aql_stratified(g, s, per_predicate=1, overall=1)
    _assert_strat_parity(a, a, 1, 1, oracle, "self")
    keys = ["a1", "a2", "a3", "b1"]  # every "may" edge: passes must/may, too many
    full = {
        "edges": [_eview(by_key[k]) for k in keys],
        "nodes": [_vview(g.entities[f"{ENT}/t_{k}"]) for k in keys],
        "fetched": 4,
    }
    with pytest.raises(AssertionError, match="over-full"):
        _assert_strat_parity(a, full, 1, 1, oracle, "full")
    no_a = {  # passes must/may (no A edge is a must) but by_pred always yields one A edge
        "edges": [_eview(by_key["b1"])],
        "nodes": [_vview(g.entities[f"{ENT}/t_b1"])],
        "fetched": 4,
    }
    with pytest.raises(AssertionError, match="per-predicate count"):
        _assert_strat_parity(a, no_a, 1, 1, oracle, "no A")


# --- dangling-edge adjustments (unit) --------------------------------------------------

PLATFORM = f"{ENT}/product__servicenow_platform"
GHOST = f"{ENT}/feature__table_builder_for_app_engine"


def _dangling_rec(key: str, frm: str, to: str = GHOST, predicate: str = "CONTAINS") -> dict:
    return {
        "id": f"relationships_v3/{key}",
        "from": frm,
        "to": to,
        "predicate": predicate,
        "missing_endpoint": [to],
    }


def test_load_dangling_absent_file_is_empty(tmp_path):
    assert _load_dangling(tmp_path / "dangling_edges.json").edges == []
    f = tmp_path / "dangling_edges.json"
    f.write_text(json.dumps([_dangling_rec("d1", PLATFORM)]))
    assert _load_dangling(f).ids == ["relationships_v3/d1"]


def test_dangling_count_adjustment_explains_exactly_the_incident_count():
    d = Dangling([_dangling_rec("d1", PLATFORM), _dangling_rec("d2", f"{ENT}/product__app_engine")])
    _assert_count(2145, 2146, PLATFORM, d, "count_edges")
    assert d.explained == [
        {
            "entity": PLATFORM,
            "what": "count_edges",
            "arango": 2146,
            "expected_neo4j": 2145,
            "dangling": ["relationships_v3/d1"],
        }
    ]
    with pytest.raises(AssertionError):  # unadjusted value is NOT accepted
        _assert_count(2146, 2146, PLATFORM, d, "count_edges")
    with pytest.raises(AssertionError):  # wrong adjustment count
        _assert_count(2144, 2146, PLATFORM, d, "count_edges")
    # two dangling edges on one entity: exactly 2
    d2 = Dangling([_dangling_rec("d1", PLATFORM), _dangling_rec("d3", PLATFORM, f"{ENT}/gone")])
    _assert_count(98, 100, PLATFORM, d2, "degree")
    with pytest.raises(AssertionError):
        _assert_count(99, 100, PLATFORM, d2, "degree")
    # predicate filter: only matching dangling edges count (case-insensitive like Arango)
    _assert_count(7, 7, PLATFORM, d, "count_edges[preds]", ["USES_TABLE"])
    _assert_count(6, 7, PLATFORM, d, "count_edges[preds]", ["contains"])


def test_dangling_adjustment_never_touches_an_unrelated_entity():
    d = Dangling([_dangling_rec("d1", PLATFORM)])
    with pytest.raises(AssertionError):  # off-by-one with no incident dangling edge
        _assert_count(9, 10, f"{ENT}/table__incident", d, "count_edges")
    assert d.explained == []
    assert d.adjust_degrees({f"{ENT}/x": 5, PLATFORM: 2146}, "deg") == {
        f"{ENT}/x": 5,
        PLATFORM: 2145,
    }


def test_adjust_find_rows():
    d = Dangling([_dangling_rec("d1", PLATFORM)])
    rows = [
        _find_row(id=PLATFORM, name="servicenow platform", degree=2146),
        _find_row(id=f"{ENT}/x", name="servicenow platform x", degree=12),
    ]
    out = _adjust_find(rows, "servicenow platform", d)
    assert [r["degree"] for r in out] == [2145, 12]
    assert len(d.explained) == 1 and d.explained[0]["entity"] == PLATFORM


def _dangling_graph() -> tuple[_Graph, _Graph, Dangling]:
    """hub with four 0.9 USES_TABLE edges and a 1.0 CONTAINS edge to a missing entity
    (as Arango stores it), and the same graph without it (as Neo4j holds it)."""
    g = _star([(f"t{i}", "USES_TABLE", 0.9, 1) for i in range(4)])
    ghost = _edge_doc("dg", "hub", "ghost", predicate="CONTAINS", confidence=1.0)
    g_arango = _Graph(dict(g.entities), [*g.edges, ghost])
    return g_arango, g, Dangling([_dangling_rec("dg", f"{ENT}/hub", f"{ENT}/ghost")])


def _toy_dangling_rows(g: _Graph, start: str, d: Dangling) -> int:
    ids = {i.split("/", 1)[1] for i in d.ids}
    return sum(1 for e, _ in _occ(g, start, 2) if e["_key"] in ids)


def test_neighbors_dangling_row_explained_exactly():
    assert config.kg_collections()["relationships"] == "relationships_v3"
    g_arango, g_neo, d = _dangling_graph()
    s = f"{ENT}/hub"
    raw = _aql_neighbors(g_arango, s, limit=3)
    assert raw["nodes"][0]["id"] is None and raw["edges"][0]["id"] == "dg"  # null vertex row
    c, _ = _graph_client(g_neo)
    got = c.neighbors(s, limit=3)
    with pytest.raises(AssertionError):  # raw Arango result is not what Neo4j can hold
        _assert_neighbors_parity(raw, got, 3, _toy_oracle(g_neo, s, 1), "raw")
    expected = _explained_result(
        raw,
        lambda: _aql_neighbors(g_neo, s, limit=3),
        _toy_dangling_rows(g_arango, s, d),
        d,
        "neighbors hub",
    )
    _assert_neighbors_parity(expected, got, 3, _toy_oracle(g_neo, s, 1), "adjusted")
    (rec,) = d.explained
    assert rec["dangling_rows"] == 1 and rec["fetched"] == [3, 3]
    assert rec["dangling_edges_in_arango_result"] == ["dg"]
    assert rec["null_vertex_in_arango_result"] is True
    assert rec["edges_only_without_dangling"] == ["t2"]


def test_neighbors_unexplained_diff_still_fails():
    g_arango, g_neo, d = _dangling_graph()
    s = f"{ENT}/hub"
    raw = _aql_neighbors(g_arango, s, limit=3)
    # no dangling row in this traversal -> raw is kept, and Neo4j must match it exactly
    kept = _explained_result(raw, lambda: pytest.fail("must not filter"), 0, d, "x")
    assert kept is raw and d.explained == []
    c, _ = _graph_client(g_neo)
    with pytest.raises(AssertionError):
        _assert_neighbors_parity(kept, c.neighbors(s, limit=3), 3, _toy_oracle(g_neo, s, 1), "x")


def test_stratified_dangling_row_explained_exactly():
    assert config.kg_collections()["relationships"] == "relationships_v3"
    g_arango, g_neo, d = _dangling_graph()
    s = f"{ENT}/hub"
    raw = _aql_stratified(g_arango, s)
    assert raw["fetched"] == 5 and None in [n["id"] for n in raw["nodes"]]
    expected = _explained_result(
        raw, lambda: _aql_stratified(g_neo, s), _toy_dangling_rows(g_arango, s, d), d, "strat"
    )
    c, _ = _graph_client(g_neo)
    rows = [(e["_key"], e["predicate"], e["confidence"], y) for e, y in _occ(g_neo, s, 2)]
    by_key = {e["_key"]: e for e in g_neo.edges}
    oracle = StratOracle(
        rows,
        lambda keys: {k: _eview(by_key[k]) for k in keys},
        lambda ids: {i: _vview(g_neo.entities[i]) for i in ids},
    )
    _assert_strat_parity(expected, c.neighbors_stratified(s), 2, 50, oracle, "adjusted")
    assert d.explained[0]["fetched"] == [5, 4]
    with pytest.raises(AssertionError, match="unexpected|fetched"):  # the dangling row
        _assert_strat_parity(raw, c.neighbors_stratified(s), 2, 50, oracle, "raw")


def test_arango_without_filters_dangling_ids_in_the_real_aql():
    from unittest.mock import MagicMock

    a = ArangoKGClient.__new__(ArangoKGClient)
    a._graph = "kg_v3"
    a._db = MagicMock()
    a._db.aql.execute.return_value = iter([])
    d = Dangling([_dangling_rec("dg", PLATFORM)])
    orig = ac.COVERAGE_ONLY_EDGE_FILTER
    with _arango_without(d):
        a.neighbors(PLATFORM, depth=2)
        q1 = a._db.aql.execute.call_args.args[0]
        a._db.aql.execute.return_value = iter([])
        a.neighbors_stratified(PLATFORM)
        q2 = a._db.aql.execute.call_args.args[0]
    assert ac.COVERAGE_ONLY_EDGE_FILTER == orig
    for q in (q1, q2):
        assert 'FILTER e._id NOT IN ["relationships_v3/dg"]' in q
        assert q.index("NOT IN") < q.index("LIMIT")  # before the pool cap: ranks are honest


def _ghost_path_md(degree_m: int = 1500) -> PathModel:
    a, m_, b = (_ent_doc(k) for k in ("a", "m", "b"))
    via_ghost = {
        "vertices": [a, None, b],
        "edges": [
            {"_id": "relationships_v3/dg", "_from": a["_id"], "_to": GHOST},
            {"_id": "relationships_v3/dg2", "_from": b["_id"], "_to": GHOST},
        ],
    }
    via_m = {
        "vertices": [a, m_, b],
        "edges": [
            _edge_doc("am", "a", "m") | {"_id": "relationships_v3/am"},
            _edge_doc("mb", "m", "b") | {"_id": "relationships_v3/mb"},
        ],
    }
    return PathModel([via_ghost, via_m], True, 4, 20, 1000, {m_["_id"]: degree_m})


def test_dangling_path_model_removes_exactly_the_dangling_paths_and_adjusts_degrees():
    d = Dangling(
        [
            _dangling_rec("dg", f"{ENT}/a"),
            _dangling_rec("dg2", f"{ENT}/b"),
            _dangling_rec("x", f"{ENT}/m"),
        ]
    )
    md = _ghost_path_md(1001)
    md_n = _dangling_model(md, d, "a-b")
    assert [len(p["edges"]) for p in md_n.paths] == [2] and md_n.paths[0]["vertices"][1][
        "_key"
    ] == "m"
    assert md_n.degrees == {f"{ENT}/m": 1000}  # m had one dangling edge: 1001 -> 1000
    rec = d.explained[0]
    assert rec["paths_through_dangling_removed"] == 1
    assert rec["dangling"] == ["relationships_v3/dg", "relationships_v3/dg2"]
    # m is no hub on Neo4j's graph (1000 <= ceiling): the path via m is the answer...
    via_m = ArangoKGClient._render_path(md_n.paths[0])
    assert _check_path_result(via_m, md_n) == "path"
    # ...whereas Arango's raw degrees say hub: the raw model forbids that same path
    md_raw_clean = PathModel(md_n.paths, True, 4, 20, 1000, {f"{ENT}/m": 1001})
    with pytest.raises(AssertionError):
        _check_path_result(via_m, md_raw_clean)


def test_dangling_path_model_leaves_unrelated_degrees_alone():
    d = Dangling([_dangling_rec("dg", f"{ENT}/a"), _dangling_rec("dg2", f"{ENT}/b")])
    md_n = _dangling_model(_ghost_path_md(1001), d, "a-b")
    assert md_n.degrees == {f"{ENT}/m": 1001}  # no incident dangling edge -> unchanged
    hub_abstain = {
        "abstained": True,
        "reason": "1 candidate path(s) within 4 hops, none usable: 0 release-mediated "
        "(suppressed), 1 cross an intermediate vertex above degree 1000",
        "hubs": [{"id": f"{ENT}/m", "name": "m", "type": "Table", "degree": 1000}],
        "nodes": [],
        "edges": [],
    }
    with pytest.raises(AssertionError):  # an off-by-one degree not explained by dangling
        _check_path_result(hub_abstain, md_n)
    _check_path_result({**hub_abstain, "hubs": [{**hub_abstain["hubs"][0], "degree": 1001}]}, md_n)


# --- live parity (LIVE PHASE) ------------------------------------------------------------

N_NEIGHBOR_SAMPLE = 300
HUBS = ["entities_v3/role__admin", "entities_v3/table__incident", "entities_v3/feature__now_assist"]
HUB_WARM_BUDGET_S = 2.0

_EDGE_PROJ_AQL = """{
    id: e._key, source: e._from, target: e._to, predicate: e.predicate,
    confidence: e.confidence, extraction_type: e.extraction_type, releases: e.releases,
    source_document: e.source_document, source_quote: SUBSTRING(e.source_quote, 0, 240),
    updated_at: e.updated_at, origins: e.origins, provenance: e.provenance
}"""


def _trav(depth: int, types, exclude=()) -> tuple[str, dict]:
    """Arango's neighbors traversal header + filters (minus ``exclude`` edge ids)."""
    head = f"FOR v, e IN 1..{int(depth)} ANY @start GRAPH @graph\n"
    bind: dict = {"exclude": list(exclude)}
    if types:
        head += "FILTER e.predicate IN @types\n"
        bind["types"] = types
    return head + COVERAGE_ONLY_EDGE_FILTER + "\nFILTER e._id NOT IN @exclude\n", bind


def _dangling_rows(arango, eid: str, depth: int, types, cov: bool, d: Dangling) -> int:
    """Rows of Arango's filtered traversal whose edge is dangling."""
    if not d.edges:
        return 0
    head, extra = _trav(depth, types)
    q = head + "FILTER e._id IN @dangling COLLECT WITH COUNT INTO n RETURN n"
    bind = {"start": eid, "graph": arango._graph, "coverage_only": cov, **extra}
    return int(_aql(arango, q, dangling=d.ids, **bind)[0])


def _arango_neighbors(arango, d: Dangling, eid: str, **kw) -> dict:
    """Arango's neighbors on the graph Neo4j holds (see ``_arango_without``)."""
    raw = arango.neighbors(eid, **kw)
    depth = max(1, min(kw.get("depth", 1), 3))
    rows = _dangling_rows(arango, eid, depth, kw.get("types"), kw.get("coverage_only", False), d)

    def excl():
        with _arango_without(d):
            return arango.neighbors(eid, **kw)

    return _explained_result(raw, excl, rows, d, ("neighbors", eid, kw))


def _arango_strat(arango, d: Dangling, eid: str, **kw) -> dict:
    """Arango's neighbors_stratified on the graph Neo4j holds."""
    raw = arango.neighbors_stratified(eid, **kw)
    rows = 0
    if d.edges:
        q = "FOR v, e IN 1..1 ANY @start GRAPH @graph\n"
        bind = {
            "start": eid,
            "graph": arango._graph,
            "coverage_only": kw.get("coverage_only", False),
        }
        if kw.get("predicates"):
            q += "FILTER UPPER(e.predicate) IN @preds\n"
            bind["preds"] = [p.upper() for p in kw["predicates"]]
        q += COVERAGE_ONLY_EDGE_FILTER
        q += "\nFILTER e._id IN @dangling COLLECT WITH COUNT INTO n RETURN n"
        rows = int(_aql(arango, q, dangling=d.ids, **bind)[0])

    def excl():
        with _arango_without(d):
            return arango.neighbors_stratified(eid, **kw)

    return _explained_result(raw, excl, rows, d, ("neighbors_stratified", eid, kw))


def _expected_edges(arango: ArangoKGClient, keys: list) -> dict:
    coll = config.kg_collections()["relationships"]
    rows = _aql(
        arango,
        f"FOR k IN @keys LET e = DOCUMENT(@coll, k) FILTER e != null RETURN {_EDGE_PROJ_AQL}",
        keys=list(keys),
        coll=coll,
    )
    for r in rows:
        _apply_edge_view(r)
    return {r["id"]: r for r in rows}


def _expected_nodes(arango: ArangoKGClient, ids: list) -> dict:
    rows = _aql(
        arango,
        "FOR i IN @ids LET v = DOCUMENT(i) FILTER v != null RETURN {id: v._id, name: v.name, "
        "type: v.type, releases: v.releases, updated_at: v.updated_at}",
        ids=list(ids),
    )
    return {r["id"]: r for r in rows}


def _live_neighbors_oracle(arango, eid, depth, types, cov, d: Dangling) -> NeighborsOracle:
    head, extra = _trav(depth, types, d.ids)
    bind = {"start": eid, "graph": arango._graph, "coverage_only": cov, **extra}
    coll = config.kg_collections()["relationships"]

    def hist():
        q = head + (
            "COLLECT c = e.confidence, p = LENGTH(e.provenance || []), pred = e.predicate "
            "WITH COUNT INTO n RETURN [c, p, pred, n]"
        )
        return [tuple(r) for r in _aql(arango, q, **bind)]

    def band_rows(band):
        (has_conf, conf), prov = band
        q = head + (
            "FILTER e.confidence == @bc AND LENGTH(e.provenance || []) == @bp "
            "COLLECT k = e._key, pred = e.predicate WITH COUNT INTO n RETURN [k, pred, n]"
        )
        rows = _aql(arango, q, bc=conf if has_conf else None, bp=prov, **bind)
        return [tuple(r) for r in rows]

    def band_of(keys):
        rows = _aql(
            arango,
            "FOR k IN @keys LET e = DOCUMENT(@coll, k) FILTER e != null "
            "RETURN [k, e.confidence, LENGTH(e.provenance || [])]",
            keys=list(keys),
            coll=coll,
        )
        return {k: _band(c, p) for k, c, p in rows}

    def rows_for(keys):
        q = head + "FILTER e._key IN @keys RETURN [e._key, v._id]"
        out: dict = {}
        for k, v in _aql(arango, q, keys=list(keys), **bind):
            out.setdefault(k, set()).add(v)
        return out

    return NeighborsOracle(
        hist,
        band_of,
        band_rows,
        rows_for,
        lambda keys: _expected_edges(arango, keys),
        lambda ids: _expected_nodes(arango, ids),
    )


def _live_strat_oracle(arango, eid, predicates, cov, d: Dangling) -> StratOracle:
    q = "FOR v, e IN 1..1 ANY @start GRAPH @graph\n"
    bind = {"start": eid, "graph": arango._graph, "coverage_only": cov, "exclude": d.ids}
    if predicates:
        q += "FILTER UPPER(e.predicate) IN @preds\n"
        bind["preds"] = [p.upper() for p in predicates]
    q += COVERAGE_ONLY_EDGE_FILTER + "\nFILTER e._id NOT IN @exclude"
    q += "\nRETURN [e._key, e.predicate, e.confidence == null ? 0.5 : e.confidence, v._id]"
    return StratOracle(
        [tuple(r) for r in _aql(arango, q, **bind)],
        lambda keys: _expected_edges(arango, keys),
        lambda ids: _expected_nodes(arango, ids),
    )


@pytest.mark.integration
def test_neighbors_parity(stores, dangling):
    arango, neo = stores
    for eid in _sample_ids(arango, N_NEIGHBOR_SAMPLE):
        for depth in (1, 2):
            for cov in (False, True):
                kw = dict(depth=depth, limit=100, coverage_only=cov)
                _assert_neighbors_parity(
                    _arango_neighbors(arango, dangling, eid, **kw),
                    neo.neighbors(eid, **kw),
                    100,
                    _live_neighbors_oracle(arango, eid, depth, None, cov, dangling),
                    (eid, kw),
                )


@pytest.mark.integration
def test_neighbors_type_filter_parity(stores, dangling):
    arango, neo = stores
    for eid in _sample_ids(arango, 60):
        for depth in (1, 2):
            kw = dict(depth=depth, types=PRED_FILTER, limit=50)
            _assert_neighbors_parity(
                _arango_neighbors(arango, dangling, eid, **kw),
                neo.neighbors(eid, **kw),
                50,
                _live_neighbors_oracle(arango, eid, depth, PRED_FILTER, False, dangling),
                (eid, kw),
            )


@pytest.mark.integration
def test_neighbors_stratified_parity(stores, dangling):
    arango, neo = stores
    configs = [
        dict(),
        dict(per_predicate=3, overall=100),
        dict(predicates=PRED_FILTER),
        dict(predicates=[p.lower() for p in PRED_FILTER], per_predicate=3, overall=100),
    ]
    for eid in _sample_ids(arango, N_NEIGHBOR_SAMPLE):
        for kw in configs:
            for cov in (False, True):
                full = dict(kw, coverage_only=cov)
                _assert_strat_parity(
                    _arango_strat(arango, dangling, eid, **full),
                    neo.neighbors_stratified(eid, **full),
                    full.get("per_predicate", 2),
                    full.get("overall", 50),
                    _live_strat_oracle(arango, eid, full.get("predicates"), cov, dangling),
                    (eid, full),
                )


@pytest.mark.integration
@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize("hub", HUBS)
def test_hub_neighbors_parity(stores, dangling, hub, depth):
    """Hubs (role__admin ~26k edges): equal edge sets and a warm Neo4j call under 2 s."""
    import time

    arango, neo = stores
    if arango.get_entity(hub) is None:
        pytest.skip(f"{hub} not in this dataset")
    for cov in (False, True):
        kw = dict(depth=depth, limit=100, coverage_only=cov)
        neo.neighbors(hub, **kw)  # warm
        t0 = time.perf_counter()
        got = neo.neighbors(hub, **kw)
        elapsed = time.perf_counter() - t0
        _assert_neighbors_parity(
            _arango_neighbors(arango, dangling, hub, **kw),
            got,
            100,
            _live_neighbors_oracle(arango, hub, depth, None, cov, dangling),
            (hub, kw),
        )
        assert elapsed < HUB_WARM_BUDGET_S, (hub, kw, f"{elapsed:.2f}s warm")


@pytest.mark.integration
@pytest.mark.parametrize("hub", HUBS)
def test_hub_neighbors_stratified_parity(stores, dangling, hub):
    arango, neo = stores
    if arango.get_entity(hub) is None:
        pytest.skip(f"{hub} not in this dataset")
    _assert_strat_parity(
        _arango_strat(arango, dangling, hub),
        neo.neighbors_stratified(hub),
        2,
        50,
        _live_strat_oracle(arango, hub, None, False, dangling),
        hub,
    )


def _plan_ops(neo: Neo4jKGClient, query: str, params: dict) -> list[str]:
    """Operator names of the EXPLAIN plan (read only, nothing executes)."""
    with neo._get_driver().session(database=neo.database) as session:
        plan = session.run("EXPLAIN " + query, params).consume().plan
    ops: list[str] = []

    def walk(p):
        ops.append(p["operatorType"].split("@")[0])
        for child in p.get("children", []):
            walk(child)

    walk(plan)
    return ops


@pytest.mark.integration
def test_traversal_query_plans_use_seeks(stores):
    """On the loaded DB every traversal starts from the entity_id index and the detail
    query seeks by elementId -- a relationship scan would be fatal on hubs."""
    _, neo = stores
    base = {
        "start": HUBS[0],
        "types": None,
        "preds": None,
        "coverage_only": False,
        "pool_cap": NEIGHBORS_POOL_CAP,
        "loop_weight": nkc.SELF_LOOP_DEGREE_WEIGHT,
    }
    for q in [*nkc.NEIGHBORS_QUERIES.values(), nkc.STRATIFIED_QUERY]:
        ops = _plan_ops(neo, q, base)
        assert "NodeUniqueIndexSeek" in ops, ops
        assert not any("AllRelationshipsScan" in o or "LabelScan" in o for o in ops), ops
        assert "Top" in ops, ops  # ORDER BY + LIMIT as a bounded heap
    ops = _plan_ops(neo, nkc.DETAIL_QUERY, {"eids": ["4:x:1"], "vids": [HUBS[0]]})
    assert any("ByElementIdSeek" in o for o in ops), ops
    assert "NodeUniqueIndexSeek" in ops, ops
    assert not any("AllRelationshipsScan" in o or "LabelScan" in o for o in ops), ops


@pytest.mark.integration
def test_self_loop_neighbors_parity(stores, dangling):
    """Pins SELF_LOOP_DEGREE_WEIGHT for traversal rows (fetched counts every loop row)."""
    arango, neo = stores
    names = config.kg_collections()
    loops = _aql(
        arango,
        f"FOR r IN {names['relationships']} FILTER r._from == r._to LIMIT 25 RETURN r._from",
    )
    if not loops:
        pytest.skip("dataset has no self-loop edge")
    for eid in loops:
        for depth in (1, 2):
            kw = dict(depth=depth, limit=500)
            _assert_neighbors_parity(
                _arango_neighbors(arango, dangling, eid, **kw),
                neo.neighbors(eid, **kw),
                500,
                _live_neighbors_oracle(arango, eid, depth, None, False, dangling),
                (eid, kw),
            )
        _assert_strat_parity(
            _arango_strat(arango, dangling, eid, per_predicate=10, overall=500),
            neo.neighbors_stratified(eid, per_predicate=10, overall=500),
            10,
            500,
            _live_strat_oracle(arango, eid, None, False, dangling),
            eid,
        )


@pytest.mark.integration
@pytest.mark.parametrize("eid", ["entities_v3/does_not_exist", "no_slash"])
def test_unknown_ids_neighbors_match_arango(stores, eid):
    arango, neo = stores
    assert _outcome(lambda: neo.neighbors(eid, depth=2)) == _outcome(
        lambda: arango.neighbors(eid, depth=2)
    )
    assert _outcome(lambda: neo.neighbors_stratified(eid)) == _outcome(
        lambda: arango.neighbors_stratified(eid)
    )


# --- shortest_path (task 8) ------------------------------------------------------------
#
# What Arango actually does (arango_client.ArangoKGClient.shortest_path):
#   FOR p IN ANY K_SHORTEST_PATHS @from TO @to GRAPH @graph   -- Yen: loopless, ascending
#       FILTER <no edge of p is pdf-legacy-only>               -- coverage_only, BEFORE the cap
#       LIMIT 20                                               -- unbounded depth
# then in Python on those <= 20 FINISHED candidates: drop > max_hops, suppress paths with a
# Release intermediate, return the first whose intermediates are all <= the hub ceiling,
# else abstain. Release/hub are post-filters; only coverage is applied before the cap.
#
# Offline proof: the REAL ArangoKGClient.shortest_path runs on _AqlPathDb (brute-force
# K_SHORTEST_PATHS as the AQL is written: every loopless path, ascending, coverage FILTER,
# LIMIT), and the Neo4j client runs on _CypherPathEmulator (the client's Cypher as written:
# SHORTEST k over trails of 1..max_hops coverage-passing relationships, pre-filtered by the
# loopless predicate). Equal-length order is engine-defined in both stores; the exact
# test gives both the client's deterministic order, the tie test gives each side its own
# random order and proves both results legal with _check_path_result (also used live).


def _path_adj(g: _Graph) -> dict:
    """(edge, other end) incident pairs per vertex; a self-loop once."""
    adj: dict = {v: [] for v in g.entities}
    for e in g.edges:
        a, b = e["_from"], e["_to"]
        if a not in adj or b not in adj:
            continue
        adj[a].append((e, b))
        if a != b:
            adj[b].append((e, a))
    return adj


def _walks(g: _Graph, a: str, b: str, max_len: int, loopless: bool, edge_ok=None) -> list:
    """Every a->b walk of 1..max_len edges as ``{vertices, edges}`` docs.

    Args:
        g: Graph.
        a: Start id.
        b: End id.
        max_len: Edge bound.
        loopless: True: no repeated vertex (K_SHORTEST_PATHS). False: no repeated edge,
            vertices may repeat (a Cypher trail).
        edge_ok: Optional per-edge predicate applied while walking.
    """
    adj = _path_adj(g)
    out: list = []
    if a not in adj or b not in adj:
        return out

    def dfs(v, verts, edges):
        if edges and v == b:
            out.append({"vertices": [g.entities[x] for x in verts], "edges": list(edges)})
        if len(edges) == max_len:
            return
        for e, w in adj[v]:
            if edge_ok is not None and not edge_ok(e):
                continue
            if loopless and w in verts:
                continue
            if not loopless and any(x is e for x in edges):
                continue
            verts.append(w)
            edges.append(e)
            dfs(w, verts, edges)
            verts.pop()
            edges.pop()

    dfs(a, [a], [])
    return out


def _engine_order(docs: list, rnd: Optional[random.Random]) -> list:
    """Ascending length; ties in the client's deterministic order, or shuffled by ``rnd``."""
    if rnd is None:
        return sorted(docs, key=nkc._path_order)
    keyed = [(len(d["edges"]), rnd.random(), i) for i, d in enumerate(docs)]
    return [docs[i] for _, _, i in sorted(keyed)]


def _pdf_legacy_only(e: dict) -> bool:
    """The edge test inside Arango's coverage FILTER (AQL ``o != "pdf-legacy"``)."""
    origins = e.get("origins") or []
    return bool(origins) and not any(o != "pdf-legacy" for o in origins)


class _AqlPathDb:
    """Fake python-arango db answering ``ArangoKGClient.shortest_path``'s two AQL queries."""

    def __init__(self, g: _Graph, rnd: Optional[random.Random] = None, loop_weight: int = 2):
        self.g, self.rnd, self.lw = g, rnd, loop_weight
        self.aql = self
        self.queries: list = []

    def execute(self, query, bind_vars):
        self.queries.append((query, bind_vars))
        if "K_SHORTEST_PATHS @from TO @to GRAPH @graph" in query:
            a, b = bind_vars["from"], bind_vars["to"]
            if a == b:  # pinned live: the trivial path, a null vertex when a is unknown
                docs = [{"vertices": [self.g.entities.get(a)], "edges": []}]
            else:
                docs = _engine_order(
                    _walks(self.g, a, b, len(self.g.entities), loopless=True), self.rnd
                )
            if bind_vars["coverage_only"]:
                docs = [p for p in docs if not any(_pdf_legacy_only(e) for e in p["edges"])]
            return iter(docs[: bind_vars["cap"]])
        if "LENGTH(FOR x IN 1..1 ANY vid GRAPH @graph RETURN 1)" in query:
            return iter(
                [{"id": v, "degree": len(_occ(self.g, v, self.lw))} for v in bind_vars["ids"]]
            )
        raise AssertionError(f"unexpected AQL: {query[:80]}")


def _arango_on(g: _Graph, rnd: Optional[random.Random] = None) -> ArangoKGClient:
    c = ArangoKGClient.__new__(ArangoKGClient)
    c._db = _AqlPathDb(g, rnd)
    c._graph = "servicenow_graph_v3"
    return c


_PATH_QUERY_RE = re.compile(
    r"MATCH \(a:Entity \{id: \$from\}\), \(b:Entity \{id: \$to\}\) "
    r"MATCH SHORTEST (\d+) \(p = \(a\)-\[r WHERE (.+)\]-\{1,(\d+)\}\(b\) WHERE (.+)\) "
    r"RETURN \[n IN nodes\(p\) \| properties\(n\)\] AS vertices, "
    r"\[x IN relationships\(p\) \| properties\(x\)\] AS edges"
)


class _CypherPathEmulator:
    """Answers ``shortest_path``'s Cypher as written.

    ``SHORTEST k (p = (a)-[r WHERE rel_pred]-{1,h}(b) WHERE path_pred)``: k shortest
    among trails whose every relationship satisfies ``rel_pred`` and that satisfy
    ``path_pred`` (a pre-filter: it sits inside the parentheses), equal lengths in
    engine order, rows returned in arbitrary order.
    """

    def __init__(self, g: _Graph, rnd: Optional[random.Random] = None, prefilter: bool = True):
        self.g, self.rnd, self.prefilter = g, rnd, prefilter
        self.path_calls: list = []

    def __call__(self, text, params):
        if text == nkc.PATH_NODE_QUERY:
            doc = self.g.entities.get(params["id"])
            return [{"props": m.entity_to_node(doc)}] if doc else []
        if text == nkc.PATH_DEGREE_QUERY:
            return [
                {"id": v, "degree": len(_occ(self.g, v, params["loop_weight"]))}
                for v in params["ids"]
                if v in self.g.entities
            ]
        mo = _PATH_QUERY_RE.fullmatch(text)
        assert mo, f"unexpected query: {text[:120]}"
        k, rel_pred, hops, path_pred = int(mo[1]), mo[2], int(mo[3]), mo[4]
        assert rel_pred == nkc._coverage("r"), rel_pred
        assert path_pred == nkc._LOOPLESS, path_pred
        self.path_calls.append((k, hops, params))

        def edge_ok(e):
            return not (params["coverage_only"] and _pdf_legacy_only(e))

        trails = _walks(self.g, params["from"], params["to"], hops, False, edge_ok)
        if self.prefilter:
            trails = [
                t for t in trails if len({v["_id"] for v in t["vertices"]}) == len(t["vertices"])
            ]
        chosen = _engine_order(trails, self.rnd)[:k]
        if self.rnd is not None:
            self.rnd.shuffle(chosen)
        else:
            chosen.reverse()  # rows come back in no particular order
        return [
            {
                "vertices": [m.entity_to_node(v) for v in t["vertices"]],
                "edges": [m.edge_to_rel(e) for e in t["edges"]],
            }
            for t in chosen
        ]


def _path_graph(seed: int, n_nodes: int = 8, n_edges: int = 14) -> _Graph:
    rnd = random.Random(10_000 + seed)
    keys = [f"n{i}" for i in range(n_nodes)]
    ents = {
        f"{ENT}/{k}": _ent_doc(k, type=rnd.choice(["Table", "Table", "Role", "Release"]))
        for k in keys
    }
    edges = []
    for i in range(n_edges):
        frm = rnd.choice(keys)
        to = frm if rnd.random() < 0.08 else rnd.choice(keys)
        over: dict = {"predicate": rnd.choice(["USES_TABLE", "PART_OF"])}
        roll = rnd.random()
        if roll < 0.2:
            over["origins"], over["provenance"] = ["pdf-legacy"], _prov(1, "pdf-legacy")
        elif roll < 0.3:
            over["origins"], over["provenance"] = ["pdf-legacy", "markdown"], _prov(2)
        elif roll < 0.4:
            over["origins"], over["provenance"] = [], []
        edge = _edge_doc(f"k{i:03d}", frm, to, **over)
        if 0.4 <= roll < 0.5:  # v2-shaped edge
            edge.pop("origins")
            edge.pop("provenance")
        edges.append(edge)
        if rnd.random() < 0.15:  # parallel edge
            edges.append(_edge_doc(f"p{i:03d}", frm, to, **over))
    return _Graph(ents, edges)


@pytest.fixture
def small_path_caps(monkeypatch):
    """Cap 4 and hub ceiling 4 in BOTH clients, so tiny graphs straddle and hit hubs."""
    import arango_client

    for mod in (arango_client, nkc):
        monkeypatch.setattr(mod, "PATH_CANDIDATE_CAP", 4)
        monkeypatch.setattr(mod, "PATH_HUB_DEGREE_CEILING", 4)
    return 4, 4


def _pairs_for(g: _Graph, seed: int, n: int = 14) -> list:
    rnd = random.Random(seed)
    ids = sorted(g.entities)
    pairs = [tuple(rnd.sample(ids, 2)) for _ in range(n)]
    return pairs + [(ids[0], ids[0]), (f"{ENT}/missing", ids[1]), (ids[2], "no_slash")]


# --- path model / legality checker (offline and live) ----------------------------------

_REASON_RE = re.compile(
    r"(\d+) candidate path\(s\) within (\d+) hops, none usable: (\d+) release-mediated "
    r"\(suppressed\), (\d+) cross an intermediate vertex above degree (\d+)"
)


@dataclass
class PathModel:
    """Arango's candidate stream for one call, as an oracle sees it.

    Attributes:
        paths: ``{vertices, edges}`` docs in stream order (ascending length), coverage
            filter applied; the whole stream or its first N paths.
        complete: True when ``paths`` is the whole stream.
        max_hops: Clamped max_hops of the call.
        cap: PATH_CANDIDATE_CAP.
        ceiling: PATH_HUB_DEGREE_CEILING.
        degrees: Degree of every intermediate of every listed path.
    """

    paths: list
    complete: bool
    max_hops: int
    cap: int
    ceiling: int
    degrees: dict


def _inner(p: dict) -> list:
    return p["vertices"][1:-1]


def _is_release(p: dict) -> bool:
    return any(v.get("type") in PATH_EXCLUDED_INTERMEDIATE_TYPES for v in _inner(p))


def _over(p: dict, md: PathModel) -> list:
    return [v for v in _inner(p) if md.degrees.get(v["_id"], 0) > md.ceiling]


def _usable(p: dict, md: PathModel) -> bool:
    return not _is_release(p) and not _over(p, md)


def _hub_views(paths: list, md: PathModel) -> dict:
    return {
        v["_id"]: {
            "id": v["_id"],
            "name": v.get("name"),
            "type": v.get("type"),
            "degree": md.degrees[v["_id"]],
        }
        for p in paths
        if not _is_release(p)
        for v in _over(p, md)
    }


def _check_hub_order(hubs: list) -> None:
    degs = [h["degree"] for h in hubs]
    assert degs == sorted(degs, reverse=True), f"hubs not highest-degree first: {degs}"


def _check_path_result(res, md: PathModel, validate_unlisted=None, validate_hub=None) -> str:
    """Assert ``res`` is a result Arango's semantics allow for this stream; return its class.

    Candidates are the first ``cap`` paths of length <= max_hops. All paths shorter than
    the cap-th path's length ``lc`` are certainly candidates (``must``); when more paths of
    length ``lc`` exist than slots remain, WHICH of them are candidates is engine order
    (the straddling ``band``), and every outcome some choice produces is legal -- nothing
    else is. Without a straddle the outcome is exact (abstention payload included); the
    returned path may still be any usable path of the minimal usable length.

    Args:
        res: A ``shortest_path`` result.
        md: The stream model.
        validate_unlisted: Live only: ``(res, lc)`` check for a path from a band the
            oracle could not enumerate to its end.
        validate_hub: Live only: check for a reported hub outside the enumerated paths.

    Returns:
        ``none`` | ``path`` | ``abstain`` | ``path-tie`` | ``path-unlisted`` | ``abstain-tie``.
    """
    render = ArangoKGClient._render_path

    def n(p):
        return len(p["edges"])

    def seen_beyond(length):
        return md.complete or any(n(p) > length for p in md.paths)

    within = [p for p in md.paths if n(p) <= md.max_hops]
    if len(within) < md.cap:
        assert seen_beyond(md.max_hops), "oracle stream too short to model this call"
        must, band, slots, closed, lc = within, [], 0, True, None
    else:
        lc = n(within[md.cap - 1])
        must = [p for p in within if n(p) < lc]
        band = [p for p in within if n(p) == lc]
        closed = seen_beyond(lc)
        slots = md.cap - len(must)
        if closed and len(band) == slots:
            must, band, slots = must + band, [], 0
    if not within:
        assert res is None, f"expected None, got {res}"
        return "none"
    assert res is not None, "expected a path or an abstention, got None"
    usable_must = [p for p in must if _usable(p, md)]
    if usable_must:
        best = min(n(p) for p in usable_must)
        assert not res.get("abstained"), f"abstained although a usable path exists: {res}"
        assert res in [render(p) for p in usable_must if n(p) == best], "path not legal"
        return "path"
    if not band:
        assert res.get("abstained") is True, f"expected abstention, got {res}"
        rel = sum(_is_release(p) for p in must)
        surv = len(must) - rel
        assert res["reason"] == (
            f"{len(must)} candidate path(s) within {md.max_hops} hops, none usable: "
            f"{rel} release-mediated (suppressed), {surv} cross an intermediate vertex above "
            f"degree {md.ceiling}"
        ), res["reason"]
        expected = _hub_views(must, md)
        assert sorted(res["hubs"], key=lambda h: h["id"]) == sorted(
            expected.values(), key=lambda h: h["id"]
        ), res["hubs"]
        _check_hub_order(res["hubs"])
        assert res["nodes"] == [] and res["edges"] == []
        return "abstain"
    # Straddling band: `slots` of its paths are candidates, chosen in engine order.
    usable_band = [p for p in band if _usable(p, md)]
    if not res.get("abstained"):
        assert len(res["edges"]) == lc, f"tie path of length {len(res['edges'])} != {lc}"
        if res in [render(p) for p in usable_band]:
            return "path-tie"
        assert not closed and validate_unlisted is not None, "path outside the legal band"
        validate_unlisted(res, lc)
        return "path-unlisted"
    if closed:
        assert len(band) - len(usable_band) >= slots, (
            "abstained although every legal candidate set holds a usable path"
        )
    mo = _REASON_RE.fullmatch(res["reason"])
    assert mo, res["reason"]
    cands, hops, rel, surv, ceil = map(int, mo.groups())
    assert (cands, hops, ceil) == (md.cap, md.max_hops, md.ceiling), res["reason"]
    assert rel + surv == cands, res["reason"]
    must_rel = sum(_is_release(p) for p in must)
    if closed:
        band_rel = sum(_is_release(p) for p in band)
        lo = max(0, slots - (len(band) - band_rel))
        hi = min(slots, band_rel)
    else:
        lo, hi = 0, slots
    assert must_rel + lo <= rel <= must_rel + hi, res["reason"]
    must_hubs, band_hubs = _hub_views(must, md), _hub_views(band, md)
    got = {h["id"]: h for h in res["hubs"]}
    assert set(must_hubs) <= set(got), "a certain candidate's hub is missing"
    for hid, h in got.items():
        known = must_hubs.get(hid) or band_hubs.get(hid)
        if known is not None:
            assert h == known, h
        else:
            assert not closed and validate_hub is not None, f"hub {hid} on no legal candidate"
            validate_hub(h)
    _check_hub_order(res["hubs"])
    return "abstain-tie"


def _offline_model(g: _Graph, a, b, max_hops, coverage_only, cap, ceiling) -> PathModel:
    docs = _arango_on(g)._db.execute(
        "K_SHORTEST_PATHS @from TO @to GRAPH @graph",
        {"from": a, "to": b, "coverage_only": coverage_only, "cap": 10**9},
    )
    paths = list(docs)
    ids = {v["_id"] for p in paths for v in _inner(p)}
    return PathModel(
        paths,
        True,
        max(1, min(max_hops, 6)),
        cap,
        ceiling,
        {v: len(_occ(g, v, 2)) for v in ids},
    )


# --- unit: query text and call mechanics ------------------------------------------------


def test_path_constants_are_imported_from_arango_client():
    import arango_client

    assert nkc.PATH_CANDIDATE_CAP is arango_client.PATH_CANDIDATE_CAP
    assert nkc.PATH_HUB_DEGREE_CEILING is arango_client.PATH_HUB_DEGREE_CEILING
    assert nkc.PATH_EXCLUDED_INTERMEDIATE_TYPES is arango_client.PATH_EXCLUDED_INTERMEDIATE_TYPES


def test_path_query_shape():
    q = nkc.path_query(4, PATH_CANDIDATE_CAP)
    mo = _PATH_QUERY_RE.fullmatch(q)
    assert mo and mo[1] == "20" and mo[3] == "4"
    # coverage is an inline relationship predicate (prunes during the search) ...
    assert mo[2] == nkc._coverage("r")
    # ... the loopless rule is a pre-filter inside the parentheses (not a MATCH-level
    # WHERE, which would filter after selection) ...
    assert q.index(nkc._LOOPLESS) < q.index(") RETURN")
    # ... and neither the Release nor the hub rule is in the search (Arango applies them
    # to the finished candidates).
    assert "degree" not in q and "Release" not in q and "type" not in q


def test_path_query_rejects_non_int_bounds():
    for bad in (0, -1, "4", 4.0, True, None):
        with pytest.raises(ValueError):
            nkc.path_query(bad, 20)
        with pytest.raises(ValueError):
            nkc.path_query(4, bad)


@pytest.mark.parametrize("given,used", [(0, 1), (1, 1), (4, 4), (6, 6), (7, 6), (99, 6), (-3, 1)])
def test_path_max_hops_clamped_like_arango(given, used):
    g = _path_graph(1)
    emu = _CypherPathEmulator(g)
    c, drv = _client(emu)
    ids = sorted(g.entities)
    c.shortest_path(ids[0], ids[1], max_hops=given)
    (k, hops, params) = emu.path_calls[0]
    assert (k, hops) == (PATH_CANDIDATE_CAP, used)
    assert params == {"from": ids[0], "to": ids[1], "coverage_only": False}


@pytest.mark.parametrize(
    "hostile", ["a'}) MATCH (n) DETACH DELETE n //", 'x"]-(b) RETURN 1 //', "SHORTEST 99 {evil}"]
)
def test_path_never_puts_caller_text_in_query(hostile):
    c, drv = _client(lambda t, p: [])
    c.shortest_path(hostile, hostile + "2", coverage_only=True)
    (call,) = drv.calls
    assert hostile not in call["query"]
    assert call["params"]["from"] == hostile and call["params"]["coverage_only"] is True


def _line_graph(types=("Table", "Plugin", "Role"), extra_degree=0) -> _Graph:
    keys = ["a", "m", "b"]
    ents = {f"{ENT}/{k}": _ent_doc(k, type=t) for k, t in zip(keys, types)}
    edges = [_edge_doc("e1", "a", "m"), _edge_doc("e2", "b", "m")]
    edges += [_edge_doc(f"x{i}", "m", f"leaf{i}") for i in range(extra_degree)]
    for i in range(extra_degree):
        ents[f"{ENT}/leaf{i}"] = _ent_doc(f"leaf{i}")
    return _Graph(ents, edges)


def test_path_renders_arango_shape_with_stored_edge_direction():
    g = _line_graph()
    c, _ = _client(_CypherPathEmulator(g))
    out = c.shortest_path(f"{ENT}/a", f"{ENT}/b")
    assert out == _arango_on(g).shortest_path(f"{ENT}/a", f"{ENT}/b")
    assert [n["id"] for n in out["nodes"]] == [f"{ENT}/a", f"{ENT}/m", f"{ENT}/b"]
    assert set(out["nodes"][0]) == {"id", "name", "type", "releases"}
    assert set(out["edges"][0]) == {
        "source",
        "target",
        "predicate",
        "extraction_type",
        "releases",
        "source_document",
        "source_quote",
        "origins",
        "best_provenance",
    }
    # second hop is traversed b<-m but rendered with its stored direction b->m
    assert (out["edges"][1]["source"], out["edges"][1]["target"]) == (f"{ENT}/b", f"{ENT}/m")
    assert len(out["edges"][0]["source_quote"]) == 240
    assert "abstained" not in out


def test_path_degree_query_only_for_survivor_intermediates():
    g = _line_graph(types=("Table", "Release", "Role"))
    emu = _CypherPathEmulator(g)
    c, drv = _client(emu)
    out = c.shortest_path(f"{ENT}/a", f"{ENT}/b")
    assert out["abstained"] and "1 release-mediated" in out["reason"] and out["hubs"] == []
    assert [x["query"] for x in drv.calls if x["query"] == nkc.PATH_DEGREE_QUERY] == []


def test_path_degree_uses_loop_weight_and_formula():
    assert "$loop_weight" in nkc.PATH_DEGREE_QUERY and nkc._DEGREE in nkc.PATH_DEGREE_QUERY
    g = _line_graph()
    c, drv = _client(_CypherPathEmulator(g))
    c.shortest_path(f"{ENT}/a", f"{ENT}/b")
    (dq,) = [x for x in drv.calls if x["query"] == nkc.PATH_DEGREE_QUERY]
    assert dq["params"] == {"ids": [f"{ENT}/m"], "loop_weight": nkc.SELF_LOOP_DEGREE_WEIGHT}


def test_path_hub_intermediate_abstains_but_hub_endpoint_does_not(small_path_caps):
    g = _line_graph(extra_degree=3)  # m: 2 + 3 = 5 > 4
    c, _ = _client(_CypherPathEmulator(g))
    out = c.shortest_path(f"{ENT}/a", f"{ENT}/b")
    assert out == _arango_on(g).shortest_path(f"{ENT}/a", f"{ENT}/b")
    assert out["abstained"] and out["hubs"] == [
        {"id": f"{ENT}/m", "name": "m", "type": "Plugin", "degree": 5}
    ]
    assert "1 cross an intermediate vertex above degree 4" in out["reason"]
    ok = c.shortest_path(f"{ENT}/m", f"{ENT}/b")  # the hub as endpoint
    assert "abstained" not in ok and ok["nodes"][0]["id"] == f"{ENT}/m"


def test_path_release_endpoint_is_allowed():
    g = _line_graph(types=("Table", "Plugin", "Release"))
    c, _ = _client(_CypherPathEmulator(g))
    out = c.shortest_path(f"{ENT}/a", f"{ENT}/b")
    assert out["nodes"][-1]["type"] == "Release" and "abstained" not in out


def test_path_self_loop_on_hub_counts_twice_toward_ceiling(small_path_caps):
    g = _line_graph(extra_degree=1)  # m: 3 incident non-loop edges
    g.edges.append(_edge_doc("loop", "m", "m"))  # +2 under Arango's 1..1 ANY
    c, _ = _client(_CypherPathEmulator(g))
    out = c.shortest_path(f"{ENT}/a", f"{ENT}/b")
    assert out == _arango_on(g).shortest_path(f"{ENT}/a", f"{ENT}/b")
    assert out["abstained"] and out["hubs"][0]["degree"] == 5


def test_path_same_endpoint_is_zero_edge_path_and_unknown_is_none():
    g = _line_graph()
    c, drv = _client(_CypherPathEmulator(g))
    a = f"{ENT}/a"
    assert c.shortest_path(a, a) == {
        "nodes": [{"id": a, "name": "a", "type": "Table", "releases": ["zurich"]}],
        "edges": [],
    }
    assert c.shortest_path(a, a) == _arango_on(g).shortest_path(a, a)
    assert c.shortest_path(f"{ENT}/nope", f"{ENT}/nope") is None
    assert c.shortest_path(f"{ENT}/nope", a) is None
    assert c.shortest_path(a, "no_slash") is None
    assert all(
        x["query"] in (nkc.PATH_NODE_QUERY,) or _PATH_QUERY_RE.fullmatch(x["query"])
        for x in drv.calls
    )


def test_path_same_unknown_id_crashes_arango_but_is_none_in_neo4j():
    """Pinned live: Arango yields ``{vertices: [null]}`` and its client raises TypeError."""
    g = _line_graph()
    nope = f"{ENT}/nope"
    with pytest.raises(TypeError):
        _arango_on(g).shortest_path(nope, nope)
    c, _ = _client(_CypherPathEmulator(g))
    assert c.shortest_path(nope, nope) is None


def test_path_beyond_max_hops_is_none():
    g = _line_graph()
    c, _ = _client(_CypherPathEmulator(g))
    assert c.shortest_path(f"{ENT}/a", f"{ENT}/b", max_hops=1) is None


def test_path_coverage_only_drops_path_with_one_pdf_legacy_edge():
    g = _line_graph()
    g.edges[1].update(origins=["pdf-legacy"], provenance=_prov(1, "pdf-legacy"))
    g.edges.append(_edge_doc("alt1", "a", "z"))
    g.edges.append(_edge_doc("alt2", "z", "y"))
    g.edges.append(_edge_doc("alt3", "y", "b", origins=[], provenance=[]))
    g.entities[f"{ENT}/z"] = _ent_doc("z")
    g.entities[f"{ENT}/y"] = _ent_doc("y")
    c, _ = _client(_CypherPathEmulator(g))
    a, b = f"{ENT}/a", f"{ENT}/b"
    assert len(c.shortest_path(a, b)["edges"]) == 2
    cov = c.shortest_path(a, b, coverage_only=True)
    assert [n["id"] for n in cov["nodes"]] == [a, f"{ENT}/z", f"{ENT}/y", b]
    assert cov == _arango_on(g).shortest_path(a, b, coverage_only=True)


def test_path_parallel_edges_are_distinct_candidates(small_path_caps):
    """Every a-m edge, in either stored direction, is its own candidate (pinned live:
    Arango's ANY K_SHORTEST_PATHS gave 4 one-hop paths for 2 edges each way)."""
    g = _line_graph(extra_degree=3)
    g.edges.append(_edge_doc("e1bis", "a", "m"))
    g.edges.append(_edge_doc("e1rev", "m", "a"))
    c, _ = _client(_CypherPathEmulator(g))
    out = c.shortest_path(f"{ENT}/a", f"{ENT}/b")
    assert out["reason"].startswith("3 candidate path(s)")
    assert out == _arango_on(g).shortest_path(f"{ENT}/a", f"{ENT}/b")


def test_loopless_prefilter_is_load_bearing():
    """Without the loopless pre-filter, trails through a self-loop or a parallel
    back-edge take candidate slots and the Neo4j answer diverges from Arango's."""
    import arango_client

    found = 0
    for seed in range(60):
        g = _path_graph(seed)
        for a, b in _pairs_for(g, seed)[:-3]:
            with pytest.MonkeyPatch.context() as mp:
                for mod in (arango_client, nkc):
                    mp.setattr(mod, "PATH_CANDIDATE_CAP", 2)
                    mp.setattr(mod, "PATH_HUB_DEGREE_CEILING", 4)
                want = _arango_on(g).shortest_path(a, b, 4)
                c, _ = _client(_CypherPathEmulator(g, prefilter=False))
                if c.shortest_path(a, b, 4) != want:
                    found += 1
    assert found > 0


def test_path_rows_are_sorted_by_length_then_ids():
    g = _path_graph(3)
    emu = _CypherPathEmulator(g)  # returns rows reversed
    c, _ = _client(emu)
    for a, b in _pairs_for(g, 3)[:-3]:
        assert c.shortest_path(a, b) == _arango_on(g).shortest_path(a, b)


# --- offline equivalence against the real Arango client ---------------------------------


@pytest.mark.parametrize("seed", range(80))
def test_shortest_path_matches_real_arango_client_on_random_graphs(seed, small_path_caps):
    g = _path_graph(seed)
    arango = _arango_on(g)
    neo, _ = _client(_CypherPathEmulator(g))
    for a, b in _pairs_for(g, seed):
        for hops in (1, 2, 3, 4, 6):
            for cov in (False, True):
                want = arango.shortest_path(a, b, hops, cov)
                assert neo.shortest_path(a, b, hops, cov) == want, (seed, a, b, hops, cov)


@pytest.mark.parametrize("seed", range(80))
def test_shortest_path_legal_under_independent_tie_orders(seed, small_path_caps):
    cap, ceiling = small_path_caps
    g = _path_graph(seed)
    arango = _arango_on(g, random.Random(2 * seed))
    neo, _ = _client(_CypherPathEmulator(g, random.Random(2 * seed + 1)))
    for a, b in _pairs_for(g, seed):
        for hops in (2, 4):
            for cov in (False, True):
                md = _offline_model(g, a, b, hops, cov, cap, ceiling)
                _check_path_result(arango.shortest_path(a, b, hops, cov), md)
                _check_path_result(neo.shortest_path(a, b, hops, cov), md)


def test_random_path_graphs_exercise_every_outcome_class(small_path_caps):
    cap, ceiling = small_path_caps
    seen: dict = {}
    for seed in range(80):
        g = _path_graph(seed)
        neo, _ = _client(_CypherPathEmulator(g, random.Random(seed)))
        for a, b in _pairs_for(g, seed):
            for cov in (False, True):
                md = _offline_model(g, a, b, 4, cov, cap, ceiling)
                res = neo.shortest_path(a, b, 4, cov)
                cls = _check_path_result(res, md)
                if cls == "abstain":
                    cls += "-release" if "0 release" not in res["reason"] else "-hub"
                seen[cls] = seen.get(cls, 0) + 1
    for cls in ("none", "path", "abstain-hub", "abstain-release", "path-tie", "abstain-tie"):
        assert seen.get(cls, 0) > 0, seen


# --- checker non-vacuity -----------------------------------------------------------------


def _fan(n_mid: int, hub_mids=(), release_mids=()) -> _Graph:
    """a - m_i - b for i < n_mid; hub mids get 4 extra leaves (degree 6 > 4)."""
    ents = {f"{ENT}/{k}": _ent_doc(k) for k in ("a", "b")}
    edges = []
    for i in range(n_mid):
        k = f"m{i}"
        ents[f"{ENT}/{k}"] = _ent_doc(k, type="Release" if i in release_mids else "Plugin")
        edges += [_edge_doc(f"a{i}", "a", k), _edge_doc(f"b{i}", k, "b")]
        if i in hub_mids:
            for j in range(4):
                ents[f"{ENT}/l{i}{j}"] = _ent_doc(f"l{i}{j}")
                edges.append(_edge_doc(f"l{i}{j}", k, f"l{i}{j}"))
    return _Graph(ents, edges)


def _fan_model(g, cap=2, complete=True, drop_tail=0):
    md = _offline_model(g, f"{ENT}/a", f"{ENT}/b", 4, False, cap, 4)
    if drop_tail:
        md.paths = md.paths[:-drop_tail]
        md.complete = complete
    return md


def _abstain(cands, rel, surv, hubs, hops=4, ceiling=4):
    return {
        "nodes": [],
        "edges": [],
        "abstained": True,
        "reason": (
            f"{cands} candidate path(s) within {hops} hops, none usable: {rel} "
            f"release-mediated (suppressed), {surv} cross an intermediate vertex above "
            f"degree {ceiling}"
        ),
        "hubs": hubs,
    }


def _hub(i):
    return {"id": f"{ENT}/m{i}", "name": f"m{i}", "type": "Plugin", "degree": 6}


def _render_mid(g, i):
    md = _fan_model(g, cap=99)
    (p,) = [p for p in md.paths if p["vertices"][1]["_id"] == f"{ENT}/m{i}"]
    return ArangoKGClient._render_path(p)


def test_checker_straddle_accepts_both_legal_outcomes_only():
    g = _fan(3, hub_mids=(0, 1))  # band of 3 at length 2, cap 2: {m0,m1} -> abstain
    md = _fan_model(g)
    assert _check_path_result(_render_mid(g, 2), md) == "path-tie"
    assert _check_path_result(_abstain(2, 0, 2, [_hub(0), _hub(1)]), md) == "abstain-tie"
    bad = [
        _render_mid(g, 0),  # through a hub
        _abstain(3, 0, 3, [_hub(0), _hub(1)]),  # claims 3 candidates under cap 2
        _abstain(2, 0, 2, [_hub(0), {**_hub(1), "degree": 7}]),  # wrong degree
        _abstain(2, 0, 2, [_hub(0), {**_hub(2), "degree": 6}]),  # m2 is no hub
        _abstain(2, 0, 2, [_hub(1), _hub(0) | {"degree": 9}]),  # wrong degree / order
        None,
    ]
    for res in bad:
        with pytest.raises(AssertionError):
            _check_path_result(res, md)


def test_checker_rejects_abstention_when_every_choice_holds_a_usable_path():
    g = _fan(3, hub_mids=(0,))  # only one dirty band path, 2 slots -> must find a path
    md = _fan_model(g)
    with pytest.raises(AssertionError, match="every legal candidate set"):
        _check_path_result(_abstain(2, 0, 2, [_hub(0)]), md)
    assert _check_path_result(_render_mid(g, 1), md) == "path-tie"


def test_checker_exact_without_straddle():
    g = _fan(2, hub_mids=(0,), release_mids=(1,))  # 2 paths, cap 4: exact abstention
    md = _fan_model(g, cap=4)
    assert _check_path_result(_abstain(2, 1, 1, [_hub(0)]), md) == "abstain"
    for res in (
        _abstain(2, 0, 2, [_hub(0)]),
        _abstain(2, 1, 1, []),
        _render_mid(g, 1),
        None,
    ):
        with pytest.raises(AssertionError):
            _check_path_result(res, md)


def test_checker_requires_minimal_usable_length_but_allows_ties_there():
    g = _fan(2)
    g.edges.append(_edge_doc("long1", "a", "z"))
    g.edges.append(_edge_doc("long2", "z", "w"))
    g.edges.append(_edge_doc("long3", "w", "b"))
    g.entities[f"{ENT}/z"], g.entities[f"{ENT}/w"] = _ent_doc("z"), _ent_doc("w")
    md = _fan_model(g, cap=4)
    assert _check_path_result(_render_mid(g, 0), md) == "path"
    assert _check_path_result(_render_mid(g, 1), md) == "path"
    long_path = [p for p in md.paths if len(p["edges"]) == 3][0]
    with pytest.raises(AssertionError):
        _check_path_result(ArangoKGClient._render_path(long_path), md)


def test_checker_unclosed_band_defers_to_live_validators():
    g = _fan(4, hub_mids=(0, 1))
    md = _fan_model(g, complete=False, drop_tail=1)  # band not seen to its end
    seen = []
    res = _render_mid(g, 3)  # the dropped (unlisted) path
    assert _check_path_result(res, md, validate_unlisted=lambda r, lc: seen.append(lc)) in (
        "path-tie",
        "path-unlisted",
    )
    with pytest.raises(AssertionError):
        _check_path_result({**res, "edges": res["edges"][:1]}, md)
    with pytest.raises(AssertionError):  # no validator: an unlisted hub cannot pass
        _check_path_result(_abstain(2, 0, 2, [_hub(0), {**_hub(3), "degree": 6}]), md)


def test_check_path_result_applies_to_unknown_and_same_ids():
    g = _line_graph()
    md = _offline_model(g, f"{ENT}/a", f"{ENT}/a", 4, False, 20, 1000)
    assert _check_path_result(_arango_on(g).shortest_path(f"{ENT}/a", f"{ENT}/a"), md) == "path"
    md = _offline_model(g, f"{ENT}/x", f"{ENT}/a", 4, False, 20, 1000)
    assert _check_path_result(None, md) == "none"


# --- integration (live phase) -------------------------------------------------------------

PATH_ORACLE_CAP = 60  # stream length the oracle enumerates (> PATH_CANDIDATE_CAP)
PATH_RANDOM_PAIRS = 100
PATH_LATENCY_BUDGET_S = 0.5

PATH_ORACLE_AQL = """
FOR p IN ANY K_SHORTEST_PATHS @from TO @to GRAPH @graph
    FILTER !@coverage_only OR LENGTH(
        FOR e IN p.edges
            FILTER LENGTH(e.origins || []) > 0
                AND LENGTH(FOR o IN (e.origins || []) FILTER o != "pdf-legacy" RETURN 1) == 0
            RETURN 1
    ) == 0
    LIMIT @n
    RETURN {vertices: p.vertices, edges: p.edges}
"""


# Server-side limits on EVERY Arango query the path tests issue (oracle and the client's
# own shortest_path / _degrees). An unbounded `ANY K_SHORTEST_PATHS ... FILTER <coverage>
# LIMIT n` keeps enumerating ever-longer paths when few pass the filter: on 2026-11-29 one
# such call OOM-killed the 12g battery Arango in ~46 s. maxRuntime is kept well below that
# growth (~12 GB / 46 s) and memoryLimit at 2 GB, so neither can threaten the container.
PATH_ARANGO_LIMITS = {"max_runtime": 15.0, "memory_limit": 2 * 1024**3}


class _LimitedAql:
    """``db.aql`` proxy adding ``PATH_ARANGO_LIMITS`` to every ``execute``."""

    def __init__(self, aql):
        self._aql = aql

    def execute(self, query, **kw):
        return self._aql.execute(query, **{**PATH_ARANGO_LIMITS, **kw})

    def __getattr__(self, name):
        return getattr(self._aql, name)


class _LimitedDb:
    """``StandardDatabase`` proxy whose ``aql`` is a :class:`_LimitedAql`."""

    def __init__(self, db):
        self._db = db
        self.aql = _LimitedAql(db.aql)

    def __getattr__(self, name):
        return getattr(self._db, name)


@pytest.fixture
def path_stores(stores):
    """``stores`` with every Arango query bounded by ``PATH_ARANGO_LIMITS``."""
    arango, neo = stores
    raw = arango._db
    arango._db = _LimitedDb(raw)
    try:
        yield arango, neo
    finally:
        arango._db = raw


def _arango_limit_hit(exc: BaseException) -> Optional[str]:
    """Which server-side limit killed an Arango query, or None for any other failure.

    ArangoDB reports memoryLimit as error 32 ("resource limit exceeded") and maxRuntime
    as error 1500 ("query killed"); ``ArangoKGClient`` wraps both in ``ArangoError``.
    """
    seen: Optional[BaseException] = exc
    while seen is not None:
        code = getattr(seen, "error_code", None)
        text = str(seen).lower()
        if code == 32 or "resource limit exceeded" in text:
            return "memoryLimit"
        if code == 1500 or "query killed" in text:
            return "maxRuntime"
        seen = seen.__cause__
    return None


def _dangling_model(md: PathModel, d: Dangling, label) -> PathModel:
    """The stream Neo4j's graph produces: Arango's stream minus every path that uses a
    dangling edge or a missing vertex (K_SHORTEST_PATHS on the graph without those
    edges yields exactly the remaining paths, in the same order), with each listed
    degree minus exactly its incident dangling edges. Adjustments are recorded."""
    kept = [p for p in md.paths if not d.touches(p)]
    if len(kept) != len(md.paths):
        d.explained.append(
            {
                "call": repr(label),
                "paths_through_dangling_removed": len(md.paths) - len(kept),
                "dangling": sorted(
                    e["_id"]
                    for p in md.paths
                    for e in p["edges"]
                    if e is not None and e.get("_id") in set(d.ids)
                ),
            }
        )
    degrees = d.adjust_degrees(md.degrees, f"path degree {label!r}")
    return PathModel(kept, md.complete, md.max_hops, md.cap, md.ceiling, degrees)


def _live_path_model(arango: ArangoKGClient, a, b, max_hops, coverage_only) -> PathModel:
    paths = _aql(
        arango,
        PATH_ORACLE_AQL,
        **{
            "from": a,
            "to": b,
            "graph": arango._graph,
            "n": PATH_ORACLE_CAP,
            "coverage_only": coverage_only,
        },
    )
    ids = sorted({v["_id"] for p in paths for v in _inner(p) if v is not None})
    return PathModel(
        paths,
        len(paths) < PATH_ORACLE_CAP,
        max(1, min(max_hops, 6)),
        PATH_CANDIDATE_CAP,
        PATH_HUB_DEGREE_CEILING,
        arango._degrees(ids),
    )


def _live_validators(arango: ArangoKGClient, coverage_only: bool, d: Optional[Dangling] = None):
    """Checks for a tie path / hub the oracle's stream did not reach (band unclosed).

    With ``d`` (the Neo4j side) degrees are dangling-adjusted and dangling edges are no
    legal path edge; without it they are Arango's raw values.
    """
    rels = config.kg_collections()["relationships"]
    skip_ids = set(d.ids) if d else set()

    def degrees(ids):
        raw = arango._degrees(ids)
        return d.adjust_degrees(raw, "path validator degree") if d else raw

    def validate_unlisted(res, lc):
        ids = [nd["id"] for nd in res["nodes"]]
        assert len(ids) == lc + 1 == len(set(ids)), "not a loopless path of the band length"
        docs = _aql(arango, "FOR i IN @ids RETURN DOCUMENT(i)", ids=ids)
        assert [
            ArangoKGClient._render_path({"vertices": [d], "edges": []})["nodes"][0] for d in docs
        ] == res["nodes"]
        assert not any(d.get("type") in PATH_EXCLUDED_INTERMEDIATE_TYPES for d in docs[1:-1])
        degs = degrees(ids[1:-1])
        assert all(degs.get(i, 0) <= PATH_HUB_DEGREE_CEILING for i in ids[1:-1])
        for i, edge in enumerate(res["edges"]):
            assert {edge["source"], edge["target"]} == {ids[i], ids[i + 1]}
            cands = _aql(
                arango,
                f"FOR r IN {rels} FILTER r._from == @s AND r._to == @t RETURN r",
                s=edge["source"],
                t=edge["target"],
            )
            views = [
                ArangoKGClient._render_path({"vertices": [], "edges": [r]})["edges"][0]
                for r in cands
                if not (coverage_only and _pdf_legacy_only(r)) and r["_id"] not in skip_ids
            ]
            assert edge in views, f"edge {i} matches no Arango edge"

    def validate_hub(h):
        assert degrees([h["id"]]).get(h["id"]) == h["degree"] > PATH_HUB_DEGREE_CEILING
        doc = arango.get_entity(h["id"])
        assert doc and (doc.get("name"), doc.get("type")) == (h["name"], h["type"])

    return validate_unlisted, validate_hub


def _assert_path_parity(arango, neo, a, b, max_hops=4, coverage_only=False, d=None) -> tuple:
    """Both stores legal for their stream; equal outright when nothing is tied.

    Arango is checked against its own stream and degrees; Neo4j against the same stream
    without dangling-edge paths and with dangling-adjusted degrees (``_dangling_model``).
    When the two models differ the outright-equality checks are replaced by those exact
    per-side checks, and the difference is recorded in ``d.explained``.
    """
    d = d or Dangling([])
    md = _live_path_model(arango, a, b, max_hops, coverage_only)
    md_n = _dangling_model(md, d, ("shortest_path", a, b, max_hops, coverage_only))
    gn = neo.shortest_path(a, b, max_hops, coverage_only)
    cn = _check_path_result(gn, md_n, *_live_validators(arango, coverage_only, d))
    if any(d.touches(p) for p in md.paths):
        # Arango's stream runs over a missing (null) vertex: its own client is outside the
        # graph Neo4j holds (it may even fail rendering the null vertex). Recorded above.
        return "arango-dangling-stream", cn, gn
    ga = arango.shortest_path(a, b, max_hops, coverage_only)
    ca = _check_path_result(ga, md, *_live_validators(arango, coverage_only))
    if md_n != md:
        return ca, cn, gn
    if ca == cn and ca in ("none", "abstain"):
        assert gn == ga, (a, b)
    if "path" in ca and "path" in cn:
        assert len(gn["edges"]) == len(ga["edges"]), (a, b)
    return ca, cn, gn


def _path_pairs(arango: ArangoKGClient) -> tuple[list, list]:
    """(extrinsic ontology pairs present in this dataset, 100 seeded random pairs)."""
    ents = config.kg_collections()["entities"]
    pool = json.loads((Path(__file__).parent / "ontology" / "extrinsic-pairs.json").read_text())
    ext = [
        (f"{ents}/{p['from_id'].split('/', 1)[1]}", f"{ents}/{p['to_id'].split('/', 1)[1]}")
        for p in pool["pairs"]
        if p["duplicate_of"] is None
    ]
    flat = sorted({i for pr in ext for i in pr})
    present = set(_aql(arango, "FOR i IN @ids FILTER DOCUMENT(i) != null RETURN i", ids=flat))
    ext = [pr for pr in ext if pr[0] in present and pr[1] in present]
    ids = _sample_ids(arango)  # seeded sample incl. the 20 highest-degree vertices
    rnd = random.Random(1498)
    return ext, [tuple(rnd.sample(ids, 2)) for _ in range(PATH_RANDOM_PAIRS)]


@pytest.mark.integration
def test_path_parity(path_stores, dangling):
    arango, neo = path_stores
    ext, rand = _path_pairs(arango)
    print(f"path parity: {len(ext)} extrinsic pairs present, {len(rand)} random pairs")
    assert len(ext) + len(rand) >= PATH_RANDOM_PAIRS
    tally: dict = {}
    for a, b in ext + rand:
        ca, cn, _ = _assert_path_parity(arango, neo, a, b, d=dangling)
        tally[(ca, cn)] = tally.get((ca, cn), 0) + 1
    for a, b in rand[:20]:
        for hops in (2, 6):
            _assert_path_parity(arango, neo, a, b, max_hops=hops, d=dangling)
    print(f"path parity classes (arango, neo4j): {tally}")


@pytest.mark.integration
def test_path_never_routes_through_hub_or_release(path_stores, dangling):
    arango, neo = path_stores
    ext, rand = _path_pairs(arango)
    hub_endpoint_paths = 0
    for a, b in ext + rand:
        res = neo.shortest_path(a, b)
        if not res or res.get("abstained"):
            continue
        ids = [nd["id"] for nd in res["nodes"]]
        assert not any(nd["type"] in PATH_EXCLUDED_INTERMEDIATE_TYPES for nd in res["nodes"][1:-1])
        degs = dangling.adjust_degrees(arango._degrees(ids), "path hub check")
        assert all(degs[i] <= PATH_HUB_DEGREE_CEILING for i in ids[1:-1]), (a, b, degs)
        hub_endpoint_paths += any(degs[i] > PATH_HUB_DEGREE_CEILING for i in (ids[0], ids[-1]))
    print(f"paths with a hub endpoint: {hub_endpoint_paths}")
    assert hub_endpoint_paths > 0, "no hub-endpoint path exercised"


_LIMIT = object()  # sentinel: Arango hit a server-side limit (None is a real answer)


def _classify(res) -> str:
    if res is None:
        return "none"
    return "abstain" if res.get("abstained") else f"path{len(res['edges'])}"


# --- bounded Arango reference (for pairs whose unbounded K_SHORTEST_PATHS hits a limit) ---
#
# Arango's shortest_path keeps the first PATH_CANDIDATE_CAP paths of its ascending,
# coverage-filtered stream and then drops those longer than max_hops. Because the stream
# is ascending, that is exactly "the first PATH_CANDIDATE_CAP coverage-passing loopless
# paths of length <= max_hops" -- so the stream can be rebuilt one depth at a time
# (L = 1..max_hops), every query bounded, never enumerating beyond max_hops.
#
# Per depth: `K_PATHS L..L` (loopless; one path per edge, either direction -- pinned on
# the 360_view/metric_definition pair: 4 paths for 2+2 edges). K_PATHS cannot prune on
# coverage, so near hubs it hits memoryLimit (live: 4 of 13 limit-hit pairs). From that
# depth on, a meet-in-the-middle fallback: exact-depth half-paths from each endpoint by a
# DFS traversal (uniqueVertices "path") that PRUNEs coverage-failing edges (no subquery
# is allowed in PRUNE, hence `ALL ==`), always growing the side with the smaller
# frontier, joined in Python on the meeting vertex and kept when loopless. An empty
# frontier ends the stream (no longer path can exist). Full documents are fetched only
# for the kept paths. If the fallback also hits a limit the pair is unverifiable.
# The fallback skips missing (null) vertices; a path through one is dangling-only and is
# outside the graph Neo4j holds (`_dangling_model`).

_PDF_ONLY = 'LENGTH({e}.origins || []) > 0 AND {e}.origins ALL == "pdf-legacy"'
PATH_BOUNDED_KPATHS_AQL = (
    "FOR p IN @depth..@depth ANY K_PATHS @from TO @to GRAPH @graph "
    "FILTER !@coverage_only OR p.edges[* FILTER "
    + _PDF_ONLY.format(e="CURRENT")
    + "] == [] LIMIT @n RETURN {vertices: p.vertices, edges: p.edges}"
)
PATH_BOUNDED_HALF_AQL = (
    "FOR v, e, p IN @depth..@depth ANY @start GRAPH @graph "
    "PRUNE v == null OR (@coverage_only AND "
    + _PDF_ONLY.format(e="e")
    + ') OPTIONS {uniqueVertices: "path", order: "dfs"} '
    "FILTER v != null AND (!@coverage_only OR p.edges[* FILTER "
    + _PDF_ONLY.format(e="CURRENT")
    + "] == []) RETURN {v: p.vertices[*]._id, e: p.edges[*]._id}"
)
PATH_BOUNDED_DOCS_AQL = (
    "FOR x IN @paths RETURN {vertices: (FOR i IN x.v RETURN DOCUMENT(i)), "
    "edges: (FOR i IN x.e RETURN DOCUMENT(i))}"
)


class _Unverifiable(Exception):
    """Both bounded formulations hit a server-side limit at some depth."""

    def __init__(self, depth: int, hits: list, seconds: float):
        super().__init__(f"depth {depth}: {hits}")
        self.depth, self.hits, self.seconds = depth, hits, seconds


class _MeetInMiddle:
    """Exact-depth loopless a->b paths by joining half-paths grown from both ends."""

    def __init__(self, run, a, b, coverage_only):
        self.run, self.cov = run, coverage_only
        self.side = {"a": [{"v": [a], "e": []}], "b": [{"v": [b], "e": []}]}
        self.start = {"a": a, "b": b}
        self.k = {"a": 0, "b": 0}

    def _grow(self, depth: int) -> None:
        name = "a" if len(self.side["a"]) <= len(self.side["b"]) else "b"
        if self.k[name] + self.k[other(name)] >= depth:
            return
        self.k[name] += 1
        bind = {"depth": self.k[name], "start": self.start[name], "coverage_only": self.cov}
        self.side[name] = self.run(PATH_BOUNDED_HALF_AQL, bind)

    def paths(self, depth: int, n: int) -> list:
        """Up to ``n`` loopless paths of exactly ``depth`` edges, as ``{v, e}`` id lists."""
        while self.k["a"] + self.k["b"] < depth:
            self._grow(depth)
            if not self.side["a"] or not self.side["b"]:
                return []
        by_end: dict = {}
        for h in self.side["b"]:
            by_end.setdefault(h["v"][-1], []).append(h)
        out = []
        for f in self.side["a"]:
            for h in by_end.get(f["v"][-1], []):
                vs = f["v"] + h["v"][::-1][1:]
                if len(set(vs)) == len(vs):
                    out.append({"v": vs, "e": f["e"] + h["e"][::-1]})
                    if len(out) >= n:
                        return out
        return out

    def exhausted(self) -> bool:
        return not self.side["a"] or not self.side["b"]


def other(name: str) -> str:
    return "b" if name == "a" else "a"


def _bounded_stream(run, a, b, max_hops, coverage_only):
    """Rebuild Arango's capped stream up to ``max_hops`` one depth at a time.

    Args:
        run: ``(query, bind_vars) -> rows``; raises on a server-side limit.
        a: From id.
        b: To id.
        max_hops: Clamped hop bound.
        coverage_only: Coverage filter flag.

    Returns:
        ``(paths, complete, log)``: ``{vertices, edges}`` docs ascending by length,
        oriented a -> b; ``complete`` when every path of every listed length (and,
        below the cap, every length up to max_hops) is listed; ``log`` of
        ``(depth, method, rows, seconds)``.

    Raises:
        _Unverifiable: When the fallback also hits a limit.
    """
    want = PATH_ORACLE_CAP + 1
    paths: list = []
    log: list = []
    mitm: Optional[_MeetInMiddle] = None
    t0 = time.perf_counter()
    for depth in range(1, max_hops + 1):
        rows = None
        hits = []
        if mitm is None:
            bind = {"depth": depth, "coverage_only": coverage_only, "n": want, "from": a, "to": b}
            try:
                t = time.perf_counter()
                rows = run(PATH_BOUNDED_KPATHS_AQL, bind)
                log.append((depth, "k_paths", len(rows), round(time.perf_counter() - t, 3)))
            except Exception as exc:  # noqa: BLE001 -- only limit hits are tolerated
                hit = _arango_limit_hit(exc)
                if hit is None:
                    raise
                hits.append(("k_paths", hit))
                mitm = _MeetInMiddle(run, a, b, coverage_only)
        if rows is None:
            try:
                t = time.perf_counter()
                ids = mitm.paths(depth, want)
                rows = run(PATH_BOUNDED_DOCS_AQL, {"paths": ids}) if ids else []
                log.append((depth, "meet_in_middle", len(rows), round(time.perf_counter() - t, 3)))
            except Exception as exc:  # noqa: BLE001
                hit = _arango_limit_hit(exc)
                if hit is None:
                    raise
                hits.append(("meet_in_middle", hit))
                raise _Unverifiable(depth, hits, time.perf_counter() - t0) from exc
        if len(rows) >= want:  # this depth's band continues past what was fetched
            return paths + rows[:PATH_ORACLE_CAP], False, log
        paths += rows
        if len(paths) >= PATH_CANDIDATE_CAP:  # longer paths can never be candidates
            return paths, True, log
        if mitm is not None and mitm.exhausted():  # an empty frontier: no longer path
            return paths, True, log
    return paths, True, log


def _bounded_model(arango, a, b, max_hops, coverage_only) -> tuple:
    """(PathModel, log) from the bounded stream, every query under PATH_ARANGO_LIMITS."""
    max_hops = max(1, min(max_hops, 6))

    def run(query, bind):
        extra = {"graph": arango._graph} if "@graph" in query else {}
        return _aql(arango, query, **bind, **extra)

    paths, complete, log = _bounded_stream(run, a, b, max_hops, coverage_only)
    ids = sorted({v["_id"] for p in paths for v in _inner(p) if v is not None})
    md = PathModel(
        paths, complete, max_hops, PATH_CANDIDATE_CAP, PATH_HUB_DEGREE_CEILING, arango._degrees(ids)
    )
    return md, log


class _StreamDb:
    """Serves a given stream as the K_SHORTEST_PATHS answer; forwards other AQL."""

    def __init__(self, real, paths):
        self._real, self._paths = real, paths
        self.aql = self

    def execute(self, query, bind_vars=None, **kw):
        if "K_SHORTEST_PATHS @from TO @to GRAPH @graph" in query:
            return iter(self._paths[: bind_vars["cap"]])
        return self._real.aql.execute(query, bind_vars=bind_vars, **kw)


def _client_on_stream(arango: ArangoKGClient, paths: list) -> ArangoKGClient:
    """The REAL ArangoKGClient.shortest_path post-processing over a supplied stream."""
    import copy

    ref = copy.copy(arango)
    ref._db = _StreamDb(arango._db, paths)
    return ref


def _assert_bounded_parity(arango, neo, a, b, max_hops, coverage_only, d) -> tuple:
    """Like ``_assert_path_parity`` but on the bounded stream (tie-aware, both stores).

    Raises:
        _Unverifiable: When the bounded reference also hits a limit.
    """
    md, log = _bounded_model(arango, a, b, max_hops, coverage_only)
    md_n = _dangling_model(md, d, ("bounded shortest_path", a, b, max_hops, coverage_only))
    gn = neo.shortest_path(a, b, max_hops, coverage_only)
    cn = _check_path_result(gn, md_n, *_live_validators(arango, coverage_only, d))
    if any(d.touches(p) for p in md.paths):
        return "arango-dangling-stream", cn, gn, log
    ga = _client_on_stream(arango, md.paths).shortest_path(a, b, max_hops, coverage_only)
    ca = _check_path_result(ga, md, *_live_validators(arango, coverage_only))
    if md_n == md:
        if ca == cn and ca in ("none", "abstain"):
            assert gn == ga, (a, b)
        if "path" in ca and "path" in cn:
            assert len(gn["edges"]) == len(ga["edges"]), (a, b)
    return ca, cn, gn, log


PATH_MAX_UNVERIFIABLE = 2  # limit-hit pairs the bounded reference may also fail on


@pytest.mark.integration
def test_path_coverage_only_filters_pdf_legacy(path_stores, dangling):
    """coverage_only parity on the endpoints of pdf-legacy-only edges, timing both stores.

    The unbounded reference (Arango's own K_SHORTEST_PATHS) hitting a server-side limit
    is an ARANGO-SIDE latency finding, listed with the limit and both stores' times.
    Such a pair is then verified against the BOUNDED reference (``_bounded_model``,
    same limits) with the same tie-aware checker; if that also hits a limit the pair is
    UNVERIFIABLE (never "valid"), and more than ``PATH_MAX_UNVERIFIABLE`` fails the test.
    """
    from arango.exceptions import ArangoServerError

    arango, neo = path_stores
    rels = config.kg_collections()["relationships"]
    pairs = _aql(
        arango,
        f"FOR r IN {rels} FILTER r._from != r._to AND LENGTH(r.origins || []) > 0 "
        "AND LENGTH(FOR o IN r.origins FILTER o != 'pdf-legacy' RETURN 1) == 0 "
        "FILTER DOCUMENT(r._from) != null AND DOCUMENT(r._to) != null "
        "SORT r._key LIMIT 30 RETURN [r._from, r._to]",
    )
    if not pairs:
        pytest.skip("dataset has no pdf-legacy-only edge")
    rows, limit_hits, unverifiable, changed, answered = [], [], [], 0, 0
    for a, b in pairs:
        results = {}
        for cov in (False, True):
            t0 = time.perf_counter()
            try:
                _, _, gn = _assert_path_parity(arango, neo, a, b, coverage_only=cov, d=dangling)
                t_pair = time.perf_counter() - t0
                t1 = time.perf_counter()
                neo.shortest_path(a, b, 4, cov)  # warm Neo4j-only timing
                t_neo = time.perf_counter() - t1
                t2 = time.perf_counter()
                arango.shortest_path(a, b, 4, cov)  # warm Arango-only timing
                t_ar = time.perf_counter() - t2
                status = f"ok({t_pair:.1f}s incl. oracle)"
            except (ArangoError, ArangoServerError) as exc:  # client-wrapped or raw oracle
                hit = _arango_limit_hit(exc)
                if hit is None:
                    raise
                t_ar = time.perf_counter() - t0
                t1 = time.perf_counter()
                gn = neo.shortest_path(a, b, 4, cov)  # Neo4jKGError (timeout) fails the test
                t_neo = time.perf_counter() - t1
                entry = {
                    "pair": [a, b],
                    "coverage_only": cov,
                    "arango_limit": hit,
                    "arango_s": round(t_ar, 2),
                    "neo4j_s": round(t_neo, 3),
                    "neo4j_result": _classify(gn),
                }
                t3 = time.perf_counter()
                try:
                    cb, cn, _, log = _assert_bounded_parity(arango, neo, a, b, 4, cov, dangling)
                    entry |= {
                        "bounded_reference": "verified",
                        "bounded_classes": [cb, cn],
                        "bounded_s": round(time.perf_counter() - t3, 2),
                        "bounded_log": log,
                    }
                    status = f"LIMIT:{hit} -> bounded verified"
                except _Unverifiable as un:
                    entry |= {
                        "bounded_reference": "UNVERIFIABLE",
                        "bounded_hits": un.hits,
                        "bounded_depth": un.depth,
                        "bounded_s": round(un.seconds, 2),
                    }
                    unverifiable.append(entry)
                    status = f"LIMIT:{hit} -> UNVERIFIABLE"
                    results[cov] = _LIMIT
                limit_hits.append(entry)
            for e in (gn or {}).get("edges", []) if cov else []:
                origins = e.get("origins") or []
                assert not origins or any(o != "pdf-legacy" for o in origins), (a, b, e)
            results.setdefault(cov, gn)
            rows.append((a, b, cov, status, t_ar, _classify(gn), t_neo))
        if _LIMIT not in results.values():
            answered += 1
            changed += results[False] != results[True]
    print("coverage pairs: arango_s / neo4j_s per call")
    for a, b, cov, status, t_ar, cls, t_neo in rows:
        print(f"  cov={cov!s:5} arango={t_ar:7.3f}s [{status}] neo4j={t_neo:7.3f}s {cls} {a} {b}")
    print(f"ARANGO-SIDE LIMIT HITS ({len(limit_hits)}): {json.dumps(limit_hits, indent=1)}")
    print(f"UNVERIFIABLE ({len(unverifiable)} of {len(limit_hits)} limit hits)")
    assert len(unverifiable) <= PATH_MAX_UNVERIFIABLE, unverifiable
    assert answered >= 10, f"only {answered} pairs verified in both modes"
    assert changed > 0, "coverage_only never changed a verified result"


def _hub_adjacent_pairs(arango: ArangoKGClient, n: int = 10) -> list:
    """(u, v) neighbours of each of the top-``n`` hubs with NO direct u-v edge.

    The 2-hop u-hub-v path is then among the shortest, so the hub sits on a
    shortest candidate and the hub rule has to fire (or a hub-free 2-hop
    alternative wins). Dangling edges yield ``v == null`` and are skipped.
    """
    names = config.kg_collections()
    hubs = _aql(
        arango,
        f"FOR r IN {names['relationships']} COLLECT v = r._from WITH COUNT INTO c "
        "SORT c DESC LIMIT @n RETURN v",
        n=n,
    )
    pairs = []
    for h in hubs:
        nb = _aql(
            arango,
            "FOR v IN 1..1 ANY @h GRAPH @g FILTER v != null AND v._id != @h "
            "COLLECT id = v._id SORT id LIMIT 40 RETURN id",
            h=h,
            g=arango._graph,
        )
        pair = next(
            (
                (u, w)
                for i, u in enumerate(nb)
                for w in nb[i + 1 :]
                if not _aql(
                    arango,
                    f"FOR r IN {names['relationships']} FILTER (r._from == @u AND r._to == @w) "
                    "OR (r._from == @w AND r._to == @u) LIMIT 1 RETURN 1",
                    u=u,
                    w=w,
                )
            ),
            None,
        )
        if pair is not None:
            pairs.append(pair)
    return pairs


@pytest.mark.integration
def test_path_latency_hub_adjacent(path_stores, dangling):
    arango, neo = path_stores
    pairs = _hub_adjacent_pairs(arango)
    assert len(pairs) >= 5, pairs
    timings = []
    for a, b in pairs:
        _assert_path_parity(arango, neo, a, b, d=dangling)  # also warms the pair
        t0 = time.perf_counter()
        res = neo.shortest_path(a, b)
        t_neo = time.perf_counter() - t0
        t1 = time.perf_counter()
        arango.shortest_path(a, b)
        t_ar = time.perf_counter() - t1
        timings.append((t_neo, a, b))
        print(f"  warm neo4j={t_neo:.3f}s arango={t_ar:.3f}s {_classify(res)} {a} {b}")
    slow = [t for t in timings if t[0] >= PATH_LATENCY_BUDGET_S]
    assert not slow, f"warm hub-adjacent kg_path over {PATH_LATENCY_BUDGET_S}s: {slow}"


@pytest.mark.integration
def test_path_parallel_edges_are_distinct_paths_in_arango(path_stores, dangling):
    """Arango's ANY K_SHORTEST_PATHS yields one path per edge between a pair, whichever
    its stored direction (pinned live: feature__360_view/feature__metric_definition has
    2 edges each way and 4 one-hop paths). Neo4j's SHORTEST k over an undirected
    relationship pattern must select the same one-hop candidate set."""
    arango, neo = path_stores
    rels = config.kg_collections()["relationships"]
    # One full scan of the edge collection (bounded memory, no traversal): it gets a
    # longer maxRuntime than PATH_ARANGO_LIMITS' 15 s, memoryLimit unchanged.
    groups = list(
        arango._db.aql.execute(
            f"FOR r IN {rels} FILTER r._from != r._to "
            "LET k = r._from < r._to ? [r._from, r._to] : [r._to, r._from] "
            "COLLECT pair = k INTO g = r._key "
            "FILTER LENGTH(g) > 1 SORT pair LIMIT 20 RETURN {f: pair[0], t: pair[1], keys: g}",
            max_runtime=120.0,
        )
    )
    present = set(
        _aql(
            arango,
            "FOR i IN @ids FILTER DOCUMENT(i) != null RETURN i",
            ids=sorted({i for grp in groups for i in (grp["f"], grp["t"])}),
        )
    )
    groups = [g for g in groups if g["f"] in present and g["t"] in present][:10]
    if not groups:
        pytest.skip("dataset has no parallel edges")
    for grp in groups:
        paths = _aql(
            arango,
            PATH_ORACLE_AQL,
            **{
                "from": grp["f"],
                "to": grp["t"],
                "graph": arango._graph,
                "n": 50,
                "coverage_only": False,
            },
        )
        one_hop = sorted(p["edges"][0]["_key"] for p in paths if len(p["edges"]) == 1)
        assert one_hop == sorted(grp["keys"]), (grp, one_hop)
        rows = neo._run(
            nkc.path_query(1, 50),
            {"from": grp["f"], "to": grp["t"], "coverage_only": False},
            "test",
        )
        neo_one_hop = sorted(r["edges"][0]["key"] for r in rows)
        assert neo_one_hop == one_hop, (grp, neo_one_hop)
        _assert_path_parity(arango, neo, grp["f"], grp["t"], d=dangling)


@pytest.mark.integration
def test_path_unknown_and_same_ids_match_arango(path_stores):
    """Unknown/malformed endpoints: both None. Same existing id: the zero-edge path.

    KNOWN ARANGO BUG (pinned): for the same UNKNOWN id on both ends, K_SHORTEST_PATHS
    yields the trivial path ``{vertices: [null], edges: []}`` and
    ``ArangoKGClient._render_path`` raises ``TypeError`` (not ArangoError) on the null
    vertex. Neo4j returns None, the documented "no candidate" answer. If Arango stops
    crashing, the outcomes must be equal again.
    """
    arango, neo = path_stores
    known = _sample_ids(arango, 30)[-1]
    ents = config.kg_collections()["entities"]
    missing = f"{ents}/does_not_exist"
    for a, b in [(missing, known), (known, missing), ("no_slash", known), (known, known)]:
        assert _outcome(lambda: neo.shortest_path(a, b)) == _outcome(
            lambda: arango.shortest_path(a, b)
        ), (a, b)
    assert neo.shortest_path(known, known)["edges"] == []
    assert neo.shortest_path(missing, missing) is None
    try:
        got = ("ok", arango.shortest_path(missing, missing))
    except TypeError:
        got = ("crash", "TypeError")
    print(f"arango shortest_path(unknown, same unknown) -> {got}")
    assert got in (("crash", "TypeError"), ("ok", None)), got


def _plan_operators(plan) -> list:
    out = [plan["operatorType"]]
    for child in plan.get("children", []):
        out += _plan_operators(child)
    return out


@pytest.mark.integration
def test_path_query_plan_uses_stateful_shortest_path(path_stores):
    """The selector must plan as StatefulShortestPath(Into), not an expand-all + filter."""
    arango, neo = path_stores
    a, b = _hub_adjacent_pairs(arango, 1)[0]
    with neo._get_driver().session(database=neo.database) as s:
        summary = s.run(
            "EXPLAIN " + nkc.path_query(4, PATH_CANDIDATE_CAP),
            {"from": a, "to": b, "coverage_only": True},
        ).consume()
    ops = _plan_operators(summary.plan)
    print(f"path plan operators: {ops}")
    assert any(o.startswith("StatefulShortestPath") for o in ops), ops


# --- unit: bounded Arango access for the live path tests ----------------------------------


def test_limited_db_adds_server_side_limits_to_every_aql_execute():
    from unittest.mock import MagicMock

    raw = MagicMock()
    db = _LimitedDb(raw)
    db.aql.execute("RETURN 1", bind_vars={"x": 1})
    raw.aql.execute.assert_called_once_with(
        "RETURN 1", bind_vars={"x": 1}, max_runtime=15.0, memory_limit=2 * 1024**3
    )
    # the real client's queries go through it too
    a = ArangoKGClient.__new__(ArangoKGClient)
    a._db, a._graph = db, "g"
    raw.aql.execute.return_value = iter([])
    assert a.shortest_path(f"{ENT}/a", f"{ENT}/b", coverage_only=True) is None
    assert raw.aql.execute.call_args.kwargs["max_runtime"] == 15.0
    assert PATH_ARANGO_LIMITS["memory_limit"] <= 2 * 1024**3


def test_arango_limit_hit_classifies_wrapped_errors():
    class _E(Exception):
        def __init__(self, code, msg):
            super().__init__(msg)
            self.error_code = code

    def wrapped(inner):
        try:
            raise ArangoError(f"shortest_path failed: {inner}") from inner
        except ArangoError as exc:
            return exc

    assert _arango_limit_hit(wrapped(_E(32, "resource limit exceeded"))) == "memoryLimit"
    assert _arango_limit_hit(wrapped(_E(1500, "query killed"))) == "maxRuntime"
    assert _arango_limit_hit(wrapped(_E(1501, "invalid start vertex"))) is None
    assert _arango_limit_hit(ArangoError("other")) is None


# --- unit: bounded reference for limit-hit pairs ------------------------------------------


class _LimitErr(Exception):
    error_code = 32


def _fake_bounded_run(g: _Graph, fail=(), calls=None):
    """Answers the bounded AQL on ``g``; ``fail`` = {(method, depth)} hit a limit.

    method: ``k_paths`` (full paths of exactly depth), ``half`` (half-paths of exactly
    depth from ``start``, coverage-pruned), ``docs`` (documents for id paths; depth 0).
    """
    by_id = {e["_id"]: e for e in g.edges}

    def run(query, bind):
        if query == PATH_BOUNDED_DOCS_AQL:
            method, depth = "docs", 0
        elif query == PATH_BOUNDED_HALF_AQL:
            method, depth = "half", bind["depth"]
        else:
            assert query == PATH_BOUNDED_KPATHS_AQL
            method, depth = "k_paths", bind["depth"]
        if calls is not None:
            calls.append((method, depth))
        if (method, depth) in fail:
            raise _LimitErr("query would use more memory than allowed")
        if method == "docs":
            return [
                {"vertices": [g.entities[v] for v in x["v"]], "edges": [by_id[e] for e in x["e"]]}
                for x in bind["paths"]
            ]

        def ok(e):
            return not (bind["coverage_only"] and _pdf_legacy_only(e))

        if method == "half":
            out: list = []
            adj = _path_adj(g)

            def dfs(v, vs, es):
                if len(es) == depth:
                    out.append({"v": list(vs), "e": [e["_id"] for e in es]})
                    return
                for e, w in adj[v]:
                    if ok(e) and w not in vs:
                        dfs(w, vs + [w], es + [e])

            if bind["start"] in adj:
                dfs(bind["start"], [bind["start"]], [])
            return out
        docs = [
            p
            for p in _walks(g, bind["from"], bind["to"], depth, loopless=True, edge_ok=ok)
            if len(p["edges"]) == depth
        ]
        return docs[: bind["n"]]

    return run


def _key(p):
    return (tuple(v["_id"] for v in p["vertices"]), tuple(e["_key"] for e in p["edges"]))


def test_bounded_query_texts_bound_depth_and_prune_without_subquery():
    assert "@depth..@depth ANY K_PATHS @from TO @to" in PATH_BOUNDED_KPATHS_AQL
    assert "@depth..@depth ANY @start" in PATH_BOUNDED_HALF_AQL
    prune = PATH_BOUNDED_HALF_AQL.split("PRUNE", 1)[1].split("OPTIONS", 1)[0]
    assert "FOR " not in prune  # Arango rejects subqueries in PRUNE
    assert 'uniqueVertices: "path"' in PATH_BOUNDED_HALF_AQL
    assert "LIMIT @n" in PATH_BOUNDED_KPATHS_AQL
    for q in (PATH_BOUNDED_KPATHS_AQL, PATH_BOUNDED_HALF_AQL):
        assert "@coverage_only" in q


@pytest.mark.parametrize("seed", range(40))
def test_bounded_stream_is_the_capped_stream_up_to_max_hops(seed):
    g = _path_graph(seed)
    for a, b in _pairs_for(g, seed)[:-3]:
        for hops in (2, 4):
            for cov in (False, True):
                full = _offline_model(g, a, b, hops, cov, PATH_CANDIDATE_CAP, 1000)
                want = sorted(_key(p) for p in full.paths if len(p["edges"]) <= hops)
                for fail in ((), {("k_paths", 1)}, {("k_paths", 2), ("k_paths", 3)}):
                    paths, complete, log = _bounded_stream(
                        _fake_bounded_run(g, fail), a, b, hops, cov
                    )
                    assert complete
                    lens = [len(p["edges"]) for p in paths]
                    assert lens == sorted(lens)
                    assert all(p["vertices"][0]["_id"] == a for p in paths)
                    assert all(p["vertices"][-1]["_id"] == b for p in paths)
                    # once >= cap paths are listed, deeper lengths can never be candidates
                    stop = max(lens, default=hops) if len(paths) >= PATH_CANDIDATE_CAP else hops
                    expect = [k for k in want if len(k[1]) <= stop]
                    assert sorted(_key(p) for p in paths) == expect, (seed, a, b, hops, cov, fail)
                    if fail:
                        assert any(m == "meet_in_middle" for _, m, _, _ in log) or not paths


@pytest.mark.parametrize("seed", range(40))
def test_real_client_on_bounded_stream_is_legal_and_matches_arango(seed, small_path_caps):
    cap, ceiling = small_path_caps
    g = _path_graph(seed)
    arango = _arango_on(g)
    for a, b in _pairs_for(g, seed)[:-3]:
        for cov in (False, True):
            paths, complete, _ = _bounded_stream(_fake_bounded_run(g), a, b, 4, cov)
            md = PathModel(
                paths,
                complete,
                4,
                cap,
                ceiling,
                {v["_id"]: len(_occ(g, v["_id"], 2)) for p in paths for v in _inner(p)},
            )
            ref = _client_on_stream(arango, sorted(paths, key=nkc._path_order))
            got = ref.shortest_path(a, b, 4, cov)
            _check_path_result(got, md)
            # same deterministic order as the full stream -> identical to the real client
            assert got == arango.shortest_path(a, b, 4, cov), (seed, a, b, cov)


def test_bounded_stream_truncates_an_unclosed_band(monkeypatch):
    import sys

    monkeypatch.setattr(sys.modules[__name__], "PATH_ORACLE_CAP", 2)
    g = _fan(5)
    paths, complete, log = _bounded_stream(_fake_bounded_run(g), f"{ENT}/a", f"{ENT}/b", 4, False)
    assert len(paths) == 2 and not complete and log[-1][0] == 2


def test_bounded_stream_unverifiable_when_both_formulations_hit_a_limit():
    g = _fan(2)
    calls: list = []
    run = _fake_bounded_run(g, {("k_paths", 2), ("half", 1)}, calls)
    with pytest.raises(_Unverifiable) as ei:
        _bounded_stream(run, f"{ENT}/a", f"{ENT}/b", 4, False)
    assert ei.value.depth == 2 and [m for m, _ in ei.value.hits] == ["k_paths", "meet_in_middle"]
    assert calls == [("k_paths", 1), ("k_paths", 2), ("half", 1)]


def test_meet_in_middle_stops_on_an_empty_frontier():
    """An endpoint with no coverage-passing edge ends the stream after one half query."""
    g = _line_graph()
    for e in g.edges:
        if e["_from"] == f"{ENT}/a":
            e.update(origins=["pdf-legacy"], provenance=_prov(1, "pdf-legacy"))
    calls: list = []
    run = _fake_bounded_run(g, {("k_paths", 1)}, calls)
    paths, complete, _ = _bounded_stream(run, f"{ENT}/a", f"{ENT}/b", 4, True)
    assert paths == [] and complete
    assert calls == [("k_paths", 1), ("half", 1)]
    with pytest.raises(ValueError):  # a non-limit failure is never swallowed

        def boom(query, bind):
            raise ValueError("bad AQL")

        _bounded_stream(boom, f"{ENT}/a", f"{ENT}/b", 4, False)


def test_neo4j_none_fails_when_bounded_reference_has_a_usable_path():
    """A wrong 'none' (or an unjustified abstention) on a limit-hit pair is caught."""
    g = _line_graph()
    a, b = f"{ENT}/a", f"{ENT}/b"
    paths, complete, _ = _bounded_stream(_fake_bounded_run(g), a, b, 4, True)
    md = PathModel(paths, complete, 4, PATH_CANDIDATE_CAP, PATH_HUB_DEGREE_CEILING, {f"{ENT}/m": 2})
    with pytest.raises(AssertionError, match="expected a path or an abstention"):
        _check_path_result(None, md)
    with pytest.raises(AssertionError, match="abstained although a usable path exists"):
        _check_path_result(_abstain(1, 0, 1, []), md)
    neo, _ = _client(_CypherPathEmulator(g))
    assert _check_path_result(neo.shortest_path(a, b, 4, True), md) == "path"
