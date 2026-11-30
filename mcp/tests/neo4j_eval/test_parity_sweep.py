"""Unit tests for the tool-level parity sweep (stub tool callers; no live stores)."""

from __future__ import annotations

import json

import pytest
from tests.neo4j_eval import parity_sweep as ps
from tests.neo4j_eval.safety import UnsafeEndpointError

A, N = ps.STORES
DANGLING = {"38a2af83-ee23-5c15-aa99-7f4be8ded973", "58af23eb-f9e3-5680-8843-4274f0fb37e5"}
MANIFEST = {"qdrant_collection": "technology", "arango_database": "knowledge_graph"}
TEST_ENV = {"ARANGO_ROOT_PASSWORD": "battery-pw", "NEO4J_PASSWORD": "neo-pw"}

QUERIES = [
    {
        "name": "q1",
        "query": "What is Discovery?",
        "entity_hints": ["Discovery", "CMDB"],
        "top_k": 3,
        "edge_budget": 20,
        "predicates": None,
    },
    {
        "name": "id_q",
        "query": "What is the pm_project table used for?",
        "entity_hints": None,
        "top_k": 5,
        "edge_budget": 20,
        "predicates": None,
    },
]


def _chunks(ids, text="chunk body"):
    return [{"id": i, "score": 0.9, "text": text} for i in ids]


def _enrich(chunk_ids=("c1", "c2", "c3"), edges=("e1", "e2"), tier="ok", quote="pm_project here"):
    return {
        "vector_chunks": _chunks(chunk_ids, quote),
        "kg_matches": [{"edges": [{"id": e, "source_quote": quote} for e in edges]}],
        "errors": {},
        "grounding": {"tier": tier, "reasons": []},
    }


def _store_results(**over):
    """Complete outcome map for a store; ``over`` replaces individual call results."""
    out = {
        "schema": {"entity_types": ["Product"], "predicates": ["CONTAINS", "USES"]},
        "find::Discovery": {
            "entities": [{"id": "entities_v3/d"}, {"id": "entities_v3/d2"}],
            "count": 2,
        },
        "find::CMDB": {"entities": [{"id": "entities_v3/c"}], "count": 1},
        "get::entities_v3/c": {"entity": {"id": "entities_v3/c", "name": "CMDB"}},
        "get::entities_v3/d": {"entity": {"id": "entities_v3/d", "name": "Discovery"}},
        "neighbors::entities_v3/c": {
            "nodes": [],
            "edges": [{"id": "n1"}, {"id": "n2"}],
            "truncation": {"truncated": False},
        },
        "neighbors::entities_v3/d": {
            "nodes": [],
            "edges": [{"id": "n3"}],
            "truncation": {"truncated": False},
        },
        "path::entities_v3/d->entities_v3/c": {"nodes": [], "edges": [], "no_path": True},
    }
    for q in QUERIES:
        out[f"enrich::{q['name']}"] = _enrich()
        out[f"vector::{q['name']}"] = {"results": _chunks(["c1", "c2", "c3"]), "count": 3}
    out.update(over)
    return {k: {"ok": v} for k, v in out.items()}


def _runner(arango=None, neo=None, raises=None):
    res = {A: arango or _store_results(), N: neo or _store_results()}

    def run(store, plan):
        if raises and store == raises[0]:
            raise raises[1]
        return {c["key"]: res[store][c["key"]] for c in plan if c["key"] in res[store]}

    return run


def test_identical_outputs_pass():
    rep = ps.run_sweep(QUERIES, _runner(), DANGLING)
    assert rep["status"] == "PASS", rep["queries"] + rep["kg_checks"]
    assert rep["unexplained"] == []
    assert all(q["enrich_chunk_jaccard"] == 1.0 for q in rep["queries"])


def test_jaccard_090_fails_and_names_the_query():
    ids = [f"c{i}" for i in range(19)]
    a = _store_results(**{"enrich::q1": _enrich(ids)})
    # 18 shared of 19 vs 19 (one swapped out, one in) -> |inter|=18, |union|=20 -> 0.90
    n = _store_results(**{"enrich::q1": _enrich(ids[:18] + ["other"])})
    rep = ps.run_sweep(QUERIES, _runner(a, n), DANGLING)
    assert rep["status"] == "FAIL"
    bad = [q for q in rep["queries"] if q["verdict"] == "FAIL"]
    assert [q["name"] for q in bad] == ["q1"]
    assert bad[0]["enrich_chunk_jaccard"] == pytest.approx(0.9)
    assert "enrich_chunk_jaccard" in bad[0]["reasons"][0]


def test_grounding_tier_difference_fails():
    n = _store_results(**{"enrich::q1": _enrich(tier="weak")})
    rep = ps.run_sweep(QUERIES, _runner(neo=n), DANGLING)
    assert rep["status"] == "FAIL"
    q1 = next(q for q in rep["queries"] if q["name"] == "q1")
    assert q1["grounding"] == {A: "ok", N: "weak"}
    assert any("grounding tier" in r for r in q1["reasons"])


def test_identifier_miss_on_neo4j_fails():
    n = _store_results(**{"enrich::id_q": _enrich(quote="nothing relevant")})
    rep = ps.run_sweep(QUERIES, _runner(neo=n), DANGLING)
    q = next(q for q in rep["queries"] if q["name"] == "id_q")
    assert q["verdict"] == "FAIL"
    assert q["identifier"] == {"tokens": ["pm_project"], A: True, N: False}
    assert rep["status"] == "FAIL"


def test_dangling_edge_diff_is_explained_not_a_failure():
    a = _store_results(
        **{"enrich::q1": _enrich(edges=("e1", "38a2af83-ee23-5c15-aa99-7f4be8ded973"))}
    )
    n = _store_results(**{"enrich::q1": _enrich(edges=("e1",))})
    rep = ps.run_sweep(QUERIES, _runner(a, n), DANGLING)
    assert rep["status"] == "PASS"
    assert rep["explained_dangling_source_edge"] == [
        {"where": "q1", "ids": ["38a2af83-ee23-5c15-aa99-7f4be8ded973"]}
    ]
    assert rep["unexplained"] == []


def test_other_edge_diff_alongside_dangling_stays_unexplained():
    a = _store_results(
        **{"enrich::q1": _enrich(edges=("e1", "e9", "58af23eb-f9e3-5680-8843-4274f0fb37e5"))}
    )
    n = _store_results(**{"enrich::q1": _enrich(edges=("e1",))})
    rep = ps.run_sweep(QUERIES, _runner(a, n), DANGLING)
    assert rep["status"] == "FAIL"
    assert rep["unexplained"] == [{"where": "q1", "ids": ["e9"]}]
    assert rep["explained_dangling_source_edge"][0]["ids"] == [
        "58af23eb-f9e3-5680-8843-4274f0fb37e5"
    ]


