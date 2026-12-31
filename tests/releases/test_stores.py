"""Tests for consumer.releases.stores and the release-aware writer primitives.

Every behaviour runs against BOTH the in-memory fakes and the real writers (on the fake
client / fake database), so a fake that drifts from the real adapter fails here.
"""

import copy

import httpx
import pytest
from arango.exceptions import ArangoServerError
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from consumer import lexical_index, restore_ops, writers
from consumer.releases import stores
from embeddington.apply.apply_release import apply_release_diff
from embeddington.errors import EmbeddingtonError, RecordError
from tests.apply.test_apply_release import _bundle, _entry
from tests.conftest import FakeArango, FakeQdrant
from tests.consumer.conftest import FakeArangoDb, FakeQdrantClient

CANARY = "CANARY-not-a-real-password"


def _fake_pair():
    return FakeQdrant(), FakeArango()


def _real_pair():
    db = FakeArangoDb()
    for name in ("entities_v2", "relationships_v2"):  # a v3 database holds only the v3 pair
        del db.collections[name]
    qdrant = writers.QdrantConsumerWriter(FakeQdrantClient(), "technology")
    arango = writers.ArangoConsumerWriter(
        db, entities="entities_v3", relationships="relationships_v3"
    )
    return qdrant, arango


@pytest.fixture(params=["fake", "real"])
def pair(request):
    """(qdrant, arango) writers, once as fakes and once as the real adapters."""
    return _fake_pair() if request.param == "fake" else _real_pair()


def _eid(key):
    return f"entities_v3/{key}"


def _entity_doc(key, releases):
    return {
        "name": key,
        "type": "Thing",
        "releases": list(releases),
        "name_variants": [key.lower()],
        "source_documents": [f"{r}/doc.md" for r in releases],
    }


def _edge_doc(releases):
    return {"predicate": "USES", "provenance": [_entry(r) for r in releases]}


def _put_extras(arango):
    """Shapes beyond the shared bundle: an A-only edge, a B-only edge, and the order traps.

    E3 (tagged a) is touched only by the A-only edge RA. E6 (tagged a) is touched only by
    the B-only edge RB. E4 (tagged b) is touched by RB as well.
    """
    for key, rels in (("E3", ["a"]), ("E4", ["b"]), ("E6", ["a"])):
        arango.put_entity(key, _entity_doc(key, rels))
    arango.put_edge("RA", _eid("E1"), _eid("E3"), _edge_doc(["a"]))
    arango.put_edge("RB", _eid("E6"), _eid("E4"), _edge_doc(["b"]))


@pytest.fixture
def both(pair):
    qdrant, arango = pair
    for release in ("a", "b"):
        apply_release_diff(lambda r=release: iter(_bundle(r)), release, qdrant, arango)
    _put_extras(arango)
    return qdrant, arango


def _strip(doc):
    return {k: v for k, v in doc.items() if k not in ("_id", "_rev")}


def _state(qdrant, arango):
    """A comparable, backend-neutral picture of both stores."""
    points = {}
    for release in ("a", "b"):
        for page in qdrant.scroll_points_in_release(release):
            points.update({p["id"]: (p["vector"], p["payload"]) for p in page})
    entities = {d["_key"]: _strip(d) for page in arango.iter_entities() for d in page}
    edges = {d["_key"]: _strip(d) for page in arango.iter_edges() for d in page}
    return copy.deepcopy((points, entities, edges))


def _keys(batches):
    return {d["_key"] for page in batches for d in page}


# --- counts and reads ---


def test_counts_per_release(both):
    qdrant, arango = both
    assert stores.count_release(qdrant, arango, "a") == stores.ReleaseCounts(1, 4, 2)
    assert stores.count_release(qdrant, arango, "b") == stores.ReleaseCounts(1, 3, 2)
    assert stores.count_release(qdrant, arango, "nope") == stores.ReleaseCounts(0, 0, 0)


# --- whether a release is gone from the stores ---


def test_a_release_held_whole_is_not_emptied(both):
    qdrant, arango = both
    assert not stores.emptied(qdrant, arango, "a")
    assert not stores.emptied(qdrant, arango, "b")


