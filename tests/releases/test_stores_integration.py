"""Run the store primitives against REAL Qdrant and Arango (throwaway stacks only).

Skipped unless EMBEDDINGTON_IT_QDRANT_URL and EMBEDDINGTON_IT_ARANGO_URL are both set.
Each test gets a uniquely named Qdrant collection and Arango database, dropped at teardown.
``restore_arango_dump`` is not covered: it needs the arangorestore container.
"""

import os
import uuid

import pytest
from arango.exceptions import DocumentInsertError

from consumer import restore_ops, writers
from consumer.releases import stores
from embeddington.apply.apply_release import apply_release_diff
from tests.apply.test_apply_release import _bundle
from tests.releases.test_stores import _edge_doc, _eid, _put_bare_shapes, _put_extras, _state

QDRANT_URL = os.environ.get("EMBEDDINGTON_IT_QDRANT_URL")
ARANGO_URL = os.environ.get("EMBEDDINGTON_IT_ARANGO_URL")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (QDRANT_URL and ARANGO_URL),
        reason="set EMBEDDINGTON_IT_QDRANT_URL and EMBEDDINGTON_IT_ARANGO_URL",
    ),
]

USER, PASSWORD = "root", ""


def _system():
    from arango import ArangoClient

    return ArangoClient(hosts=ARANGO_URL).db("_system", username=USER, password=PASSWORD)


@pytest.fixture
def live():
    """(qdrant, arango) real writers over a fresh collection and database."""
    from arango import ArangoClient
    from qdrant_client import QdrantClient

    tag = uuid.uuid4().hex[:10]
    collection, db_name = f"it_{tag}", f"it_{tag}"
    _system().create_database(db_name)
    db = ArangoClient(hosts=ARANGO_URL).db(db_name, username=USER, password=PASSWORD)
    db.create_collection("entities_v3")
    db.create_collection("relationships_v3", edge=True)
    client = QdrantClient(url=QDRANT_URL)
    qdrant = writers.QdrantConsumerWriter(client, collection)
    qdrant.ensure_collection(1, "Cosine", 16, 100)
    arango = writers.ArangoConsumerWriter(
        db, entities="entities_v3", relationships="relationships_v3"
    )
    try:
        yield qdrant, arango
    finally:
        if client.collection_exists(collection):
            client.delete_collection(collection)
        _system().delete_database(db_name, ignore_missing=True)


def _bundle_with_uuid_points(release):
    """The shared bundle, with point ids Qdrant accepts (it allows only integers and UUIDs)."""
    out = []
    for rec in _bundle(release):
        if rec.get("kind") == "point":
            rec = {**rec, "id": str(uuid.uuid5(uuid.NAMESPACE_URL, rec["id"]))}
        out.append(rec)
    return out


@pytest.fixture
def both(live):
    qdrant, arango = live
    for release in ("a", "b"):
        bundle = _bundle_with_uuid_points(release)
        apply_release_diff(lambda b=bundle: iter(b), release, qdrant, arango)
    _put_extras(arango)
    return qdrant, arango


def _keys(batches):
    return {d["_key"] for page in batches for d in page}


def test_counts_iterators_and_reads(both):
    qdrant, arango = both
    assert stores.count_release(qdrant, arango, "a") == stores.ReleaseCounts(1, 4, 2)
    assert stores.count_release(qdrant, arango, "b") == stores.ReleaseCounts(1, 3, 2)
    assert _keys(arango.iter_edges_with_release("a")) == {"R1", "RA"}
    assert _keys(arango.iter_edges_with_release("b")) == {"R1", "RB"}
    assert _keys(arango.iter_entities_tagged("a")) == {"E1", "E2", "E3", "E6"}
    assert _keys(arango.iter_entities()) == {"E1", "E2", "E3", "E4", "E6"}
    assert _keys(arango.iter_edges()) == {"R1", "RA", "RB"}
    assert [len(p) for p in arango.iter_edges(batch=2)] == [2, 1]
    assert arango.collection_names() == {"entities_v3", "relationships_v3"}
    assert set(arango.get_entities(["E1", "nope"])) == {"E1"}
    assert set(arango.get_edges(["R1", "nope"])) == {"R1"}
    ids = [_eid("E1"), _eid("E3"), _eid("E9")]
    assert arango.entity_ids_with_edges(ids) == {_eid("E1"), _eid("E3")}