def test_neighbors_unexplained_diff_fails():
    n = _store_results(
        **{
            "neighbors::entities_v3/c": {
                "nodes": [],
                "edges": [{"id": "n1"}],
                "truncation": {"truncated": False},
            }
        }
    )
    rep = ps.run_sweep(QUERIES, _runner(neo=n), DANGLING)
    assert rep["status"] == "FAIL"
    assert rep["unexplained"] == [{"where": "neighbors::entities_v3/c", "ids": ["n2"]}]


def test_find_order_and_path_differences_fail():
    n = _store_results(
        **{
            "find::Discovery": {
                "entities": [{"id": "entities_v3/d2"}, {"id": "entities_v3/d"}],
                "count": 2,
            }
        }
    )
    assert ps.run_sweep(QUERIES, _runner(neo=n), DANGLING)["status"] == "FAIL"
    n = _store_results(
        **{
            "path::entities_v3/d->entities_v3/c": {
                "nodes": [],
                "edges": [{"source": "x", "predicate": "P", "target": "y"}],
            }
        }
    )
    assert ps.run_sweep(QUERIES, _runner(neo=n), DANGLING)["status"] == "FAIL"


def test_sweep_marks_failed_on_store_error():
    run = _runner(raises=(N, ConnectionError("bolt refused")))
    rep = ps.run_sweep(QUERIES, run, DANGLING)
    assert rep["status"] == "FAILED"
    assert any("bolt refused" in e for e in rep["store_errors"])
    assert rep["queries"], "partial results are kept"
    assert all(q["verdict"] != "PASS" for q in rep["queries"])


def test_response_level_store_error_is_failed_never_pass():
    n = _store_results(**{"enrich::q1": {**_enrich(), "errors": {"arango": "boom"}}})
    rep = ps.run_sweep(QUERIES, _runner(neo=n), DANGLING)
    assert rep["status"] == "FAILED"


def test_worker_exception_outcome_is_failed():
    n = _store_results()
    n["schema"] = {"error": "ConnectionError: down"}
    assert ps.run_sweep(QUERIES, _runner(neo=n), DANGLING)["status"] == "FAILED"


def test_missing_result_is_failed_not_pass():
    n = _store_results()
    del n["enrich::q1"]
    assert ps.run_sweep(QUERIES, _runner(neo=n), DANGLING)["status"] == "FAILED"


def test_phase2_uses_arango_ids_for_both_stores():
    seen = {A: [], N: []}
    base = _runner()

    def run(store, plan):
        seen[store].append([c["key"] for c in plan])
        return base(store, plan)

    ps.run_sweep(QUERIES, run, DANGLING)
    assert seen[A] == seen[N]
    assert "neighbors::entities_v3/c" in seen[A][1]


def test_store_env_strips_inherited_and_sets_per_store():
    base = {
        "PATH": "/bin",
        "ARANGO_ROOT_PASSWORD": "PROD-SECRET",
        "ARANGO_URL": "http://prod:8529",
        "QDRANT_API_KEY": "k",
        "NEO4J_URI": "bolt://prod",
        "EXTRA_QDRANT_COLLECTIONS": "a:b",
    }
    ea = ps.store_env(A, MANIFEST, TEST_ENV, base)
    assert not ea.get("ARANGO_ROOT_PASSWORD") and not ea.get("QDRANT_API_KEY")
    assert "PROD-SECRET" not in ea.values()
    assert ea["EMBEDDINGTON_STORE"] == "arango_qdrant" and ea["ARANGO_PASSWORD"] == "battery-pw"
    assert (
        ea["ARANGO_URL"] == "http://localhost:19412"
        and ea["QDRANT_URL"] == "http://localhost:19411"
    )
    assert (
        ea["ARANGO_DATABASE"] == "knowledge_graph"
        and ea["DEFAULT_QDRANT_COLLECTION"] == "technology"
    )
    assert ea["EXTRA_QDRANT_COLLECTIONS"] == "" and ea["EMBEDDINGTON_KG_SCHEMA"] == "v3"
    assert ea["PATH"] == "/bin" and "NEO4J_URI" not in ea
    en = ps.store_env(N, MANIFEST, TEST_ENV, base)
    assert en["EMBEDDINGTON_STORE"] == "neo4j" and en["NEO4J_URI"] == "bolt://localhost:19414"
    assert en["NEO4J_PASSWORD"] == "neo-pw" and "PROD-SECRET" not in en.values()
    assert "battery-pw" not in en.values()


def test_store_env_rejects_unknown_store():
    with pytest.raises(ValueError):
        ps.store_env("mongo", MANIFEST, TEST_ENV, {})


def test_every_url_goes_through_assert_test_endpoint(monkeypatch):
    seen = []
    monkeypatch.setattr(ps, "assert_test_endpoint", seen.append)
    ps.store_env(N, MANIFEST, TEST_ENV, {})
    assert "http://localhost:19414" in seen and "http://localhost:18100/embed" in seen
    monkeypatch.setattr(
        ps, "assert_test_endpoint", lambda u: (_ for _ in ()).throw(UnsafeEndpointError(u))
    )
    with pytest.raises(UnsafeEndpointError):
        ps.store_env(A, MANIFEST, TEST_ENV, {})


def test_load_dangling_keys_strips_collection_prefix(tmp_path):
    f = tmp_path / "dangling_edges.json"
    f.write_text(json.dumps([{"id": "relationships_v3/38a2af83-ee23-5c15-aa99-7f4be8ded973"}]))
    assert ps.load_dangling_keys(f) == {"38a2af83-ee23-5c15-aa99-7f4be8ded973"}
    assert ps.load_dangling_keys(tmp_path / "absent.json") == set()


def test_render_md_lists_buckets_and_status():
    a = _store_results(
        **{"enrich::q1": _enrich(edges=("e1", "38a2af83-ee23-5c15-aa99-7f4be8ded973"))}
    )
    n = _store_results(**{"enrich::q1": _enrich(edges=("e1",))})
    md = ps.render_md(ps.run_sweep(QUERIES, _runner(a, n), DANGLING))
    assert "-- PASS" in md and "Explained: dangling source edge" in md and "38a2af83" in md
    assert "Ontology metrics" in md and "skipped" in md


def test_identifier_missing_on_both_stores_fails_with_baseline_anomaly():
    miss = _store_results(**{"enrich::id_q": _enrich(quote="nothing relevant")})
    rep = ps.run_sweep(QUERIES, _runner(miss, miss), DANGLING)
    q = next(q for q in rep["queries"] if q["name"] == "id_q")
    assert q["verdict"] == "FAIL" and "baseline_anomaly" in q
    assert rep["status"] == "FAIL"
    assert "Baseline anomalies" in ps.render_md(rep)


def test_identifier_hit_on_neo4j_only_is_anomaly_not_failure():
    a = _store_results(**{"enrich::id_q": _enrich(quote="nothing relevant")})
    rep = ps.run_sweep(QUERIES, _runner(arango=a), DANGLING)
    q = next(q for q in rep["queries"] if q["name"] == "id_q")
    assert q["verdict"] == "PASS" and "baseline_anomaly" in q