def test_a_release_gone_from_either_store_is_emptied_and_the_other_one_is_not(both):
    qdrant, arango = both
    qdrant.delete_points_in_release("a")
    assert stores.emptied(qdrant, arango, "a") and not stores.emptied(qdrant, arango, "b")
    stores.remove_release_data("b", qdrant=qdrant, arango=arango)
    qdrant.upsert_points([("again", [1.0], {"release": "b"})])
    assert stores.emptied(qdrant, arango, "b")  # its points are there, its graph isn't


def _held_by_both():
    qdrant, arango = _real_pair()
    qdrant.upsert_points([("p", [1.0], {"release": "a"})])
    arango.put_entity("E1", _entity_doc("E1", ["a"]))
    assert not stores.emptied(qdrant, arango, "a")
    return qdrant, arango


def _no_collection(qdrant, _arango):
    qdrant._client.exists = False


def _no_database(_qdrant, arango):
    arango._db.db_exists = False


def _no_entities_collection(_qdrant, arango):
    del arango._db.collections["entities_v3"]


@pytest.mark.parametrize("lose", [_no_collection, _no_database, _no_entities_collection])
def test_a_store_without_its_collection_or_database_holds_nothing(lose):
    qdrant, arango = _held_by_both()
    lose(qdrant, arango)
    assert stores.emptied(qdrant, arango, "a")


@pytest.mark.parametrize("status", [401, 403, 500, 503])
@pytest.mark.parametrize("points", ["there", "gone"])
def test_an_arango_that_says_no_is_never_an_emptied_release(status, points):
    """Also with nothing in Qdrant: a store that can't answer makes the whole answer unknown."""
    qdrant, arango = _held_by_both()
    if points == "gone":
        qdrant._client.points.clear()
    arango._db.server_error = (11, "no", status)
    with pytest.raises(ArangoServerError):
        stores.emptied(qdrant, arango, "a")


@pytest.mark.parametrize("asked", ["collection_exists", "scroll"])
@pytest.mark.parametrize(
    "error",
    [
        UnexpectedResponse(503, "", b"starting", httpx.Headers()),
        UnexpectedResponse(401, "", b"no key", httpx.Headers()),
        ResponseHandlingException(ConnectionRefusedError("refused")),
        ResponseHandlingException(httpx.ReadTimeout("late")),
    ],
    ids=["starting", "refuses-the-key", "refused", "late"],
)
def test_a_qdrant_that_does_not_answer_is_never_an_emptied_release(monkeypatch, asked, error):
    qdrant, arango = _held_by_both()

    def fail(*_a, **_k):
        raise error

    monkeypatch.setattr(qdrant._client, asked, fail)
    with pytest.raises(type(error)):
        stores.emptied(qdrant, arango, "a")


def test_the_question_reads_one_record_of_each_store_and_closes_its_cursor(monkeypatch):
    qdrant, arango = _held_by_both()
    qdrant.upsert_points([(f"q{i}", [1.0], {"release": "a"}) for i in range(5)])
    pages, scroll = [], qdrant._client.scroll

    def counted(*args, **how):
        found = scroll(*args, **how)
        pages.append((len(found[0]), how.get("with_payload"), how.get("with_vectors")))
        return found

    monkeypatch.setattr(qdrant._client, "scroll", counted)
    monkeypatch.setattr(qdrant._client, "count", lambda *_a, **_k: pytest.fail("a full count"))
    aql = arango._db.aql
    before = aql.opened
    assert not stores.emptied(qdrant, arango, "a")
    assert pages == [(1, False, False)]
    assert (aql.opened - before, aql.closed) == (1, aql.opened)
    assert "LIMIT 1 " in writers._AQL_HAS_ENTITY_TAGGED


def test_whether_the_stores_hold_anything_of_a_release(pair):
    qdrant, arango = pair
    assert not stores.holds_any(qdrant, arango, "a")
    qdrant.upsert_points([("p", [1.0], {"release": "a"})])
    assert stores.holds_any(qdrant, arango, "a") and not stores.holds_any(qdrant, arango, "b")
    arango.put_entity("E9", _entity_doc("E9", ["b"]))
    assert stores.holds_any(qdrant, arango, "b")


