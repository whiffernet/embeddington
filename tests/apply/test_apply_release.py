"""Tests for apply_release_diff: the per-release (schema major 5) merge-mode apply."""

import copy

import pytest

from embeddington import errors
from embeddington.apply.apply_release import apply_release_diff
from embeddington.format import records
from tests.conftest import FakeArango, FakeQdrant

E1 = "entities_v3/E1"
E2 = "entities_v3/E2"


def _hdr(release, schema_version="5.0.0"):
    return records.header(schema_version, None, f"head-{release}", 1, 2, 1, release=release)


def _point(release, filename="shared.md"):
    payload = {"filename": filename, "release": release, "text": f"{release} chunk"}
    return records.in_release(records.point_upsert(f"{release}-p1", [0.1], payload), release)


def _entry(release, confidence=0.8, doc="doc.md"):
    return {
        "release": release,
        "source_document": f"{release}/{doc}",
        "confidence": confidence,
        "extraction_type": "explicit",
        "source_quote": f"{release} says so",
        "origin": "docs",
    }


def _edge(release, key="R1", entries=None, from_=E1, to=E2):
    doc = {"predicate": "USES", "provenance": entries or [_entry(release)]}
    return records.in_release(records.edge_upsert(key, from_, to, "USES", doc), release)


def _entity(release, key):
    doc = {
        "name": key,
        "type": "Thing",
        "releases": [release],
        "name_variants": [key.lower()],
        "source_documents": [f"{release}/doc.md"],
    }
    return records.in_release(records.entity_upsert(key, doc), release)


def _bundle(release):
    """A release bundle that shares filename, entity E1/E2 and edge R1 with the other."""
    return [
        _hdr(release),
        _point(release),
        _entity(release, "E1"),
        _entity(release, "E2"),
        _edge(release),
    ]


def _apply(bundle, release, qdrant, arango):
    return apply_release_diff(lambda: iter(bundle), release, qdrant, arango)


def _snapshot(qdrant, arango):
    return copy.deepcopy((qdrant.points, arango.entities, arango.edges))


@pytest.fixture
def both(fake_qdrant, fake_arango):
    _apply(_bundle("a"), "a", fake_qdrant, fake_arango)
    _apply(_bundle("b"), "b", fake_qdrant, fake_arango)
    return fake_qdrant, fake_arango


def _releases_of(edge):
    return [e["release"] for e in edge["doc"]["provenance"]]


def test_full_bundle_applies_and_counts(fake_qdrant, fake_arango):
    result = _apply(_bundle("a"), "a", fake_qdrant, fake_arango)
    assert result["header"]["release"] == "a"
    assert result["counts"] == {"points": 1, "entities": 2, "edges": 1, "deletes": 0}
    assert set(fake_qdrant.points) == {"a-p1"}
    assert fake_arango.entities["E1"]["releases"] == ["a"]
    edge = fake_arango.edges["R1"]
    assert (edge["_from"], edge["_to"]) == (E1, E2)
    assert _releases_of(edge) == ["a"]


def test_point_delete_in_a_leaves_b(both):
    qdrant, arango = both
    bundle = [_hdr("a"), records.point_delete_in_release("a", "shared.md")]
    result = _apply(bundle, "a", qdrant, arango)
    assert set(qdrant.points) == {"b-p1"}
    assert result["counts"]["deletes"] == 1


def test_edge_upsert_in_a_keeps_b_provenance(both):
    qdrant, arango = both
    bundle = [_hdr("a"), _edge("a", entries=[_entry("a", confidence=0.3, doc="new.md")])]
    _apply(bundle, "a", qdrant, arango)
    prov = arango.edges["R1"]["doc"]["provenance"]
    assert [(e["release"], e["source_document"]) for e in prov] == [
        ("a", "a/new.md"),
        ("b", "b/doc.md"),
    ]
    # Derived fields are recomputed over the merged list: b's 0.8 entry wins.
    assert arango.edges["R1"]["doc"]["confidence"] == 0.8


def test_edge_delete_in_a_trims_and_keeps_shared_edge(both):
    qdrant, arango = both
    _apply([_hdr("a"), records.edge_delete_in_release("a", "R1")], "a", qdrant, arango)
    assert "R1" in arango.edges
    assert _releases_of(arango.edges["R1"]) == ["b"]
    assert (arango.edges["R1"]["_from"], arango.edges["R1"]["_to"]) == (E1, E2)