def test_empty_vector_results_on_both_stores_fail():
    empty = _store_results(**{"enrich::q1": _enrich(chunk_ids=(), edges=("e1",))})
    rep = ps.run_sweep(QUERIES, _runner(empty, empty), DANGLING)
    q1 = next(q for q in rep["queries"] if q["name"] == "q1")
    assert q1["verdict"] == "FAIL" and any("zero vector chunks" in r for r in q1["reasons"])
    assert rep["status"] == "FAIL"
    both = _store_results(**{"vector::q1": {"results": [], "count": 0}})
    assert ps.run_sweep(QUERIES, _runner(both, both), DANGLING)["status"] == "FAIL"


def test_zero_kg_edges_for_hinted_query_on_both_stores_fail():
    noedge = _store_results(**{"enrich::q1": _enrich(edges=())})
    rep = ps.run_sweep(QUERIES, _runner(noedge, noedge), DANGLING)
    q1 = next(q for q in rep["queries"] if q["name"] == "q1")
    assert any("zero KG edges" in r for r in q1["reasons"]) and rep["status"] == "FAIL"
    # a query without hints is allowed to have no edges
    id_q = next(q for q in rep["queries"] if q["name"] == "id_q")
    assert not any("zero KG edges" in r for r in id_q["reasons"])


def test_skipped_hint_is_reported_and_fails():
    r = _store_results(**{"find::CMDB": {"entities": [], "count": 0}})
    rep = ps.run_sweep(QUERIES, _runner(r, r), DANGLING)
    assert rep["status"] == "FAIL"
    assert rep["skipped_hint_count"] == 1 and rep["skipped_hints"][0]["hint"] == "CMDB"
    assert any("skipped" in f for f in rep["run_failures"])
    assert "Run-level failures" in ps.render_md(rep)


def test_zero_phase2_checks_fail():
    qs = [{**QUERIES[0], "entity_hints": []}]
    r = _store_results()
    rep = ps.run_sweep(qs, _runner(r, r), DANGLING)
    assert rep["status"] == "FAIL"
    assert any("zero phase-2" in f for f in rep["run_failures"])


def test_malformed_response_becomes_failed_record_and_report_survives():
    bad = _store_results(**{"enrich::q1": {"vector_chunks": [], "kg_matches": [], "errors": {}}})
    rep = ps.run_sweep(QUERIES, _runner(bad, bad), DANGLING)
    assert rep["status"] == "FAILED"
    q1 = next(q for q in rep["queries"] if q["name"] == "q1")
    assert q1["verdict"] == "FAILED" and "KeyError" in q1["reasons"][0]
    assert len(rep["queries"]) == 2
    badkg = _store_results(**{"find::CMDB": {"unexpected": 1}})
    rep = ps.run_sweep(QUERIES, _runner(badkg, badkg), DANGLING)
    assert rep["status"] == "FAILED"
    assert next(c for c in rep["kg_checks"] if c["key"] == "find::CMDB")["verdict"] == "FAILED"
    ps.render_md(rep)


@pytest.mark.parametrize("store", ps.STORES)
def test_store_env_is_an_allowlist(store):
    base = {
        "PATH": "/bin",
        "HOME": "/h",
        "LANG": "C",
        "LC_ALL": "C",
        "VIRTUAL_ENV": "/v",
        "TMPDIR": "/t",
        "ARANGO_ROOT_PASSWORD": "PROD",
        "QDRANT_API_KEY": "K",
        "SOME_TOKEN": "TOK",
        "GITHUB_TOKEN": "G",
        "ANTHROPIC_API_KEY": "A",
    }
    env = ps.store_env(store, MANIFEST, TEST_ENV, base)
    for k in ("PATH", "HOME", "LANG", "LC_ALL", "VIRTUAL_ENV", "TMPDIR"):
        assert env[k] == base[k]
    assert not env.get("ARANGO_ROOT_PASSWORD") and not env.get("QDRANT_API_KEY")
    for k in ("SOME_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY"):
        assert k not in env
    assert not {"PROD", "K", "TOK", "G", "A"} & set(env.values())


class _Judge:
    """Stub live judge: scripted verdicts, records calls."""

    def __init__(self, ok: bool):
        self.ok, self.calls, self.runner = ok, [], None

    def bind_runner(self, runner):
        self.runner = runner

    def _v(self, name):
        self.calls.append(name)
        return {"explained": self.ok, "reason": "scripted", "evidence": {"by": name}}

    def explain_enrich(self, q, ra, rn):
        return self._v("enrich")

    def explain_find(self, text, limit, a, n):
        return self._v("find")

    def explain_neighbors(self, eid, args, ra, rn):
        return self._v("neighbors")

    def explain_path(self, a, b, hops, ra, rn):
        return self._v("path")


def _tie_data():
    a = _store_results(
        **{
            "enrich::q1": _enrich(edges=("e1", "x1")),
            "find::CMDB": {
                "entities": [{"id": "entities_v3/c"}, {"id": "entities_v3/c2"}],
                "count": 2,
            },
            "neighbors::entities_v3/c": {
                "nodes": [],
                "edges": [{"id": "n1"}],
                "truncation": {"truncated": True},
            },
            "path::entities_v3/d->entities_v3/c": {
                "nodes": [],
                "edges": [{"source": "x", "predicate": "P", "target": "y"}],
            },
        }
    )
    n = _store_results(
        **{
            "enrich::q1": _enrich(edges=("e1", "x2")),
            "find::CMDB": {
                "entities": [{"id": "entities_v3/c"}, {"id": "entities_v3/c3"}],
                "count": 2,
            },
            "neighbors::entities_v3/c": {
                "nodes": [],
                "edges": [{"id": "n9"}],
                "truncation": {"truncated": True},
            },
            "path::entities_v3/d->entities_v3/c": {
                "nodes": [],
                "edges": [{"source": "x", "predicate": "P", "target": "z"}],
            },
        }
    )
    return a, n


def test_tie_judge_that_proves_moves_diffs_to_explained_tie():
    a, n = _tie_data()
    j = _Judge(True)
    rep = ps.run_sweep(QUERIES, _runner(a, n), DANGLING, judge=j)
    assert rep["status"] == "PASS"
    assert rep["unexplained"] == []
    assert {"enrich", "find", "neighbors", "path"} <= set(j.calls)
    where = {e["where"] for e in rep["explained_tie"]}
    assert {"q1", "neighbors::entities_v3/c", "find::CMDB"} <= where
    q1 = next(e for e in rep["explained_tie"] if e["where"] == "q1")
    assert sorted(q1["ids"]) == ["x1", "x2"]
    assert "Explained: tie" in ps.render_md(rep)


def test_tie_judge_that_refuses_keeps_fail_and_reason():
    a, n = _tie_data()
    rep = ps.run_sweep(QUERIES, _runner(a, n), DANGLING, judge=_Judge(False))
    assert rep["status"] == "FAIL" and rep["explained_tie"] == []
    q1 = next(q for q in rep["queries"] if q["name"] == "q1")
    assert q1["verdict"] == "FAIL" and any("not a provable tie" in r for r in q1["reasons"])
    assert {u["where"] for u in rep["unexplained"]} >= {"q1", "neighbors::entities_v3/c"}