def test_delete_points_in_release_leaves_the_other_release(both):
    qdrant, _ = both
    qdrant.delete_points_in_release("a")
    assert qdrant.count_points_in_release("a") == 0
    assert qdrant.count_points_in_release("b") == 1


def test_scroll_points_pages_and_shapes(pair):
    qdrant, _ = pair
    pts = [(f"p{i}", [float(i)], {"release": "a", "filename": f"f{i}"}) for i in range(5)]
    qdrant.upsert_points(pts + [("other", [9.0], {"release": "b"})], batch=2)
    pages = list(qdrant.scroll_points_in_release("a", batch=2))
    assert [len(p) for p in pages] == [2, 2, 1]
    assert pages[0][0] == {"id": "p0", "vector": [0.0], "payload": pts[0][2]}
    assert {p["id"] for page in pages for p in page} == {f"p{i}" for i in range(5)}
    assert list(qdrant.scroll_points_in_release("none")) == []


def test_iter_edges_with_release_yields_shared_and_own_only(both):
    _, arango = both
    assert _keys(arango.iter_edges_with_release("a")) == {"R1", "RA"}
    assert _keys(arango.iter_edges_with_release("b")) == {"R1", "RB"}
    assert _keys(arango.iter_entities_tagged("a")) == {"E1", "E2", "E3", "E6"}
    assert arango.count_edges_with_release("a") == 2
    assert arango.count_entities_tagged("b") == 3


def test_iteration_pages_by_batch(both):
    _, arango = both
    assert [len(p) for p in arango.iter_edges(batch=2)] == [2, 1]
    assert _keys(arango.iter_entities()) == {"E1", "E2", "E3", "E4", "E6"}


def test_get_put_delete_many(pair):
    _, arango = pair
    arango.put_entities([{"_key": "X", "n": 1, "_id": "z/X", "_rev": "r"}, {"_key": "Y", "n": 2}])
    got = arango.get_entities(["X", "Y", "missing"])
    assert set(got) == {"X", "Y"} and got["X"]["n"] == 1
    arango.put_entities([{"_key": "X", "n": 9}])  # replace, not merge
    assert arango.get_entities(["X"])["X"]["n"] == 9
    arango.put_edges([{"_key": "e", "_from": _eid("X"), "_to": _eid("Y"), "p": 1}])
    assert arango.get_edges(["e"])["e"]["_from"] == _eid("X")
    assert arango.entity_ids_with_edges([_eid("X"), _eid("Y"), _eid("Z")]) == {
        _eid("X"),
        _eid("Y"),
    }
    assert arango.delete_edges(["e", "never-existed"]) == 1  # counts what was deleted
    assert arango.delete_entities(["X", "never-existed"]) == 1
    assert arango.get_edges(["e"]) == {} and set(arango.get_entities(["X", "Y"])) == {"Y"}
    assert arango.delete_edges([]) == 0
    arango.put_entities([])


def test_collection_names(pair):
    _, arango = pair
    assert arango.collection_names() == {"entities_v3", "relationships_v3"}


def test_collection_names_reports_every_collection_the_database_holds():
    fake_q, fake_a = _fake_pair()
    fake_a.extra_collections.add("scratch")
    _, real = _real_pair()
    real._db.collections["scratch"] = {}
    assert (
        fake_a.collection_names()
        == real.collection_names()
        == {
            "entities_v3",
            "relationships_v3",
            "scratch",
        }
    )


def test_collection_names_of_an_absent_database_is_empty():
    """A fresh install has no live database yet; that reads as "no collections"."""
    db = FakeArangoDb()
    db.db_exists = False
    arango = writers.ArangoConsumerWriter(
        db, entities="entities_v3", relationships="relationships_v3"
    )
    assert arango.collection_names() == set()


def test_collection_names_propagates_a_real_failure():
    """A 401 or a 503 is not an empty database and must not read as one."""
    db = FakeArangoDb()
    db.server_error = (11, "not authorized", 401)
    arango = writers.ArangoConsumerWriter(
        db, entities="entities_v3", relationships="relationships_v3"
    )
    with pytest.raises(Exception, match="not authorized"):
        arango.collection_names()


