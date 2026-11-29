"""Unit tests for the Neo4j fidelity gate and loader helpers (no live stores)."""

from __future__ import annotations

import copy
import struct

import pytest
from neo4j_mapping import (
    chunk_to_point,
    edge_to_rel,
    entity_to_node,
    meta_point_to_node,
    node_to_entity,
    point_to_chunk,
    rel_to_edge,
)
from tests.neo4j_eval import fidelity, load_neo4j
from tests.neo4j_eval.fidelity import DictSource, canonical_records, compare


def _fixture() -> dict:
    """50 records: 20 chunks + meta, 14 entities, 15 edges."""
    types = ["Product", "Table", "Role"]
    points = [
        {
            "id": "00000000-0000-0000-0000-%012d" % i,
            "payload": {"chunk_text": f"text {i}", "n": i, "tags": ["a", "b"], "gone": None},
            "vector": [
                float(struct.unpack("<f", struct.pack("<f", (i + 1) * 0.1 + j * 0.01))[0])
                for j in range(8)
            ],
        }
        for i in range(20)
    ]
    points.append(
        {
            "id": "00000000-0000-0000-0000-ffffffffffff",
            "payload": {"kind": "__collection_meta__", "dim": 8},
            "vector": [0.0] * 8,
        }
    )
    entities = [
        {
            "_id": f"entities_v3/e{i}",
            "_key": f"e{i}",
            "_rev": f"r{i}",
            "name": f"Ent {i}",
            "type": types[i % 3],
            "name_variants": [f"E{i}", f"Entity {i}"],
            "score": i * 0.5,
        }
        for i in range(14)
    ]
    edges = [
        {
            "_id": f"relationships_v3/r{i}",
            "_key": f"r{i}",
            "_rev": "x",
            "_from": f"entities_v3/e{i % 14}",
            "_to": f"entities_v3/e{(i + 1) % 14}",
            "predicate": "RELATES_TO" if i % 2 else "Contains",
            "provenance": [
                {"source": "s", "source_quote": "q0"},
                {"source": "t", "source_quote": "q1"},
            ],
        }
        for i in range(15)
    ]
    return {"points": points, "entities": entities, "edges": edges}


def _neo4j_like(fx: dict) -> DictSource:
    """Round-trip the fixture through the mapping, as a Neo4j load+read would."""
    pts = []
    for p in fx["points"]:
        props = point_to_chunk(p)
        pts.append(chunk_to_point(props) if props else p)
    return DictSource(
        points=copy.deepcopy(pts),
        entities=[node_to_entity(entity_to_node(e)) | {"_rev": e["_rev"]} for e in fx["entities"]],
        edges=[rel_to_edge(edge_to_rel(e)) | {"_rev": e["_rev"]} for e in fx["edges"]],
    )


def test_identical_ok():
    fx = _fixture()
    res = compare(DictSource(**fx), _neo4j_like(fx))
    assert res.ok, (res.missing, res.extra, res.changed)
    assert res.counts["chunk"] == 20 and res.counts["entity"] == 14 and res.counts["edge"] == 15
    assert res.counts["predicate:Contains"] == 8 and res.counts["entity_type:Product"] == 5


def test_flipped_vector_bit_changed():
    fx = _fixture()
    b = _neo4j_like(fx)
    bits = struct.unpack("<I", struct.pack("<f", b.points[3]["vector"][2]))[0] ^ 1
    b.points[3]["vector"][2] = struct.unpack("<f", struct.pack("<I", bits))[0]
    res = compare(DictSource(**fx), b)
    assert not res.ok and res.changed == ["chunk:" + fx["points"][3]["id"]]
    assert not res.missing and not res.extra


def test_dropped_edge_missing():
    fx = _fixture()
    b = _neo4j_like(fx)
    del b.edges[4]
    res = compare(DictSource(**fx), b)
    assert not res.ok and res.missing == ["edge:relationships_v3/r4"] and not res.changed


def test_extra_and_duplicate_edge():
    fx = _fixture()
    b = _neo4j_like(fx)
    b.edges.append(copy.deepcopy(b.edges[0]))
    res = compare(DictSource(**fx), b)
    assert not res.ok and res.extra == ["edge:relationships_v3/r0#duplicate"]