def test_edge_delete_of_last_release_removes_edge(fake_qdrant, fake_arango):
    _apply(_bundle("a"), "a", fake_qdrant, fake_arango)
    _apply([_hdr("a"), records.edge_delete_in_release("a", "R1")], "a", fake_qdrant, fake_arango)
    assert "R1" not in fake_arango.edges


def test_entity_delete_keeps_entity_touched_by_an_edge(fake_qdrant, fake_arango):
    _apply(_bundle("a"), "a", fake_qdrant, fake_arango)
    _apply(
        [_hdr("a"), _entity("a", "E3")],
        "a",
        fake_qdrant,
        fake_arango,
    )
    bundle = [
        _hdr("a"),
        records.entity_delete_in_release("a", "E1"),
        records.entity_delete_in_release("a", "E3"),
    ]
    _apply(bundle, "a", fake_qdrant, fake_arango)
    # E1 is still an endpoint of R1: it stays, minus release "a".
    assert "E1" in fake_arango.entities
    assert fake_arango.entities["E1"]["releases"] == []
    # E3 has no edges and no releases left: it goes.
    assert "E3" not in fake_arango.entities


def test_entity_delete_in_a_keeps_entity_still_in_b(both):
    qdrant, arango = both
    # Remove the edge from both releases first, so only releases keep E1.
    _apply([_hdr("a"), records.edge_delete_in_release("a", "R1")], "a", qdrant, arango)
    _apply([_hdr("b"), records.edge_delete_in_release("b", "R1")], "b", qdrant, arango)
    _apply([_hdr("a"), records.entity_delete_in_release("a", "E1")], "a", qdrant, arango)
    assert arango.entities["E1"]["releases"] == ["b"]


def test_entity_delete_sees_edges_as_of_its_position_in_the_bundle(fake_qdrant, fake_arango):
    _apply(_bundle("a"), "a", fake_qdrant, fake_arango)
    bundle = [
        _hdr("a"),
        records.edge_delete_in_release("a", "R1"),
        records.entity_delete_in_release("a", "E1"),
    ]
    _apply(bundle, "a", fake_qdrant, fake_arango)
    assert "R1" not in fake_arango.edges
    assert "E1" not in fake_arango.entities


def test_reapplying_bundle_is_identical(both):
    qdrant, arango = both
    before = _snapshot(qdrant, arango)
    _apply(_bundle("a"), "a", qdrant, arango)
    _apply(_bundle("b"), "b", qdrant, arango)
    assert _snapshot(qdrant, arango) == before

    deletes = [
        _hdr("a"),
        records.point_delete_in_release("a", "shared.md"),
        records.edge_delete_in_release("a", "R1"),
        records.entity_delete_in_release("a", "E1"),
    ]
    _apply(deletes, "a", qdrant, arango)
    after_once = _snapshot(qdrant, arango)
    _apply(deletes, "a", qdrant, arango)
    assert _snapshot(qdrant, arango) == after_once


def _assert_refused_without_writes(bundle, release, exc_type):
    qdrant, arango = FakeQdrant(), FakeArango()
    _apply(_bundle("b"), "b", qdrant, arango)
    before = _snapshot(qdrant, arango)
    with pytest.raises(exc_type):
        _apply(bundle, release, qdrant, arango)
    assert _snapshot(qdrant, arango) == before


def test_bad_record_at_end_writes_nothing():
    bundle = [*_bundle("a"), records.in_release(records.entity_delete("E1"), "b")]
    _assert_refused_without_writes(bundle, "a", errors.RecordError)


def test_foreign_provenance_refuses_bundle():
    foreign = _edge("a", key="R2", entries=[_entry("a"), _entry("b")])
    _assert_refused_without_writes([*_bundle("a"), foreign], "a", errors.RecordError)