def test_collection_names_skips_system_collections():
    class _WithSystem(dict):
        def __call__(self):
            return [{"name": n, "system": n.startswith("_")} for n in ["_graphs", *self]]

    db = FakeArangoDb()
    db.collections = _WithSystem({"entities_v3": {}, "relationships_v3": {}})
    arango = writers.ArangoConsumerWriter(
        db, entities="entities_v3", relationships="relationships_v3"
    )
    assert arango.collection_names() == {"entities_v3", "relationships_v3"}


def test_ensure_collection_never_drops_and_reports_size(pair):
    qdrant, _ = pair
    if hasattr(qdrant, "_client"):
        qdrant._client.exists = False  # a fresh install: no collection yet
    assert qdrant.vector_size() is None
    qdrant.ensure_collection(8, "Cosine", 16, 100)
    qdrant.upsert_points([("p", [0.0] * 8, {"release": "a"})])
    qdrant.ensure_collection(1024, "Cosine", 16, 100)  # different config: a no-op
    assert qdrant.count_points_in_release("a") == 1
    assert qdrant.vector_size() == 8


def test_vector_size_is_none_for_a_missing_collection():
    client = FakeQdrantClient()
    client.exists = False
    assert writers.QdrantConsumerWriter(client, "technology").vector_size() is None
    assert writers.QdrantConsumerWriter(client, "technology").count_points_in_release("a") == 0


# --- remove_release_data ---


def test_remove_release_data_leaves_b_whole(both):
    qdrant, arango = both
    before = _state(qdrant, arango)
    counts = stores.remove_release_data("a", qdrant=qdrant, arango=arango)
    assert counts == stores.RemovalCounts(
        points=1, edges_trimmed=1, edges_deleted=1, entities_untagged=3, entities_deleted=1
    )
    assert stores.count_release(qdrant, arango, "a") == stores.ReleaseCounts(0, 0, 0)
    assert stores.count_release(qdrant, arango, "b") == stores.ReleaseCounts(1, 3, 2)
    points, entities, edges = _state(qdrant, arango)
    assert points == {k: v for k, v in before[0].items() if k == "b-p1"}
    assert set(edges) == {"R1", "RB"}
    assert [e["release"] for e in edges["R1"]["provenance"]] == ["b"]
    assert edges["RB"] == before[2]["RB"]
    assert set(entities) == {"E1", "E2", "E4", "E6"}
    assert entities["E4"] == before[1]["E4"]


def test_entity_kept_only_by_another_releases_edge_has_empty_releases(both):
    qdrant, arango = both
    stores.remove_release_data("a", qdrant=qdrant, arango=arango)
    e6 = arango.get_entities(["E6"])["E6"]
    assert e6["releases"] == []


def test_entity_touched_only_by_a_gone_edge_is_deleted(both):
    """E3 is held only by the A-only edge RA: has_edges must be read AFTER that edge is gone."""
    qdrant, arango = both
    stores.remove_release_data("a", qdrant=qdrant, arango=arango)
    assert arango.get_entities(["E3"]) == {}


def test_remove_release_data_is_repeatable(both):
    qdrant, arango = both
    stores.remove_release_data("a", qdrant=qdrant, arango=arango)
    again = stores.remove_release_data("a", qdrant=qdrant, arango=arango)
    assert again == stores.RemovalCounts(0, 0, 0, 0, 0)


def test_remove_release_data_of_a_missing_release_changes_nothing(both):
    qdrant, arango = both
    before = _state(qdrant, arango)
    assert stores.remove_release_data("zz", qdrant=qdrant, arango=arango).points == 0
    assert _state(qdrant, arango) == before


def test_remove_release_data_propagates_a_malformed_edge(both):
    qdrant, arango = both
    bad = {"predicate": "USES", "provenance": ["not-a-dict", {"release": "a"}]}
    arango.put_edge("BAD", _eid("E1"), _eid("E2"), bad)
    with pytest.raises(RecordError):
        stores.remove_release_data("a", qdrant=qdrant, arango=arango)