def test_altered_provenance_quote_changed():
    fx = _fixture()
    b = _neo4j_like(fx)
    b.edges[7]["provenance"][1]["source_quote"] = "tampered"
    res = compare(DictSource(**fx), b)
    assert not res.ok and res.changed == ["edge:relationships_v3/r7"]


def test_reversed_edge_changed():
    fx = _fixture()
    b = _neo4j_like(fx)
    e = b.edges[2]
    e["_from"], e["_to"] = e["_to"], e["_from"]
    res = compare(DictSource(**fx), b)
    assert not res.ok and res.changed == ["edge:relationships_v3/r2"]


def test_entity_int_float_drift_changed():
    fx = _fixture()
    b = _neo4j_like(fx)
    b.entities[2]["score"] = 1  # was 1.0
    assert compare(DictSource(**fx), b).changed == ["entity:entities_v3/e2"]


def test_empty_vs_empty_not_ok():
    res = compare(DictSource([], [], []), DictSource([], [], []))
    assert not res.ok and res.counts["chunk"] == 0


def test_empty_load_never_passes():
    fx = _fixture()
    res = compare(DictSource(**fx), DictSource([], [], []))
    assert not res.ok and len(res.missing) == 50 and not res.extra


def test_meta_point_included_without_vector():
    fx = _fixture()
    ids = [i for i, _ in canonical_records(DictSource(**fx))]
    assert "meta:00000000-0000-0000-0000-ffffffffffff" in ids and len(ids) == 50


def test_canonical_hash_is_deterministic_and_key_order_free():
    fx = _fixture()
    a = dict(canonical_records(DictSource(**fx)))
    fx2 = copy.deepcopy(fx)
    fx2["entities"][0] = dict(reversed(list(fx2["entities"][0].items())))
    assert dict(canonical_records(DictSource(**fx2))) == a


def test_meta_with_nonzero_payload_change_detected():
    fx = _fixture()
    b = _neo4j_like(fx)
    b.points[20]["payload"]["dim"] = 9
    assert compare(DictSource(**fx), b).changed == ["meta:00000000-0000-0000-0000-ffffffffffff"]


# --- loader helpers -------------------------------------------------------


def test_loader_refuses_non_test_bolt():
    for url in ("bolt://localhost:7687", "bolt://localhost:19413", "bolt://example.com:19414"):
        with pytest.raises(Exception):
            load_neo4j.assert_loader_target(url)
    load_neo4j.assert_loader_target("bolt://localhost:19414")


def test_label_groups_validate_against_source_set():
    ents = [{"type": "Product"}, {"type": "Table"}, {"type": None}]
    assert load_neo4j.distinct_labels(ents, "type") == {"Product", "Table"}
    with pytest.raises(ValueError):
        load_neo4j.group_by_label([{"type": "X; DROP"}], "type", {"X; DROP"})


def test_schema_statements_cover_brief():
    text = "\n".join(load_neo4j.SCHEMA_STATEMENTS + load_neo4j.INDEX_STATEMENTS)
    for needle in (
        "entity_id",
        "chunk_id",
        "chunk_embedding",
        "1024",
        "cosine",
        "chunk_text_ft",
        "entity_name_ft",
        "name_text_en",
        "name_norm",
        "Entity",
        "type",
    ):
        assert needle in text


def test_batches():
    assert [len(b) for b in load_neo4j.batched(range(10), 4)] == [4, 4, 2]


def test_fidelity_module_exports():
    assert fidelity.FidelityResult and callable(fidelity.canonical_records)


# --- review round 1: manifest counts, Neo4jSource, loader writes ------------


class _Driver:
    """Fake neo4j driver answering the Neo4jSource Cypher by substring."""

    def __init__(self, tables):
        self.tables = tables

    def session(self, **_):
        d = self

        class S:
            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False

            def run(s, q):
                for key, rows in d.tables.items():
                    if key in q:
                        return iter(rows)
                raise AssertionError(q)

        return S()


def _tables(fx):
    pts = [p for p in fx["points"] if p["payload"].get("kind") != "__collection_meta__"]
    meta = [p for p in fx["points"] if p["payload"].get("kind") == "__collection_meta__"]
    return {
        "(c:Chunk)": [{"p": point_to_chunk(p)} for p in pts],
        "(m:CollectionMeta)": [{"p": meta_point_to_node(p)} for p in meta],
        "(e:Entity) RETURN": [
            {"p": entity_to_node(e), "l": ["Entity", e["type"]]} for e in fx["entities"]
        ],
        "-[r]->": [
            {"p": edge_to_rel(e), "t": e["predicate"], "a": e["_from"], "b": e["_to"]}
            for e in fx["edges"]
        ],
    }