@pytest.mark.parametrize(
    "bundle",
    [
        pytest.param(_bundle("a")[1:], id="missing-header"),
        pytest.param([], id="empty"),
        pytest.param([_point("a"), _hdr("a"), _entity("a", "E1")], id="header-not-first"),
        pytest.param([*_bundle("a"), _hdr("a")], id="second-header"),
        pytest.param([*_bundle("a"), {**_entity("a", "E9"), "op": "merge"}], id="unknown-op"),
        pytest.param([*_bundle("a"), {**_entity("a", "E9"), "kind": "node"}], id="unknown-kind"),
        pytest.param([*_bundle("a"), [1, 2]], id="not-a-dict"),
        pytest.param(
            [*_bundle("a"), {k: v for k, v in _edge("a").items() if k != "_from"}],
            id="edge-missing-from",
        ),
        pytest.param(
            [*_bundle("a"), {k: v for k, v in _point("a").items() if k != "vector"}],
            id="point-missing-vector",
        ),
        pytest.param(
            [*_bundle("a"), {k: v for k, v in _entity("a", "E9").items() if k != "_key"}],
            id="entity-missing-key",
        ),
        pytest.param([_hdr("b"), *_bundle("a")[1:]], id="header-other-release"),
    ],
)
def test_malformed_bundle_writes_nothing(bundle):
    _assert_refused_without_writes(bundle, "a", errors.RecordError)


@pytest.mark.parametrize("schema_version", ["4.0.0", "6.0.0", "x", None])
def test_header_major_other_than_5_is_refused(schema_version):
    bundle = [_hdr("a", schema_version), *_bundle("a")[1:]]
    _assert_refused_without_writes(bundle, "a", errors.SchemaVersionError)


def test_header_without_schema_version_is_refused():
    hdr = _hdr("a")
    del hdr["_hdr"]["schema_version"]
    _assert_refused_without_writes([hdr, *_bundle("a")[1:]], "a", errors.SchemaVersionError)


def test_one_shot_iterator_is_refused_before_writes(fake_qdrant, fake_arango):
    stream = iter(_bundle("a"))
    with pytest.raises(errors.RecordError):
        apply_release_diff(lambda: stream, "a", fake_qdrant, fake_arango)
    assert _snapshot(fake_qdrant, fake_arango) == ({}, {}, {})


def test_absent_targets_are_noops(fake_qdrant, fake_arango):
    bundle = [
        _hdr("a"),
        records.point_delete_in_release("a", "nope.md"),
        records.edge_delete_in_release("a", "R9"),
        records.entity_delete_in_release("a", "E9"),
    ]
    result = _apply(bundle, "a", fake_qdrant, fake_arango)
    assert _snapshot(fake_qdrant, fake_arango) == ({}, {}, {})
    assert result["counts"] == {"points": 0, "entities": 0, "edges": 0, "deletes": 3}


def test_bundles_commute():
    q1, a1 = FakeQdrant(), FakeArango()
    _apply(_bundle("a"), "a", q1, a1)
    _apply(_bundle("b"), "b", q1, a1)
    q2, a2 = FakeQdrant(), FakeArango()
    _apply(_bundle("b"), "b", q2, a2)
    _apply(_bundle("a"), "a", q2, a2)
    assert _snapshot(q1, a1) == _snapshot(q2, a2)
    # The comparison is not vacuous: both releases landed on the shared edge and entity.
    assert _releases_of(a1.edges["R1"]) == ["a", "b"]
    assert a1.entities["E1"]["releases"] == ["a", "b"]


# --- Store-shape preflight: refusals that depend on what is already stored ---


class _SpyArango(FakeArango):
    """FakeArango that records the name of every protocol call made on it."""

    def __init__(self):
        super().__init__()
        self.calls = []

    def __getattribute__(self, name):
        attr = super().__getattribute__(name)
        if name in (
            "get_entity",
            "get_edge",
            "put_entity",
            "put_edge",
            "delete_entity",
            "delete_edge",
            "entity_has_edges",
            "get_entities",
            "get_edges",
            "put_entities",
            "put_edges",
            "delete_entities",
            "delete_edges",
            "entity_ids_with_edges_excluding",
        ):
            super().__getattribute__("calls").append(name)
        return attr


def _assert_store_refusal(seed, bundle):
    """Seed a store, then check the bundle is refused with no write and only reads."""
    qdrant, arango = FakeQdrant(), _SpyArango()
    seed(qdrant, arango)
    before = _snapshot(qdrant, arango)
    arango.calls.clear()
    with pytest.raises(errors.RecordError):
        _apply(bundle, "a", qdrant, arango)
    assert _snapshot(qdrant, arango) == before
    # The fake's bulk reads call its single ones.
    assert set(arango.calls) <= {"get_entities", "get_edges", "get_entity", "get_edge"}


def _seed_v4_edge(qdrant, arango):
    arango.upsert_edge("R7", E1, E2, {"predicate": "USES"})  # no provenance list


def _seed_bad_entity(qdrant, arango):
    arango.entities["E5"] = {"name": "E5", "type": "Thing", "releases": "a"}