def test_a_failing_delete_raises_instead_of_being_ignored():
    db = FakeArangoDb()
    arango = writers.ArangoConsumerWriter(
        db, entities="entities_v3", relationships="relationships_v3"
    )
    arango.put_entities([{"_key": "SECRET-DOC", "name": "payload-text"}])
    db.delete_error_code = 1200  # a write conflict, not "not found"
    with pytest.raises(writers.StoreWriteError) as err:
        arango.delete_entities(["SECRET-DOC"])
    assert "entities_v3" in str(err.value) and "1200" in str(err.value)
    assert "payload-text" not in str(err.value) and "SECRET-DOC" not in str(err.value)
    assert isinstance(err.value, EmbeddingtonError)
    with pytest.raises(writers.StoreWriteError):
        arango.delete_edges(["x"])
    assert "SECRET-DOC" in db.collections["entities_v3"]  # nothing was claimed deleted


def test_remove_counts_only_what_was_deleted(both):
    qdrant, arango = both
    counts = stores.remove_release_data("a", qdrant=qdrant, arango=arango)
    assert counts.edges_deleted == 1 and counts.entities_deleted == 1


def _add_release_c(qdrant, arango):
    apply_release_diff(lambda: iter(_bundle("c")), "c", qdrant, arango)
    arango.put_edge("RC", _eid("E6"), _eid("E1"), _edge_doc(["c"]))


def test_dropping_the_edge_that_kept_an_entity_deletes_the_bare_entity(both):
    """a, b, c held. Drop a: E6 is kept bare by RB. Drop b: RB goes, so E6 must go too."""
    qdrant, arango = both
    apply_release_diff(lambda: iter(_bundle("c")), "c", qdrant, arango)
    stores.remove_release_data("a", qdrant=qdrant, arango=arango)
    assert arango.get_entities(["E6"])["E6"]["releases"] == []
    counts = stores.remove_release_data("b", qdrant=qdrant, arango=arango)
    assert arango.get_entities(["E6", "E4"]) == {}
    assert counts.entities_deleted == 2  # E4 (tagged b) and the bare E6
    assert set(arango.get_entities(["E1", "E2"])) == {"E1", "E2"}


def test_a_bare_entity_still_touched_by_a_surviving_edge_is_kept(both):
    qdrant, arango = both
    _add_release_c(qdrant, arango)
    stores.remove_release_data("a", qdrant=qdrant, arango=arango)
    stores.remove_release_data("b", qdrant=qdrant, arango=arango)  # RB gone, RC still touches E6
    assert arango.get_entities(["E6"])["E6"]["releases"] == []


@pytest.mark.parametrize("make", [_fake_pair, _real_pair], ids=["fake", "real"])
@pytest.mark.parametrize("batch", [1, 2])
def test_the_orphan_pass_fetches_its_candidates_in_batches(monkeypatch, make, batch):
    """Dropping b after a: the ends of b's deleted edges (E1, E2, E4, E6) are the candidates."""

    def run(size):
        qdrant, arango = make()
        for release in ("a", "b"):
            apply_release_diff(lambda r=release: iter(_bundle(r)), release, qdrant, arango)
        _put_extras(arango)
        stores.remove_release_data("a", qdrant=qdrant, arango=arango)
        asked = []
        real = arango.get_entities

        def spy(keys):
            asked.append(list(keys))
            return real(keys)

        arango.get_entities = spy
        with monkeypatch.context() as m:
            if size is not None:
                m.setattr(stores, "ARANGO_BATCH", size, raising=False)
            counts = stores.remove_release_data("b", qdrant=qdrant, arango=arango)
        return counts, _state(qdrant, arango), asked

    whole, batched = run(None), run(batch)

    assert batched[:2] == whole[:2]  # the same removal, the same stores
    assert whole[0].entities_deleted == 4  # E1, E2 and E4 (tagged b), and the bare E6
    assert max(len(keys) for keys in whole[2]) > batch  # unbatched, one call asks for more
    assert all(len(keys) <= batch for keys in batched[2])
    assert sorted(k for keys in batched[2] for k in keys) == sorted(
        k for keys in whole[2] for k in keys
    )