def _live_like(fx, mutate=None):
    t = _tables(fx)
    if mutate:
        mutate(t)
    return fidelity.Neo4jSource(_Driver(t))


def _manifest(fx):
    return {
        "qdrant_points": len(fx["points"]),
        "entities": len(fx["entities"]),
        "edges": len(fx["edges"]),
    }


def test_neo4j_source_identical_ok():
    fx = _fixture()
    res = compare(DictSource(**fx), _live_like(fx), _manifest(fx))
    assert res.ok, (res.missing, res.extra, res.changed, res.manifest_mismatch)


def test_neo4j_source_reversed_ab_changed():
    fx = _fixture()

    def m(t):
        r = t["-[r]->"][3]
        r["a"], r["b"] = r["b"], r["a"]

    assert compare(DictSource(**fx), _live_like(fx, m)).changed == ["edge:relationships_v3/r3"]


def test_neo4j_source_type_mismatch_changed():
    fx = _fixture()

    def t0(t):
        t["-[r]->"][1].update(t="OTHER")

    assert compare(DictSource(**fx), _live_like(fx, t0)).changed == ["edge:relationships_v3/r1"]


def test_neo4j_source_missing_type_label_changed():
    fx = _fixture()

    def t0(t):
        t["(e:Entity) RETURN"][5].update(l=["Entity"])

    assert compare(DictSource(**fx), _live_like(fx, t0)).changed == ["entity:entities_v3/e5"]


def test_neo4j_source_meta_null_fields():
    fx = _fixture()
    fx["points"][20]["payload"]["note"] = None
    assert compare(DictSource(**fx), _live_like(fx), _manifest(fx)).ok

    def m(t):
        t["(m:CollectionMeta)"][0]["p"].pop("null_fields")

    res = compare(DictSource(**fx), _live_like(fx, m))
    assert res.changed == ["meta:00000000-0000-0000-0000-ffffffffffff"]


def test_neo4j_source_ignores_the_loader_collection_binding():
    # the loader stamps qdrant_collection on :CollectionMeta (client fail-closed
    # guard); it is load metadata, not source data, so fidelity must not flag it
    fx = _fixture()

    def m(t):
        t["(m:CollectionMeta)"][0]["p"]["qdrant_collection"] = "technology"

    res = compare(DictSource(**fx), _live_like(fx, m), _manifest(fx))
    assert res.ok, res.changed


def test_manifest_disagreement_not_ok():
    fx = _fixture()
    mf = _manifest(fx) | {"edges": 16}
    res = compare(DictSource(**fx), _neo4j_like(fx), mf)
    assert not res.ok and res.manifest_mismatch == {"edges": (15, 16)}
    assert not compare(DictSource(**fx), _neo4j_like(fx), _manifest(fx) | {"qdrant_points": 20}).ok


def test_loader_manifest_check():
    load_neo4j.check_source_counts(20, 1, 14, 15, _manifest(_fixture()))
    with pytest.raises(load_neo4j.LoadError):
        load_neo4j.check_source_counts(19, 1, 14, 15, _manifest(_fixture()))


class _Sess:
    def __init__(self, drop=0):
        self.calls, self.drop = [], drop

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, q, **params):
        self.calls.append((q, params))
        n = len(params.get("rows", []))
        from types import SimpleNamespace as NS

        return NS(consume=lambda: NS(counters=NS(relationships_created=max(n - self.drop, 0))))


class _SessDriver:
    def __init__(self, drop=0):
        self.s = _Sess(drop)

    def session(self):
        return self.s


def test_load_chunks_batches_and_meta():
    fx = _fixture()
    d = _SessDriver()
    assert load_neo4j.load_chunks(d, fx["points"], batch_size=8) == (20, 1)
    sizes = [len(p["rows"]) for q, p in d.s.calls if "rows" in p]
    assert sizes == [8, 8, 4]
    assert any("CollectionMeta" in q for q, _ in d.s.calls)
    assert all("embedding" not in p.get("p", {}) for _, p in d.s.calls)