def test_put_and_delete_many(live):
    _, arango = live
    arango.put_entities([{"_key": "X", "n": 1, "_id": "entities_v3/X", "_rev": "stale"}])
    arango.put_entities([{"_key": "X", "n": 2}, {"_key": "Y"}])  # replace, not merge
    assert arango.get_entities(["X"])["X"]["n"] == 2
    arango.put_edges([{"_key": "e", "_from": _eid("X"), "_to": _eid("Y"), "p": 1}])
    assert arango.get_edges(["e"])["e"]["p"] == 1
    arango.delete_edges(["e", "never"])
    arango.delete_entities(["X", "never"])
    assert arango.get_edges(["e"]) == {} and set(arango.get_entities(["X", "Y"])) == {"Y"}


def test_one_bad_document_fails_the_whole_bulk_put_and_nothing_is_stored(live):
    _, arango = live
    ends = {"_from": _eid("X"), "_to": _eid("Y")}
    with pytest.raises(DocumentInsertError):
        arango.put_edges(
            [{"_key": "e1", **ends}, {"_key": "e2", **ends, "_from": "x"}, {"_key": "e3", **ends}]
        )
    assert arango.edge_count() == 0
    with pytest.raises(DocumentInsertError):
        arango.put_entities([{"_key": "X"}, {"_key": "not a key"}, {"_key": "Y"}])
    assert arango.entity_count() == 0


def test_qdrant_primitives(both):
    qdrant, _ = both
    assert qdrant.vector_size() == 1
    qdrant.ensure_collection(1024, "Cosine", 16, 100)  # existing: kept as is
    assert qdrant.vector_size() == 1
    assert qdrant.count_points_in_release("a") == 1
    (page,) = list(qdrant.scroll_points_in_release("a"))
    assert page[0]["payload"]["release"] == "a" and len(page[0]["vector"]) == 1
    qdrant.delete_points_in_release("a")
    assert qdrant.count_points_in_release("a") == 0
    assert qdrant.count_points_in_release("b") == 1


def test_remove_release_data_end_to_end(both):
    qdrant, arango = both
    before = _state(qdrant, arango)
    counts = stores.remove_release_data("a", qdrant=qdrant, arango=arango)
    assert counts == stores.RemovalCounts(1, 1, 1, 3, 1)
    assert stores.count_release(qdrant, arango, "a") == stores.ReleaseCounts(0, 0, 0)
    assert stores.count_release(qdrant, arango, "b") == stores.ReleaseCounts(1, 3, 2)
    points, entities, edges = _state(qdrant, arango)
    assert set(points) == {str(uuid.uuid5(uuid.NAMESPACE_URL, "b-p1"))} and set(edges) == {
        "R1",
        "RB",
    }
    assert [e["release"] for e in edges["R1"]["provenance"]] == ["b"]
    assert edges["RB"] == before[2]["RB"]
    assert set(entities) == {"E1", "E2", "E4", "E6"}  # E3: only a gone A-only edge held it
    assert entities["E6"]["releases"] == []  # held only by a B edge
    assert entities["E4"] == before[1]["E4"]
    assert stores.remove_release_data("a", qdrant=qdrant, arango=arango) == stores.RemovalCounts(
        0, 0, 0, 0, 0
    )


def test_drop_database_then_again(live):
    name = f"it_scratch_{uuid.uuid4().hex[:8]}"
    _system().create_database(name)
    assert _system().has_database(name)
    restore_ops.drop_database(ARANGO_URL, name, USER, PASSWORD)
    assert not _system().has_database(name)
    restore_ops.drop_database(ARANGO_URL, name, USER, PASSWORD)  # absent: silent no-op


def test_deleting_a_missing_key_is_not_an_error_and_is_not_counted(both):
    _, arango = both
    assert arango.delete_edges(["never-existed"]) == 0
    assert arango.delete_entities(["never-existed", "E4"]) == 1  # error 1202 skipped, E4 counted
    assert arango.delete_entities(["E4"]) == 0


def test_three_releases_drop_a_then_b_removes_the_bare_entity(both):
    qdrant, arango = both
    bundle = _bundle_with_uuid_points("c")
    apply_release_diff(lambda: iter(bundle), "c", qdrant, arango)
    stores.remove_release_data("a", qdrant=qdrant, arango=arango)
    assert arango.get_entities(["E6"])["E6"]["releases"] == []  # kept bare by RB
    counts = stores.remove_release_data("b", qdrant=qdrant, arango=arango)
    assert arango.get_entities(["E6", "E4"]) == {}
    assert counts.entities_deleted == 2
    assert set(arango.get_entities(["E1", "E2"])) == {"E1", "E2"}