def test_stored_v4_edge_refuses_bundle_before_any_write():
    _assert_store_refusal(_seed_v4_edge, [*_bundle("a"), _edge("a", key="R7")])


def test_stored_v4_edge_refuses_edge_delete_before_any_write():
    bundle = [*_bundle("a"), records.edge_delete_in_release("a", "R7")]
    _assert_store_refusal(_seed_v4_edge, bundle)


def test_stored_entity_without_releases_list_refuses_bundle():
    _assert_store_refusal(_seed_bad_entity, [*_bundle("a"), _entity("a", "E5")])


def test_stored_entity_without_releases_list_refuses_entity_delete():
    bundle = [*_bundle("a"), records.entity_delete_in_release("a", "E5")]
    _assert_store_refusal(_seed_bad_entity, bundle)


def test_endpoint_mismatch_with_store_refuses_bundle():
    def seed(qdrant, arango):
        _apply(_bundle("b"), "b", qdrant, arango)

    bundle = [_hdr("a"), _point("a"), _entity("a", "E1"), _edge("a", from_=E2, to=E1)]
    _assert_store_refusal(seed, bundle)


def test_same_edge_key_with_different_endpoints_in_one_bundle_is_refused():
    bundle = [
        _hdr("a"),
        _point("a"),
        _edge("a", key="R5"),
        _edge("a", key="R5", to="entities_v3/E3"),
    ]
    _assert_store_refusal(lambda q, a: None, bundle)


# --- Malformed values must surface as RecordError, never a bare TypeError/ValueError ---


def _bad_confidence(value):
    entry = {**_entry("a"), "confidence": value}
    return _edge("a", key="R1", entries=[entry])


def _bad_variants(value):
    rec = _entity("a", "E1")
    rec["doc"] = {**rec["doc"], "name_variants": value}
    return rec


@pytest.mark.parametrize(
    "bad_record",
    [
        pytest.param(_bad_confidence("high"), id="confidence-string"),
        pytest.param(_bad_confidence([1]), id="confidence-list"),
        pytest.param(_bad_variants([{"x": 1}]), id="name-variants-unhashable"),
        pytest.param(_bad_variants(["x", 1]), id="name-variants-mixed-types"),
        pytest.param(
            records.in_release(records.edge_delete("R1"), "a") | {"_key": {"x": 1}},
            id="edge-delete-unhashable-key",
        ),
        pytest.param(
            records.in_release(records.entity_delete("E1"), "a") | {"_key": {"x": 1}},
            id="entity-delete-unhashable-key",
        ),
        pytest.param(
            records.point_delete_in_release("a", "x.md") | {"filename": ["x"]},
            id="point-delete-list-filename",
        ),
        pytest.param(
            records.point_delete_in_release("a", "x.md") | {"filename": 5},
            id="point-delete-int-filename",
        ),
    ],
)
def test_malformed_value_is_record_error_and_writes_nothing(bad_record):
    # The bad record comes after valid ones, so a partial apply would leave a trace.
    _assert_refused_without_writes([*_bundle("a"), bad_record], "a", errors.RecordError)


def test_stored_updated_at_of_another_type_is_record_error():
    def seed(qdrant, arango):
        _apply(_bundle("b"), "b", qdrant, arango)
        arango.edges["R1"]["doc"]["updated_at"] = 5

    incoming = _edge("a")
    incoming["doc"]["updated_at"] = "2026"
    qdrant, arango = FakeQdrant(), FakeArango()
    seed(qdrant, arango)
    before = _snapshot(qdrant, arango)
    with pytest.raises(errors.RecordError):
        _apply([_hdr("a"), _point("a"), incoming], "a", qdrant, arango)
    assert _snapshot(qdrant, arango) == before


@pytest.mark.parametrize("filename", ["", None, ["x"], 5])
def test_point_delete_filename_must_be_nonempty_string(filename):
    rec = records.point_delete_in_release("a", "x.md") | {"filename": filename}
    with pytest.raises(errors.RecordError):
        records.validate_release_record(rec, "a")


@pytest.mark.parametrize("key", ["", None, ["x"], {"x": 1}, 5])
def test_entity_and_edge_delete_key_must_be_nonempty_string(key):
    for rec in (
        records.entity_delete_in_release("a", "E1"),
        records.edge_delete_in_release("a", "R1"),
    ):
        with pytest.raises(errors.RecordError):
            records.validate_release_record({**rec, "_key": key}, "a")