def test_load_entities_labels_and_partial_batch():
    fx = _fixture()
    d = _SessDriver()
    assert (
        load_neo4j.load_entities(d, fx["entities"], {"Product", "Table", "Role"}, batch_size=10)
        == 14
    )
    qs = {q for q, _ in d.s.calls}
    assert any("(n:Entity:`Product`)" in q for q in qs)
    assert sum(len(p["rows"]) for _, p in d.s.calls) == 14
    with pytest.raises(ValueError):
        load_neo4j.load_entities(_SessDriver(), fx["entities"], {"Product"})


def test_load_edges_counts_and_dangling():
    fx = _fixture()
    d = _SessDriver()
    assert load_neo4j.load_edges(d, fx["edges"], {"RELATES_TO", "Contains"}, batch_size=4) == (
        15,
        15,
    )
    assert any("`RELATES_TO`" in q for q, _ in d.s.calls)
    assert (
        load_neo4j.load_edges(_SessDriver(drop=1), fx["edges"], {"RELATES_TO", "Contains"}, 100)[0]
        > load_neo4j.load_edges(_SessDriver(drop=1), fx["edges"], {"RELATES_TO", "Contains"}, 100)[
            1
        ]
    )
    with pytest.raises(ValueError):
        load_neo4j.load_edges(_SessDriver(), fx["edges"], {"Contains"})


# --- live-phase fix: dangling source edges ---------------------------------


def _with_dangling(fx):
    fx = copy.deepcopy(fx)
    fx["edges"].append(
        {
            "_id": "relationships_v3/dang",
            "_key": "dang",
            "_rev": "x",
            "_from": "entities_v3/e1",
            "_to": "entities_v3/ghost",
            "predicate": "Contains",
            "provenance": [],
        }
    )
    return fx


def test_dangling_expected_absent_ok():
    fx = _with_dangling(_fixture())
    b = _neo4j_like(_fixture())  # B lacks the dangling edge
    res = compare(DictSource(**fx), b, _manifest(fx))
    assert res.ok, (res.missing, res.counts, res.counts_b)
    assert [d["id"] for d in res.dangling_source_edges] == ["relationships_v3/dang"]
    assert res.dangling_source_edges[0]["missing_endpoint"] == ["entities_v3/ghost"]
    assert not res.missing


def test_nondangling_missing_still_fails_with_dangling_present():
    fx = _with_dangling(_fixture())
    b = _neo4j_like(_fixture())
    del b.edges[4]
    res = compare(DictSource(**fx), b, _manifest(fx))
    assert not res.ok and res.missing == ["edge:relationships_v3/r4"]


def test_dangling_present_on_b_not_ok():
    fx = _with_dangling(_fixture())
    res = compare(DictSource(**fx), _neo4j_like(fx), _manifest(fx))
    assert not res.ok and res.extra == ["edge:relationships_v3/dang"]


def test_dangling_does_not_hide_manifest_mismatch():
    fx = _with_dangling(_fixture())
    mf = _manifest(fx) | {"edges": len(fx["edges"]) - 1}
    assert not compare(DictSource(**fx), _neo4j_like(_fixture()), mf).ok


def test_load_edges_skips_dangling_and_records(tmp_path):
    fx = _with_dangling(_fixture())
    ids = {e["_id"] for e in fx["entities"]}
    d, dang = _SessDriver(), []
    seen, created = load_neo4j.load_edges(
        d, fx["edges"], {"RELATES_TO", "Contains"}, 4, entity_ids=ids, dangling=dang
    )
    assert (seen, created, len(dang)) == (16, 15, 1)
    assert sum(len(p["rows"]) for _, p in d.s.calls) == 15
    (tmp_path / "P").mkdir()
    load_neo4j.record_dangling("P", dang, seen, created, root=tmp_path)  # must not raise
    import json

    saved = json.loads((tmp_path / "P" / "dangling_edges.json").read_text())
    assert saved[0]["id"] == "relationships_v3/dang" and saved[0]["from"] == "entities_v3/e1"


def test_record_dangling_raises_on_unexplained_drop(tmp_path):
    (tmp_path / "P").mkdir()
    with pytest.raises(load_neo4j.LoadError):
        load_neo4j.record_dangling("P", [{"id": "x"}], 16, 14, root=tmp_path)
    with pytest.raises(load_neo4j.LoadError):
        load_neo4j.record_dangling("P", [], 16, 15, root=tmp_path)