def test_a_bare_entity_with_a_surviving_edge_is_kept(both):
    qdrant, arango = both
    bundle = _bundle_with_uuid_points("c")
    apply_release_diff(lambda: iter(bundle), "c", qdrant, arango)
    arango.put_edge("RC", _eid("E6"), _eid("E1"), _edge_doc(["c"]))
    stores.remove_release_data("a", qdrant=qdrant, arango=arango)
    stores.remove_release_data("b", qdrant=qdrant, arango=arango)
    assert arango.get_entities(["E6"])["E6"]["releases"] == []


# --- final review: stores that are not there (F6, F7) ---


def test_counting_deleting_and_scrolling_a_release_in_absent_stores_is_empty():
    """The real 404s (Arango 1228 and 1203, Qdrant's missing collection) read as empty."""
    from arango import ArangoClient
    from qdrant_client import QdrantClient

    tag = uuid.uuid4().hex[:10]
    qdrant = writers.QdrantConsumerWriter(QdrantClient(url=QDRANT_URL), f"it_absent_{tag}")
    no_db = ArangoClient(hosts=ARANGO_URL).db(f"it_absent_{tag}", username=USER, password=PASSWORD)
    absent_db = writers.ArangoConsumerWriter(
        no_db, entities="entities_v3", relationships="relationships_v3"
    )
    _system().create_database(f"it_empty_{tag}")
    try:
        empty = ArangoClient(hosts=ARANGO_URL).db(
            f"it_empty_{tag}", username=USER, password=PASSWORD
        )
        no_collections = writers.ArangoConsumerWriter(
            empty, entities="entities_v3", relationships="relationships_v3"
        )

        for arango in (absent_db, no_collections):
            assert stores.count_release(qdrant, arango, "a") == stores.ReleaseCounts(0, 0, 0)
        qdrant.delete_points_in_release("a")
        assert list(qdrant.scroll_points_in_release("a")) == []
    finally:
        _system().delete_database(f"it_empty_{tag}", ignore_missing=True)


# --- PR 190's final review, carried over: the sweep (R59) and closed cursors (R64) ---


def test_the_removal_sweeps_a_bare_entity_no_edge_touches_and_nothing_else(both):
    qdrant, arango = both
    _put_bare_shapes(arango)
    assert _keys(arango.iter_bare_entities()) == {"BARE", "HELD"}
    assert [len(p) for p in arango.iter_bare_entities(batch=1)] == [1, 1]
    before = _state(qdrant, arango)

    counts = stores.remove_release_data("a", qdrant=qdrant, arango=arango)

    entities = _state(qdrant, arango)[1]
    assert "BARE" not in entities
    for key in ("HELD", "LONE", "PLAIN"):
        assert entities[key] == before[1][key]
    assert counts.entities_deleted == 2  # E3 and BARE


def test_the_sweep_selection_reads_each_page_and_picks_only_what_nothing_keeps(both, monkeypatch):
    qdrant, arango = both
    _put_bare_shapes(arango)
    before = _state(qdrant, arango)
    monkeypatch.setattr(stores, "ARANGO_BATCH", 1)

    pages = [([e["_key"] for e in page], keys) for page, keys in stores.sweep_pages(arango, "a")]

    assert sorted(pages) == [(["BARE"], ["BARE"]), (["HELD"], [])]  # HELD has b's edge RH
    assert _state(qdrant, arango) == before  # it only reads


def test_a_walk_stopped_early_closes_its_cursor_on_the_server(live, monkeypatch):
    """More rows than one server batch, so the server keeps a cursor between batches."""
    from arango.cursor import Cursor

    _, arango = live
    arango.put_entities([{"_key": f"K{n:04d}", "releases": ["a"]} for n in range(1500)])
    closed = []
    real_close = Cursor.close

    def spy(self, ignore_missing=False):
        result = real_close(self, ignore_missing=ignore_missing)
        closed.append(result)
        return result

    monkeypatch.setattr(Cursor, "close", spy)

    walk = arango.iter_entities_tagged("a", batch=10)
    assert len(next(walk)) == 10
    walk.close()
    assert closed == [True]  # the server still held the rest of the result, and freed it

    assert sum(len(page) for page in arango.iter_entities_tagged("a")) == 1500
    assert len(closed) == 2 and closed[1] in (False, None)  # already gone: no error