def test_no_judge_never_explains_ties():
    a, n = _tie_data()
    rep = ps.run_sweep(QUERIES, _runner(a, n), DANGLING)
    assert rep["status"] == "FAIL" and rep["explained_tie"] == []


def test_judge_not_consulted_when_nothing_differs():
    j = _Judge(True)
    rep = ps.run_sweep(QUERIES, _runner(), DANGLING, judge=j)
    assert rep["status"] == "PASS" and j.calls == []


def test_edge_tuples_match_requires_same_count_and_multiset():
    from tests.neo4j_eval.tie_explain import edge_tuples_match as m

    assert m({"a": (1, 2), "b": (1, 3)}, {"c": (1, 3), "d": (1, 2)})["ok"]
    assert not m({"a": (1, 2)}, {"c": (1, 2), "d": (1, 2)})["ok"]  # count differs
    r = m({"a": (1, 2)}, {"c": (0.9, 2)})  # same count, different tuple
    assert not r["ok"] and "multisets" in r["reason"]
    assert m({}, {})["ok"]


def test_enrich_cf_substitutes_pools_and_seeds_then_restores_client():
    import asyncio
    import types

    class Real:
        def find_entities(self, text, limit=10):
            return [{"id": f"real/{text}"}]

        def neighbors_stratified(self, entity_id, **kw):
            return {"nodes": [], "edges": [{"id": "real"}], "fetched": 1}

        def schema(self):
            return {"entity_types": [], "predicates": []}

    real = Real()
    seen = {}

    async def enrich(**kw):
        c = server._arango
        seen["find"] = c.find_entities("H", limit=3)
        seen["other"] = c.find_entities("X", limit=3)
        seen["pool"] = c.neighbors_stratified("e1", per_predicate=2)
        seen["unpooled"] = c.neighbors_stratified("e2")
        seen["schema"] = c.schema()
        return {"kw": kw}

    server = types.SimpleNamespace(_get_arango=lambda: real, _arango=real, enrich=enrich)
    pools = {"e1": {"nodes": [], "edges": [{"id": "forced"}], "fetched": 9}}
    seeds = {"H": [{"id": "s1"}, {"id": "s2"}, {"id": "s3"}, {"id": "s4"}]}
    out = asyncio.run(ps._enrich_cf(server, {"query": "q"}, pools=pools, seeds=seeds))
    assert out == {"kw": {"query": "q"}}
    assert [r["id"] for r in seen["find"]] == ["s1", "s2", "s3"]  # limit respected
    assert seen["other"] == [{"id": "real/X"}]
    assert seen["pool"]["edges"] == [{"id": "forced"}]
    assert seen["unpooled"]["edges"] == [{"id": "real"}]
    assert seen["schema"] == {"entity_types": [], "predicates": []}
    assert server._arango is real  # restored


# --- LiveJudge decisions (stubbed stores; live comparators monkeypatched) -------------------


def _judge(**over):
    """A LiveJudge without live clients: methods that touch stores are stubbed per test."""
    from tests.neo4j_eval.tie_explain import LiveJudge

    j = LiveJudge.__new__(LiveJudge)
    j.dangling = types.SimpleNamespace(ids=["relationships_v3/dg"])
    j.runner = None
    for k, v in over.items():
        setattr(j, k, v)
    return j


import types  # noqa: E402


def _match(*edge_ids):
    return {"concept": "c", "edges": [{"id": i} for i in edge_ids]}


def _kg(*ids):
    return {"kg_matches": [_match(*ids)]}


def _pp(**over):
    base = {
        "ok": True,
        "kind": "ok",
        "reason": "pools tie-equivalent",
        "variants": [("v1", {})],
        "pools_a": {"v1": {"edges": [{"id": "a1", "confidence": 0.95}, {"id": "s"}]}},
        "pools_n": {"v1": {"edges": [{"id": "n1", "confidence": 0.95}, {"id": "s"}]}},
    }
    return {**base, **over}


def _cf_stub(by_store):
    """``_cf`` that returns scripted results per store and records pools/seeds it was fed."""
    calls = []

    def cf(self, store, q, pools=None, seeds=None):
        calls.append((store, pools, seeds))
        return by_store[store]

    return cf, calls


Q = {"query": "q", "entity_hints": ["h"], "top_k": 3, "edge_budget": 20, "predicates": None}


def _bind(j, pp, cf):
    j._pool_proof = lambda q, forced=None: pp
    j._cf = types.MethodType(cf, j)


def test_judge_explains_only_when_both_counterfactuals_reproduce_actual_outputs():
    cf, calls = _cf_stub({"arango_qdrant": _kg("n1", "s"), "neo4j": _kg("a1", "s")})
    j = _judge()
    _bind(j, _pp(), cf)
    res = j.explain_enrich(Q, _kg("a1", "s"), _kg("n1", "s"))
    assert res["explained"] is True
    # replays are fed the PROVEN pools: Arango-backed gets Neo4j's, Neo4j-backed Arango's
    assert calls == [("arango_qdrant", _pp()["pools_n"], None), ("neo4j", _pp()["pools_a"], None)]
    assert res["evidence"]["swapped_pool_edges"]


def test_judge_refuses_counterfactual_mismatch():
    cf, _ = _cf_stub({"arango_qdrant": _kg("zz"), "neo4j": _kg("zz")})
    j = _judge()
    _bind(j, _pp(), cf)
    res = j.explain_enrich(Q, _kg("a1", "s"), _kg("n1", "s"))
    assert res["explained"] is False and "counterfactual mismatch" in res["reason"]


@pytest.mark.parametrize("which", ["arango_qdrant", "neo4j"])
def test_judge_refuses_when_only_one_direction_holds(which):
    outs = {"arango_qdrant": _kg("n1", "s"), "neo4j": _kg("a1", "s")}
    outs[which] = _kg("wrong")
    cf, _ = _cf_stub(outs)
    j = _judge()
    _bind(j, _pp(), cf)
    res = j.explain_enrich(Q, _kg("a1", "s"), _kg("n1", "s"))
    assert res["explained"] is False
    ev = res["evidence"]
    assert (
        ev["arango_backed_with_neo4j_pools_reproduces_neo4j"],
        ev["neo4j_backed_with_arango_pools_reproduces_arango"],
    ).count(True) == 1


def test_judge_refuses_empty_variants_and_confidence_multiset_alone_is_not_enough():
    j = _judge()
    j._pool_proof = lambda q, forced=None: _pp(
        ok=False, reason="no stratified variant was checked (empty pool proof)", variants=[]
    )
    res = j.explain_enrich(Q, _kg("a"), _kg("b"))
    assert res["explained"] is False and "empty pool proof" in res["reason"]
    # equal counts / confidences but a replay that does not reproduce: still refused
    cf, _ = _cf_stub({"arango_qdrant": _kg("x"), "neo4j": _kg("y")})
    _bind(j, _pp(), cf)
    assert j.explain_enrich(Q, _kg("a1"), _kg("n1"))["explained"] is False