def test_count_release_on_stores_that_are_not_there_is_zero():
    from tests.consumer.conftest import FakeArangoDb, FakeQdrantClient

    qclient, db = FakeQdrantClient(), FakeArangoDb()
    qclient.exists, db.db_exists = False, False
    qdrant = writers.QdrantConsumerWriter(qclient, "technology")
    arango = writers.ArangoConsumerWriter(
        db, entities="entities_v3", relationships="relationships_v3"
    )

    assert stores.count_release(qdrant, arango, "a") == stores.ReleaseCounts(0, 0, 0)


# --- fake/real parity on the same inputs ---


def test_fake_and_real_agree_after_the_same_removal():
    results = []
    for make in (_fake_pair, _real_pair):
        qdrant, arango = make()
        for release in ("a", "b"):
            apply_release_diff(lambda r=release: iter(_bundle(r)), release, qdrant, arango)
        _put_extras(arango)
        counts = stores.remove_release_data("a", qdrant=qdrant, arango=arango)
        results.append((counts, _state(qdrant, arango)))
    assert results[0] == results[1]


# --- StoreEndpoints ---


def test_store_endpoints_hide_the_password():
    ep = stores.StoreEndpoints("http://q", "technology", "http://a", "db", "root", CANARY, "v3")
    assert CANARY not in repr(ep) and CANARY not in str(ep)
    assert "password='***'" in repr(ep) and "db" in repr(ep)
    with pytest.raises(AttributeError):
        ep.password = "x"  # frozen


# --- payload indexes ---


def _mock_client(monkeypatch, handler):
    monkeypatch.setattr(
        lexical_index, "_client", lambda t: httpx.Client(transport=httpx.MockTransport(handler))
    )


def test_ensure_filename_index_puts_a_keyword_index(monkeypatch):
    seen = {}

    def handler(req):
        seen["method"], seen["path"], seen["body"] = req.method, req.url.path, req.read()
        return httpx.Response(200, json={"result": {}})

    _mock_client(monkeypatch, handler)
    lexical_index.ensure_filename_index("http://q:6333", "technology")
    assert seen["method"] == "PUT" and seen["path"] == "/collections/technology/index"
    assert b'"field_name":"filename"' in seen["body"].replace(b" ", b"")
    assert b'"keyword"' in seen["body"]


def test_ensure_filename_index_tolerates_409_and_raises_otherwise(monkeypatch):
    _mock_client(monkeypatch, lambda req: httpx.Response(409))
    lexical_index.ensure_filename_index("http://q", "c")
    _mock_client(monkeypatch, lambda req: httpx.Response(500, text="boom"))
    with pytest.raises(lexical_index.LexicalIndexError):
        lexical_index.ensure_filename_index("http://q", "c")


def test_ensure_payload_indexes_reports_both_fields(monkeypatch):
    fields = []

    def handler(req):
        fields.append(req.read())
        return httpx.Response(200)

    _mock_client(monkeypatch, handler)
    ep = stores.StoreEndpoints("http://q", "technology", "http://a", "db", "root", CANARY, "v3")
    assert stores.ensure_payload_indexes(ep) == {"release": "ensured", "filename": "ensured"}
    assert any(b"release" in f for f in fields) and any(b"filename" in f for f in fields)


# --- restore_ops ---