def test_pool_proof_refuses_zero_variants_for_real():
    from tests.neo4j_eval.tie_explain import LiveJudge

    j = _judge(arango=object(), neo=object(), tk=types.SimpleNamespace())
    j._seed = lambda client, hints, eb, forced=None: [("v", 0)]  # every slot allocation is 0
    out = LiveJudge._pool_proof(j, Q)
    assert out["ok"] is False and "empty pool proof" in out["reason"]


def test_pool_swap_outside_confidence_tie_is_refused():
    j = _judge()
    pp = _pp(pools_n={"v1": {"edges": [{"id": "n1", "confidence": 0.5}]}})
    cf, _ = _cf_stub({"arango_qdrant": _kg("n1"), "neo4j": _kg("a1")})
    _bind(j, pp, cf)
    res = j.explain_enrich(Q, _kg("a1"), _kg("n1"))
    assert res["explained"] is False and "confidence ties" in res["reason"]


def _seed_judge(find_ok=True, cf_out=None, pp_ok=True):
    rows_a = [{"id": "e/plan"}, {"id": "e/x"}]
    rows_n = [{"id": "e/task"}, {"id": "e/x"}]
    j = _judge(
        arango=types.SimpleNamespace(find_entities=lambda h, limit=10: rows_a),
        neo=types.SimpleNamespace(find_entities=lambda h, limit=10: rows_n),
    )
    j.explain_find = lambda *a: {"explained": find_ok, "reason": "scripted"}
    forced_seen = []

    def pool_proof(q, forced=None):
        forced_seen.append(forced)
        return _pp(ok=pp_ok, reason="boom") if forced is not None else _pp(kind="seeds", ok=False)

    j._pool_proof = pool_proof
    cf, calls = _cf_stub(cf_out or {"arango_qdrant": _kg("n1", "s"), "neo4j": _kg("a1", "s")})
    j._cf = types.MethodType(cf, j)
    return j, calls, forced_seen, rows_a, rows_n


def test_seed_tie_requires_both_directions_with_other_stores_seeds_and_pools():
    j, calls, forced, rows_a, rows_n = _seed_judge()
    res = j.explain_enrich(Q, _kg("a1", "s"), _kg("n1", "s"))
    assert res["explained"] is True and res["reason"].startswith("tie-induced seed difference")
    assert calls[0][0] == "arango_qdrant" and calls[0][2] == {"h": rows_n}
    assert calls[1][0] == "neo4j" and calls[1][2] == {"h": rows_a}
    assert calls[0][1] == _pp()["pools_n"] and calls[1][1] == _pp()["pools_a"]
    assert res["evidence"]["find_ties"]["h"]["arango"] == ["e/plan", "e/x"]


def test_seed_tie_direction_two_must_reproduce_actual_arango_exactly():
    j, _, _, _, _ = _seed_judge(cf_out={"arango_qdrant": _kg("n1", "s"), "neo4j": _kg("different")})
    res = j.explain_enrich(Q, _kg("a1", "s"), _kg("n1", "s"))
    assert res["explained"] is False and "Neo4j-backed" in res["reason"]


def test_seed_tie_refused_without_a_proven_find_tie_or_pool_proof():
    j, _, _, _, _ = _seed_judge(find_ok=False)
    assert j.explain_enrich(Q, _kg("a1"), _kg("n1"))["explained"] is False
    j, _, _, _, _ = _seed_judge(pp_ok=False)
    assert j.explain_enrich(Q, _kg("a1"), _kg("n1"))["explained"] is False


def test_neighbors_refused_when_fresh_result_differs_from_sweep_row():
    ns = types.SimpleNamespace(
        _arango_neighbors=lambda *a, **k: {"edges": [{"id": "e1"}]},
        _live_neighbors_oracle=lambda *a, **k: None,
        _assert_neighbors_parity=lambda *a, **k: None,
        _ck=lambda c: c,
    )
    j = _judge(
        tk=ns,
        arango=object(),
        neo=types.SimpleNamespace(neighbors=lambda eid, **k: {"edges": [{"id": "OTHER"}]}),
    )
    res = j.explain_neighbors(
        "e", {"depth": 1, "limit": 100}, {"edges": [{"id": "e1"}]}, {"edges": [{"id": "n9"}]}
    )
    assert res["explained"] is False and "fresh Neo4j neighbors differ" in res["reason"]


def test_find_refused_when_fresh_rows_differ_from_sweep_rows():
    j = _judge(
        tk=types.SimpleNamespace(),
        arango=types.SimpleNamespace(find_entities=lambda t, limit: [{"id": "fresh"}]),
        neo=types.SimpleNamespace(find_entities=lambda t, limit: []),
    )
    res = j.explain_find("t", 10, [{"id": "swept"}], [])
    assert res["explained"] is False and "fresh Arango find differs" in res["reason"]


def test_path_classes_are_exact_not_substring():
    from tests.neo4j_eval import tie_explain as te

    assert "path" in "no-path-found" and "no-path-found" not in te.PATH_CLASSES
    assert te.PATH_CLASSES == {"path", "path-tie", "path-unlisted"}


def test_md_expl_column_counts_tie_explanations_and_find_noun():
    a, n = _tie_data()
    rep = ps.run_sweep(QUERIES, _runner(a, n), DANGLING, judge=_Judge(True))
    md = ps.render_md(rep)
    assert "| q1 | PASS | 1.000 | 1.000 | ok/ok | None/None | 1/1/2/0 |" in md
    assert "entity id(s) swapped" in md and "edge id(s) swapped" in md
    assert "counterfactual replay" in md


def test_perf_profile_uses_the_judged_verdict_and_untimed_runner_for_replays():
    from tests.neo4j_eval import perf_memory as pm

    a, n = _tie_data()
    base = _runner(a, n)
    sampler_run = lambda *a, **k: types.SimpleNamespace(stdout="")  # noqa: E731
    plain = pm.profile_sweep(QUERIES, base, DANGLING, "P", {}, reps=1, run=sampler_run)
    assert plain["verdict"] == "FAIL" and plain["judged"] is False

    judge = _Judge(True)
    judged = pm.profile_sweep(
        QUERIES, base, DANGLING, "P", {}, reps=1, run=sampler_run, judge=judge
    )
    assert judged["verdict"] == "PASS" and judged["judged"] is True
    assert judged["explained_tie"] and judge.calls
    assert judge.runner is base  # replays go through the untimed runner
    assert not any(k.startswith("__enrich_cf__") for lat in judged["latency"].values() for k in lat)


def _path_judge(ca, cn):
    edge = [{"source": "x", "predicate": "P", "target": "y"}]
    res = {"nodes": [], "edges": edge}
    tk = types.SimpleNamespace(
        _LimitedDb=lambda db: db,
        _assert_path_parity=lambda *a, **k: (ca, cn, res),
    )
    j = _judge(
        tk=tk,
        neo=object(),
        _raw_db=object(),
        arango=types.SimpleNamespace(_db=object(), shortest_path=lambda *a: res),
    )
    return j, res


def test_path_explained_only_for_exact_path_classes():
    j, res = _path_judge("path-tie", "path")
    assert j.explain_path("a", "b", 4, res, res)["explained"] is True
    j, res = _path_judge("path-weird", "path")  # substring "path" must not be enough
    assert j.explain_path("a", "b", 4, res, res)["explained"] is False


def test_path_refused_when_fresh_result_differs_from_sweep_row():
    j, res = _path_judge("path", "path")
    other = {"nodes": [], "edges": [{"source": "q", "predicate": "P", "target": "r"}]}
    assert j.explain_path("a", "b", 4, res, other)["explained"] is False


@pytest.mark.parametrize("store", ps.STORES)
@pytest.mark.parametrize(
    "collection,extra", [("technology", ""), ("technology_c", "technology_c:technology")]
)
def test_store_env_allowlists_dataset_collection_in_real_config(store, collection, extra):
    """Import config in a clean subprocess with the child env: it must not raise."""
    import subprocess
    import sys

    manifest = {"qdrant_collection": collection, "arango_database": "technology_kg"}
    env = ps.store_env(store, manifest, TEST_ENV, {"PATH": "/usr/bin:/bin"})
    assert env["EXTRA_QDRANT_COLLECTIONS"] == extra
    assert env["DEFAULT_QDRANT_COLLECTION"] == collection
    code = (
        "import config; "
        f"assert config.DEFAULT_QDRANT_COLLECTION == {collection!r}; "
        f"assert config.ALLOWED_QDRANT_COLLECTIONS[{collection!r}] == 'technology'"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ps.MCP_DIR,
        env={**env, "PYTHONPATH": str(ps.MCP_DIR)},
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr[-400:]


def test_unallowlisted_dataset_collection_would_fail_config_import():
    import subprocess
    import sys

    env = ps.store_env(
        A,
        {"qdrant_collection": "technology_c", "arango_database": "d"},
        TEST_ENV,
        {"PATH": "/usr/bin:/bin"},
    )
    env["EXTRA_QDRANT_COLLECTIONS"] = ""  # the old behaviour
    out = subprocess.run(
        [sys.executable, "-c", "import config"],
        cwd=ps.MCP_DIR,
        env={**env, "PYTHONPATH": str(ps.MCP_DIR)},
        capture_output=True,
        text=True,
    )
    assert out.returncode != 0 and "not in ALLOWED_QDRANT_COLLECTIONS" in out.stderr


# --- vector-score precision counterfactual -----------------------------------------------


def _chunks_res(scores, ids=("c1", "c2"), texts=None):
    return [
        {"id": i, "score": s, "text": (texts or {}).get(i, f"t-{i}")} for i, s in zip(ids, scores)
    ]


def _enrich_with(edges, scores, ids=("c1", "c2")):
    r = _kg(*edges)
    r["vector_chunks"] = _chunks_res(scores, ids)
    return r


def _vec_cf(**by):
    """Scripted ``_cf`` handling pool-only runs, captures and vector-substituted runs."""
    calls = []

    def cf(self, store, q, pools=None, seeds=None, vector=None, capture=False):
        calls.append({"store": store, "vector": vector, "capture": capture})
        if capture:
            return {**by["plain"][store], "__vector_capture__": by["capture"][store]}
        if vector is not None:
            return by["with_vector"][store]
        return by["pool_only"][store]

    return cf, calls


CAP_A = [{"limit": 10, "match_text": None, "results": _chunks_res([0.65399426, 0.61301360])}]
CAP_N = [{"limit": 10, "match_text": None, "results": _chunks_res([0.65399432, 0.61301386])}]


def _vp_judge(pool_only, with_vector, cap=(CAP_A, CAP_N)):
    cf, calls = _vec_cf(
        pool_only=pool_only,
        with_vector=with_vector,
        plain={"arango_qdrant": _kg(), "neo4j": _kg()},
        capture={"arango_qdrant": cap[0], "neo4j": cap[1]},
    )
    j = _judge()
    j._pool_proof = lambda q, forced=None: _pp()
    j._cf = types.MethodType(cf, j)
    return j, calls


RA = _enrich_with(["a1", "s"], [0.65399426, 0.6130136])
RN = _enrich_with(["n1", "s"], [0.6539943, 0.6130139])
POOL_ONLY_BAD = {"arango_qdrant": _kg("n1", "s", "extra"), "neo4j": _kg("a1", "s")}
GOOD_VEC = {"arango_qdrant": _kg("n1", "s"), "neo4j": _kg("a1", "s")}


def test_vector_precision_accepted_only_when_both_directions_reproduce():
    j, calls = _vp_judge(POOL_ONLY_BAD, GOOD_VEC)
    res = j.explain_enrich(Q, RA, RN)
    assert res["explained"] is True and "vector-score precision" in res["reason"]
    ev = res["evidence"]
    assert ev["max_raw_score_diff"] == pytest.approx(2.6e-7, abs=1e-8)
    assert ev["flipped_edges"]["arango_backed_pool_only_extra"] == [("c", ["extra"])]
    assert ev["vector_half"]["est_tokens"]["arango"] and ev["vector_half"]["est_tokens"]["neo4j"]
    # each store was fed the OTHER store's captured raw vector results
    fed = {c["store"]: c["vector"] for c in calls if c["vector"] is not None}
    assert fed == {"arango_qdrant": CAP_N, "neo4j": CAP_A}


@pytest.mark.parametrize("bad", ["arango_qdrant", "neo4j"])
def test_vector_precision_refused_when_only_one_direction_reproduces(bad):
    wv = dict(GOOD_VEC)
    wv[bad] = _kg("nope")
    j, _ = _vp_judge(POOL_ONLY_BAD, wv)
    res = j.explain_enrich(Q, RA, RN)
    assert (
        res["explained"] is False and "even with the other store's vector results" in res["reason"]
    )


def test_vector_precision_not_tried_when_pool_only_replay_holds():
    j, calls = _vp_judge(GOOD_VEC, GOOD_VEC)
    res = j.explain_enrich(Q, RA, RN)
    assert res["explained"] is True and "vector-score" not in res["reason"]
    assert not any(c["capture"] or c["vector"] is not None for c in calls)


def test_vector_precision_refused_if_final_chunk_ids_or_texts_differ():
    rn_ids = _enrich_with(["n1", "s"], [0.6539943, 0.6130139], ids=("c1", "c9"))
    j, calls = _vp_judge(POOL_ONLY_BAD, GOOD_VEC)
    res = j.explain_enrich(Q, RA, rn_ids)
    assert res["explained"] is False and not any(c["capture"] for c in calls)
    rn_txt = _enrich_with(["n1", "s"], [0.6539943, 0.6130139])
    rn_txt["vector_chunks"][0]["text"] = "different"
    assert j.explain_enrich(Q, RA, rn_txt)["explained"] is False


def test_vector_precision_refused_if_score_diff_exceeds_bound():
    rn_far = _enrich_with(["n1", "s"], [0.6539943, 0.6130136 + 2e-6])
    j, calls = _vp_judge(POOL_ONLY_BAD, GOOD_VEC)
    res = j.explain_enrich(Q, RA, rn_far)
    assert res["explained"] is False and not any(c["capture"] for c in calls)


def test_vector_precision_refused_if_raw_captured_results_do_not_match():
    far = [{"limit": 10, "match_text": None, "results": _chunks_res([0.65399426, 0.62])}]
    j, _ = _vp_judge(POOL_ONLY_BAD, GOOD_VEC, cap=(CAP_A, far))
    assert j.explain_enrich(Q, RA, RN)["explained"] is False
    ids = [
        {
            "limit": 10,
            "match_text": None,
            "results": _chunks_res([0.65399432, 0.61301386], ids=("c1", "cX")),
        }
    ]
    j, _ = _vp_judge(POOL_ONLY_BAD, GOOD_VEC, cap=(CAP_A, ids))
    assert j.explain_enrich(Q, RA, RN)["explained"] is False
    other_search = [{"limit": 25, "match_text": "tok", "results": CAP_N[0]["results"]}]
    j, _ = _vp_judge(POOL_ONLY_BAD, GOOD_VEC, cap=(CAP_A, other_search))
    assert j.explain_enrich(Q, RA, RN)["explained"] is False


def test_enrich_cf_vector_replay_and_capture_in_worker():
    import asyncio

    class Qd:
        async def search(self, vector=None, limit=10, match_text=None):
            return [{"id": "real", "score": 0.5, "text": "t"}]

        async def chunk_text_status(self):
            return "ready"

    qd = Qd()
    seen = {}

    async def enrich(**kw):
        c = server._get_qdrant()
        seen["dense"] = await c.search(vector=[0], limit=10)
        try:
            seen["lex"] = await c.search(vector=[0], limit=25, match_text="tok")
        except RuntimeError as exc:
            seen["lex_err"] = str(exc)
        return {"kg_matches": []}

    real = types.SimpleNamespace()
    server = types.SimpleNamespace(
        _get_arango=lambda: real, _arango=real, enrich=enrich, _get_qdrant=lambda coll=None: qd
    )
    orig = server._get_qdrant
    sub = [{"limit": 10, "match_text": None, "results": [{"id": "sub", "score": 0.9, "text": "s"}]}]
    asyncio.run(ps._enrich_cf(server, {}, vector=sub))
    assert seen["dense"][0]["id"] == "sub" and "no substituted vector result" in seen["lex_err"]
    assert server._get_qdrant is orig  # restored
    out = asyncio.run(ps._enrich_cf(server, {}, capture=True))
    assert out["__vector_capture__"][0] == {
        "limit": 10,
        "match_text": None,
        "results": [{"id": "real", "score": 0.5, "text": "t"}],
    }
    assert asyncio.run(ps._enrich_cf(server, {})) == {"kg_matches": []}  # no capture key by default


def _with_payload(chunks, source="s1", metadata=None):
    return [{**c, "source": source, "metadata": metadata or {"title": "T"}} for c in chunks]


def test_vector_precision_refused_if_final_chunk_metadata_or_source_differ():
    for field, value in (("metadata", {"title": "OTHER"}), ("source", "elsewhere")):
        ra = _enrich_with(["a1", "s"], [0.65399426, 0.6130136])
        rn = _enrich_with(["n1", "s"], [0.6539943, 0.6130139])
        ra["vector_chunks"] = _with_payload(ra["vector_chunks"])
        rn["vector_chunks"] = _with_payload(rn["vector_chunks"])
        rn["vector_chunks"][0][field] = value
        j, calls = _vp_judge(POOL_ONLY_BAD, GOOD_VEC)
        res = j.explain_enrich(Q, ra, rn)
        assert res["explained"] is False, field
        assert not any(c["capture"] for c in calls), field  # refused before any replay


def test_vector_precision_refused_if_raw_capture_metadata_or_source_differ():
    for field, value in (("metadata", {"title": "OTHER"}), ("source", "elsewhere")):
        cap_a = [{"limit": 10, "match_text": None, "results": _with_payload(CAP_A[0]["results"])}]
        cap_n = [{"limit": 10, "match_text": None, "results": _with_payload(CAP_N[0]["results"])}]
        cap_n[0]["results"][1][field] = value
        j, calls = _vp_judge(POOL_ONLY_BAD, GOOD_VEC, cap=(cap_a, cap_n))
        res = j.explain_enrich(Q, RA, RN)
        assert res["explained"] is False, field
        assert not any(c["vector"] is not None for c in calls), (
            field
        )  # no vector-substituted replay


def test_vector_precision_accepts_identical_payloads_differing_only_in_score():
    ra = _enrich_with(["a1", "s"], [0.65399426, 0.6130136])
    rn = _enrich_with(["n1", "s"], [0.6539943, 0.6130139])
    ra["vector_chunks"] = _with_payload(ra["vector_chunks"])
    rn["vector_chunks"] = _with_payload(rn["vector_chunks"])
    cap_a = [{"limit": 10, "match_text": None, "results": _with_payload(CAP_A[0]["results"])}]
    cap_n = [{"limit": 10, "match_text": None, "results": _with_payload(CAP_N[0]["results"])}]
    j, _ = _vp_judge(POOL_ONLY_BAD, GOOD_VEC, cap=(cap_a, cap_n))
    assert j.explain_enrich(Q, ra, rn)["explained"] is True


# --- enrich chunk diff explained only by the replayed budget trim -----------------------

CH4 = ("c1", "c2", "c3", "c4")
CH5 = ("c1", "c2", "c3", "c4", "c5")
CQ = {
    "name": "cq",
    "query": "What is Discovery?",
    "entity_hints": ["h"],
    "top_k": 10,
    "edge_budget": 20,
    "predicates": None,
}


def _er(edges, chunk_ids):
    """Enrich result: one concept's edges plus vector chunks (sweep-shaped)."""
    return {
        "kg_matches": [_match(*edges)],
        "vector_chunks": _chunks(chunk_ids),
        "errors": {},
        "grounding": {"tier": "ok", "reasons": []},
    }


def _cq(ra, rn, judge, vids=(CH4, CH4)):
    """Run ``compare_query`` for one query with the given enrich results / vector ids."""
    p1 = {
        store: {"enrich::cq": {"ok": r}, "vector::cq": {"ok": {"results": _chunks(v)}}}
        for store, r, v in ((A, ra, vids[0]), (N, rn, vids[1]))
    }
    return ps.compare_query(CQ, p1, set(), judge)


def _chunk_judge(a_out, n_out):
    """Real LiveJudge whose pool proof is scripted and whose replays return given outputs."""
    cf, _ = _cf_stub({"arango_qdrant": a_out, "neo4j": n_out})
    j = _judge()
    _bind(j, _pp(), cf)
    return j


RA_C = _er(("a1", "s"), CH4)  # Arango actual: 4 chunks
RN_C = _er(("n1", "s"), CH5)  # Neo4j actual: Arango's + one extra at the tail


def test_chunk_diff_explained_when_both_replays_reproduce_other_sides_chunks():
    j = _chunk_judge(_er(("n1", "s"), CH5), _er(("a1", "s"), CH4))
    rec = _cq(RA_C, RN_C, j)
    assert rec["enrich_chunk_jaccard"] == pytest.approx(0.8)
    assert rec["verdict"] == "PASS", rec["reasons"]
    cx = rec["enrich_chunk_explained"]
    assert cx["reason"] == "explained: budget trim after proven edge tie"
    ev = cx["evidence"]
    assert ev["arango_actual"] == list(CH4) and ev["neo4j_actual"] == list(CH5)
    assert ev["arango_backed_replayed"] == list(CH5) and ev["neo4j_backed_replayed"] == list(CH4)
    assert ev["arango_backed_reproduces_neo4j_chunks"] is True
    assert ev["neo4j_backed_reproduces_arango_chunks"] is True
    assert ev["vector_jaccard"] == 1.0


@pytest.mark.parametrize(
    "a_chunks,n_chunks,bad_flag",
    [
        (CH4, CH4, "arango_backed_reproduces_neo4j_chunks"),  # Arango-backed replay kept 4
        (CH5, CH5, "neo4j_backed_reproduces_arango_chunks"),  # Neo4j-backed replay kept 5
        (("c5", "c1", "c2", "c3", "c4"), CH4, "arango_backed_reproduces_neo4j_chunks"),  # order
    ],
)
def test_chunk_diff_fails_when_one_replay_direction_differs(a_chunks, n_chunks, bad_flag):
    j = _chunk_judge(_er(("n1", "s"), a_chunks), _er(("a1", "s"), n_chunks))
    res = j.explain_enrich(CQ, RA_C, RN_C)
    assert res["explained"] is True  # edge-equality requirement unchanged: edges reproduce
    assert res["evidence"]["chunk_replay"][bad_flag] is False
    rec = _cq(RA_C, RN_C, j)
    assert rec["verdict"] == "FAIL" and "enrich_chunk_explained" not in rec
    assert rec["edge_diff"]["unexplained"] == []  # the edge tie itself still stands
    assert any(r.startswith("enrich_chunk_jaccard 0.800") for r in rec["reasons"])
    assert "replayed chunk ids" in rec["enrich_chunk_refused"]


def test_chunk_diff_fails_when_vector_search_jaccard_below_one():
    j = _chunk_judge(_er(("n1", "s"), CH5), _er(("a1", "s"), CH4))
    va = tuple(f"v{i}" for i in range(40))
    vn = va[:-1] + ("v99",)  # J = 39/41 ~ 0.951: passes the 0.95 gate, but is not 1.0
    rec = _cq(RA_C, RN_C, j, vids=(va, vn))
    assert ps.JACCARD_MIN <= rec["vector_jaccard"] < 1.0
    assert rec["verdict"] == "FAIL" and "enrich_chunk_explained" not in rec
    assert rec["reasons"] == [
        "enrich_chunk_jaccard 0.800 < 0.95",
        "chunk diff not a proven budget-trim tie effect: " + rec["enrich_chunk_refused"],
    ]
    assert "vector_search Jaccard" in rec["enrich_chunk_refused"]


def test_chunk_diff_fails_when_edges_identical():
    # replays would "reproduce" chunks, but with identical edges there is no tie to blame
    j = _chunk_judge(_er(("a1", "s"), CH5), _er(("a1", "s"), CH4))
    rec = _cq(_er(("a1", "s"), CH4), _er(("a1", "s"), CH5), j)
    assert rec["verdict"] == "FAIL" and "enrich_chunk_explained" not in rec
    assert any(r.startswith("enrich_chunk_jaccard") for r in rec["reasons"])


def test_chunk_diff_fails_when_edge_diff_unexplained():
    # chunk ids replay perfectly but the edge lists do not: the tie is not proven
    j = _chunk_judge(_er(("n1", "s", "extra"), CH5), _er(("a1", "s"), CH4))
    rec = _cq(RA_C, RN_C, j)
    assert rec["edge_diff"]["unexplained"] and rec["tie_refused"]
    assert rec["verdict"] == "FAIL" and "enrich_chunk_explained" not in rec
    assert any(r.startswith("enrich_chunk_jaccard") for r in rec["reasons"])


def _chunk_rec(chunk_replay):
    """A sweep row whose edge tie is proven and whose dense lane agrees exactly."""
    ev = {"reason": "explained"}
    if chunk_replay is not None:
        ev["chunk_replay"] = chunk_replay
    return {
        "vector_jaccard": 1.0,
        "edge_diff": {"unexplained": [], "tie_explained": ["e1"]},
        "tie_evidence": ev,
    }


GOOD_REPLAY = {
    "arango_actual": list(CH4),
    "neo4j_actual": list(CH5),
    "arango_backed_reproduces_neo4j_chunks": True,
    "neo4j_backed_reproduces_arango_chunks": True,
}


def test_explain_chunk_diff_accepts_only_complete_matching_replay():
    # control: the same row passes when chunk_replay is present and matches the sweep row
    res = ps.explain_chunk_diff(_chunk_rec(dict(GOOD_REPLAY)), list(CH4), list(CH5))
    assert res["explained"] is True and res["reason"] == ps.CHUNK_TIE_REASON


def test_explain_chunk_diff_refused_without_chunk_replay():
    res = ps.explain_chunk_diff(_chunk_rec(None), list(CH4), list(CH5))
    assert res["explained"] is False
    assert res["reason"] == "no replayed chunk ids in the tie evidence"


@pytest.mark.parametrize("side", ["arango_actual", "neo4j_actual"])
def test_explain_chunk_diff_refused_when_replay_actuals_differ_from_sweep_row(side):
    replay = {**GOOD_REPLAY, side: ["c9", *GOOD_REPLAY[side][1:]]}
    res = ps.explain_chunk_diff(_chunk_rec(replay), list(CH4), list(CH5))
    assert res["explained"] is False
    assert res["reason"] == "replay judged different actual chunk lists than the sweep row"


def test_chunk_explanation_reported_in_json_and_md():
    j = _chunk_judge(_er(("n1", "s"), CH5), _er(("a1", "s"), CH4))
    runner = _runner(
        _store_results(**{"enrich::q1": RA_C, "vector::q1": {"results": _chunks(CH4)}}),
        _store_results(**{"enrich::q1": RN_C, "vector::q1": {"results": _chunks(CH4)}}),
    )
    rep = ps.run_sweep(QUERIES, runner, DANGLING, judge=j)
    q1 = next(q for q in rep["queries"] if q["name"] == "q1")
    assert q1["verdict"] == "PASS", q1["reasons"]
    assert [e["where"] for e in rep["explained_chunk_tie"]] == ["q1"]
    md = ps.render_md(rep)
    assert "| q1 | PASS | 0.800 (tie-trim) |" in md
    assert "## Explained: enrich chunk diff (budget trim after proven edge tie)" in md
    assert "c5" in md.split("budget trim after proven edge tie)")[1]