def test_restore_arango_dump_import_data_false_adds_the_flag(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(
        restore_ops, "_run_without_leaking_secrets", lambda cmd, **k: seen.append(cmd)
    )
    restore_ops.restore_arango_dump("http://a:8529", "db", "root", CANARY, tmp_path)
    restore_ops.restore_arango_dump(
        "http://a:8529", "db", "root", CANARY, tmp_path, import_data=False
    )
    default, structure_only = seen
    assert "--import-data" not in default
    i = structure_only.index("--import-data")
    assert structure_only[i : i + 2] == ["--import-data", "false"]
    assert structure_only.index("--input-directory") > i


class _FakeArangoClient:
    """Records which database is opened and what is dropped, and from where."""

    instances = []

    def __init__(self, hosts, **_options):
        self.hosts = hosts
        self.opened = []
        self.dropped = []
        _FakeArangoClient.instances.append(self)

    def db(self, name, username, password):
        self.opened.append(name)
        client = self

        class _Sys:
            def delete_database(self, db, ignore_missing=False):
                client.dropped.append((name, db, ignore_missing))

        return _Sys()


def test_drop_database_drops_exactly_the_named_database_through_system(monkeypatch):
    import arango

    _FakeArangoClient.instances = []
    monkeypatch.setattr(arango, "ArangoClient", _FakeArangoClient)
    restore_ops.drop_database("http://a:8529", "staging_db", "root", CANARY)
    (client,) = _FakeArangoClient.instances
    assert client.opened == ["_system"]
    assert client.dropped == [("_system", "staging_db", True)]


def test_drop_database_of_an_absent_database_is_silent(monkeypatch):
    import arango

    class _Absent(_FakeArangoClient):
        def db(self, name, username, password):
            class _Sys:
                def delete_database(self, db, ignore_missing=False):
                    assert ignore_missing is True  # the real driver then returns False

            return _Sys()

    monkeypatch.setattr(arango, "ArangoClient", _Absent)
    assert restore_ops.drop_database("http://a:8529", "gone", "root", CANARY) is None


@pytest.mark.parametrize("bad", ["_system", ""])
def test_drop_database_refuses_system_and_empty(monkeypatch, bad):
    import arango

    _FakeArangoClient.instances = []
    monkeypatch.setattr(arango, "ArangoClient", _FakeArangoClient)
    with pytest.raises(ValueError):
        restore_ops.drop_database("http://a:8529", bad, "root", CANARY)
    assert _FakeArangoClient.instances == []


def test_upsert_points_is_unchanged_and_fakes_match(pair):
    qdrant, _ = pair
    qdrant.upsert_points(iter([("p1", [0.1], {"release": "a"}), ("p1", [0.9], {"release": "a"})]))
    (page,) = list(qdrant.scroll_points_in_release("a"))
    assert page == [{"id": "p1", "vector": [0.9], "payload": {"release": "a"}}]


def test_aql_always_binds_values(pair):
    """The writer's statements carry no value: the fake database only runs its constants."""
    _, arango = pair
    if isinstance(arango, writers.ArangoConsumerWriter):
        for text in (
            writers._AQL_EDGES_WITH_RELEASE,
            writers._AQL_ENTITIES_TAGGED,
            writers._AQL_IDS_WITH_EDGES,
            writers._AQL_BY_KEYS,
        ):
            assert "@" in text and "'" not in text and '"' not in text


# --- the drop preview's surviving-edge query (R3) ---


def test_entity_ids_with_edges_excluding_leaves_out_the_named_edges(pair):
    """Which entities an edge still touches once some edges are gone; fake and real agree."""
    _, arango = pair
    x, y, z, w = (_eid(k) for k in "XYZW")
    arango.put_edges([{"_key": "e1", "_from": x, "_to": y}, {"_key": "e2", "_from": y, "_to": z}])
    ids = [x, y, z, w]
    assert arango.entity_ids_with_edges_excluding(ids, []) == {x, y, z}
    assert arango.entity_ids_with_edges_excluding(ids, []) == arango.entity_ids_with_edges(ids)
    assert arango.entity_ids_with_edges_excluding(ids, ["e1"]) == {y, z}
    assert arango.entity_ids_with_edges_excluding(ids, ["e2", "never-existed"]) == {x, y}
    assert arango.entity_ids_with_edges_excluding(ids, ["e1", "e2"]) == set()
    assert arango.entity_ids_with_edges_excluding([], ["e1"]) == set()
    assert arango.entity_ids_with_edges_excluding([x], ["e2"]) == {x}  # e2 does not touch x


def test_entity_ids_with_edges_excluding_binds_its_values():
    fake_arango_db = FakeArangoDb()
    seen = []
    real = fake_arango_db.aql.execute

    def spy(query, bind_vars=None, **kw):
        seen.append((query, dict(bind_vars)))
        return real(query, bind_vars=bind_vars, **kw)

    fake_arango_db.aql.execute = spy
    arango = writers.ArangoConsumerWriter(
        fake_arango_db, entities="entities_v3", relationships="relationships_v3"
    )
    arango.entity_ids_with_edges_excluding([_eid("k")], ["e'; DROP"])
    ((query, bind),) = seen
    assert "DROP" not in query and "'" not in query
    assert bind == {"@col": "relationships_v3", "ids": [_eid("k")], "skip": ["e'; DROP"]}


# --- PR 190's final review, carried over: bare entities with no edge are swept (R59) ---


def _put_bare_shapes(arango):
    """Four entities beside the shared bundle, only one of which a removal may delete.

    BARE has an empty ``releases`` list and no edge: what a killed drop can leave behind.
    HELD has an empty list and an edge of b's; LONE holds b and has no edge; PLAIN has no
    ``releases`` list at all.
    """
    arango.put_entity("BARE", _entity_doc("BARE", []))
    arango.put_entity("HELD", _entity_doc("HELD", []))
    arango.put_edge("RH", _eid("HELD"), _eid("E4"), _edge_doc(["b"]))
    arango.put_entity("LONE", _entity_doc("LONE", ["b"]))
    arango.put_entity("PLAIN", {"name": "PLAIN", "type": "Thing"})


def test_iter_bare_entities_yields_only_entities_with_an_empty_releases_list(both):
    _, arango = both
    _put_bare_shapes(arango)

    assert _keys(arango.iter_bare_entities()) == {"BARE", "HELD"}
    assert [len(p) for p in arango.iter_bare_entities(batch=1)] == [1, 1]


def test_the_removal_sweeps_a_bare_entity_no_edge_touches_and_nothing_else(both):
    qdrant, arango = both
    _put_bare_shapes(arango)
    before = _state(qdrant, arango)

    counts = stores.remove_release_data("a", qdrant=qdrant, arango=arango)

    entities = _state(qdrant, arango)[1]
    assert "BARE" not in entities
    for key in ("HELD", "LONE", "PLAIN"):  # an edge, a release, or no releases list at all
        assert entities[key] == before[1][key]
    assert counts.entities_deleted == 2  # E3 (tagged a, its only edge gone) and BARE


@pytest.mark.parametrize("make", [_fake_pair, _real_pair], ids=["fake", "real"])
@pytest.mark.parametrize("batch", [1, 2])
def test_the_sweep_reads_bare_entities_in_batches(monkeypatch, make, batch):
    def run(size):
        qdrant, arango = make()
        for release in ("a", "b"):
            apply_release_diff(lambda r=release: iter(_bundle(r)), release, qdrant, arango)
        _put_extras(arango)
        for key in ("B1", "B2", "B3"):
            arango.put_entity(key, _entity_doc(key, []))
        _put_bare_shapes(arango)
        pages, asked, sweeping = [], [], []
        real_iter, real_touched = arango.iter_bare_entities, arango.entity_ids_with_edges

        def iter_spy(batch=1000):
            sweeping.append(True)  # the sweep runs last: every edge check from here is its own
            for page in real_iter(batch):
                pages.append(len(page))
                yield page

        def touched_spy(ids):
            if sweeping:
                asked.append(list(ids))
            return real_touched(ids)

        arango.iter_bare_entities = iter_spy
        arango.entity_ids_with_edges = touched_spy
        with monkeypatch.context() as m:
            if size is not None:
                m.setattr(stores, "ARANGO_BATCH", size)
            counts = stores.remove_release_data("a", qdrant=qdrant, arango=arango)
        return counts, _state(qdrant, arango), pages, asked

    whole, batched = run(None), run(batch)

    assert batched[:2] == whole[:2]  # the same removal, the same stores
    assert whole[0].entities_deleted == 5  # E3, and the bare B1, B2, B3 and BARE
    assert max(whole[2]) > batch and all(n <= batch for n in batched[2])
    assert batched[3] and all(len(ids) <= batch for ids in batched[3])  # its edge checks too


# --- task 8b fix round: the sweep's choice is made in one place (R22b, R59) ---


def test_the_sweep_selection_reads_each_page_and_picks_only_what_nothing_keeps(both, monkeypatch):
    qdrant, arango = both
    _put_bare_shapes(arango)
    before = _state(qdrant, arango)
    monkeypatch.setattr(stores, "ARANGO_BATCH", 1)

    pages = [([e["_key"] for e in page], keys) for page, keys in stores.sweep_pages(arango, "a")]

    assert sorted(pages) == [(["BARE"], ["BARE"]), (["HELD"], [])]  # HELD has b's edge RH
    assert _state(qdrant, arango) == before  # it only reads
