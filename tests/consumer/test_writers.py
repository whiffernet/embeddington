import json

import pytest
from arango import ArangoClient
from arango.exceptions import ArangoServerError
from arango.http import HTTPClient
from arango.response import Response
from qdrant_client import models as qmodels

from consumer import writers
from embeddington.apply import apply_diff
from embeddington.format import records


def test_qdrant_writer_upsert_and_delete(fake_qdrant_client):
    w = writers.QdrantConsumerWriter(fake_qdrant_client, collection="technology")
    w.upsert_point("p1", [0.1, 0.2], {"filename": "a.md"})
    assert fake_qdrant_client.points["p1"] == {
        "vector": [0.1, 0.2],
        "payload": {"filename": "a.md"},
    }
    w.delete_point("p1")
    assert "p1" not in fake_qdrant_client.points


def test_qdrant_writer_delete_by_filename(fake_qdrant_client):
    w = writers.QdrantConsumerWriter(fake_qdrant_client, collection="technology")
    w.upsert_point("p1", [0.1], {"filename": "a.md"})
    w.upsert_point("p2", [0.2], {"filename": "b.md"})
    w.delete_points_by_filename("a.md")
    assert set(fake_qdrant_client.points) == {"p2"}


def test_arango_writer_upsert_entity_and_edge_persists_predicate(fake_arango_db):
    w = writers.ArangoConsumerWriter(fake_arango_db)
    w.upsert_entity("E1", {"name": "CMDB", "type": "Feature"})
    assert fake_arango_db.collections["entities_v2"]["E1"]["name"] == "CMDB"
    w.upsert_edge(
        "R1",
        "entities_v2/E1",
        "entities_v2/E2",
        {"predicate": "USES", "source_document": "a.md"},
    )
    stored = fake_arango_db.collections["relationships_v2"]["R1"]
    assert stored["_from"] == "entities_v2/E1" and stored["_to"] == "entities_v2/E2"
    assert stored["predicate"] == "USES"  # I1: predicate persisted via doc


def test_apply_diff_through_real_writers(fake_qdrant_client, fake_arango_db):
    qw = writers.QdrantConsumerWriter(fake_qdrant_client, collection="technology")
    aw = writers.ArangoConsumerWriter(fake_arango_db)
    bundle = [
        records.header("1.0", "a1", "b2", points=1, entities=1, edges=1),
        records.point_upsert("p1", [0.1], {"filename": "a.md"}),
        records.entity_upsert("E1", {"name": "CMDB"}),
        records.edge_upsert(
            "R1", "entities_v2/E1", "entities_v2/E2", "USES", {"predicate": "USES"}
        ),
    ]
    apply_diff.apply_diff(bundle, qw, aw)
    assert "p1" in fake_qdrant_client.points
    assert "E1" in fake_arango_db.collections["entities_v2"]
    assert fake_arango_db.collections["relationships_v2"]["R1"]["predicate"] == "USES"


def test_point_count_returns_zero_when_collection_missing(fake_qdrant_client):
    # Upsert first, then flip to "missing". If the collection_exists() guard in
    # point_count() were ever removed, the fake's count() would raise (matching the
    # real client) instead of coincidentally returning 0, so this pins the guard.
    qw = writers.QdrantConsumerWriter(fake_qdrant_client, "technology")
    qw.upsert_point("p1", [0.1], {"filename": "a.md"})
    qw.upsert_point("p2", [0.2], {"filename": "b.md"})
    fake_qdrant_client.exists = False
    assert qw.point_count() == 0


def test_point_count_returns_number_of_points(fake_qdrant_client):
    qw = writers.QdrantConsumerWriter(fake_qdrant_client, "technology")
    qw.upsert_point("p1", [0.1], {"filename": "a.md"})
    qw.upsert_point("p2", [0.2], {"filename": "b.md"})
    assert qw.point_count() == 2


def test_collection_property_exposes_name(fake_qdrant_client):
    assert writers.QdrantConsumerWriter(fake_qdrant_client, "technology").collection == "technology"


def test_arango_writer_defaults_to_v2_collections_byte_identical(fake_arango_db):
    """Absent kg_schema -> v2, and that default must be exactly today's behavior:
    no entities/relationships kwargs at all still lands in entities_v2/relationships_v2."""
    w = writers.ArangoConsumerWriter(fake_arango_db)
    w.upsert_entity("E1", {"name": "CMDB"})
    assert fake_arango_db.collections["entities_v2"]["E1"]["name"] == "CMDB"
    assert "E1" not in fake_arango_db.collections["entities_v3"]


def test_arango_writer_targets_resolved_v3_collections(fake_arango_db):
    from embeddington.apply import schema_names

    names = schema_names.resolve_schema_names("v3")
    w = writers.ArangoConsumerWriter(
        fake_arango_db, entities=names["entities"], relationships=names["relationships"]
    )
    w.upsert_entity("E1", {"name": "CMDB"})
    w.upsert_edge(
        "R1", "entities_v3/E1", "entities_v3/E2", {"predicate": "USES", "source_document": "a.md"}
    )
    assert fake_arango_db.collections["entities_v3"]["E1"]["name"] == "CMDB"
    assert fake_arango_db.collections["relationships_v3"]["R1"]["predicate"] == "USES"
    # never touches the v2 collections
    assert "E1" not in fake_arango_db.collections["entities_v2"]
    assert "R1" not in fake_arango_db.collections["relationships_v2"]


def test_entity_count_uses_the_resolved_collection_name(fake_arango_db):
    w = writers.ArangoConsumerWriter(
        fake_arango_db, entities="entities_v3", relationships="relationships_v3"
    )
    assert w.entity_count() == 0
    w.upsert_entity("e1", {"name": "ServiceNow"})
    assert w.entity_count() == 1
    # the v2 collection (also present in the fixture) is untouched and uncounted
    assert fake_arango_db.collections["entities_v2"] == {}


def test_connect_forwards_resolved_collection_names(monkeypatch):
    """connect() must not silently drop the entities/relationships kwargs."""
    captured = {}

    class _FakeDb:
        def collection(self, name):
            captured.setdefault("collection_calls", []).append(name)
            return object()

    class _FakeClient:
        def __init__(self, hosts, **_options):
            captured["hosts"] = hosts

        def db(self, name, username, password):
            captured["db_args"] = (name, username, password)
            return _FakeDb()

    import arango

    monkeypatch.setattr(arango, "ArangoClient", _FakeClient)
    writers.ArangoConsumerWriter.connect(
        "http://a",
        "technology_kg",
        "root",
        "pw",
        entities="entities_v3",
        relationships="relationships_v3",
    )
    assert captured["collection_calls"] == ["entities_v3", "relationships_v3"]


def test_retarget_moves_subsequent_writes_to_the_new_collections(fake_arango_db):
    """The same writer instance, mid-flight: a baseline restore that just switched
    schema generations retargets it in place rather than requiring a new writer."""
    w = writers.ArangoConsumerWriter(fake_arango_db)  # starts on v2
    w.upsert_entity("before", {"name": "still-v2"})
    assert "before" in fake_arango_db.collections["entities_v2"]

    w.retarget(entities="entities_v3", relationships="relationships_v3")
    w.upsert_entity("after", {"name": "now-v3"})
    w.upsert_edge("R1", "entities_v3/after", "entities_v3/after", {"predicate": "USES"})

    assert "after" in fake_arango_db.collections["entities_v3"]
    assert "R1" in fake_arango_db.collections["relationships_v3"]
    assert "after" not in fake_arango_db.collections["entities_v2"]  # never touched v2 again


def test_retarget_updates_entity_count_target(fake_arango_db):
    w = writers.ArangoConsumerWriter(fake_arango_db)
    w.retarget(entities="entities_v3", relationships="relationships_v3")
    assert w.entity_count() == 0
    w.upsert_entity("e1", {"name": "ServiceNow"})
    assert w.entity_count() == 1
    assert fake_arango_db.collections["entities_v2"] == {}


def test_entity_count_counts_entities(fake_arango_db):
    aw = writers.ArangoConsumerWriter(fake_arango_db)
    assert aw.entity_count() == 0
    aw.upsert_entity("e1", {"name": "ServiceNow"})
    assert aw.entity_count() == 1


def test_entity_count_returns_zero_when_the_database_does_not_exist(fake_arango_db):
    """The fresh-install state: technology_kg is created BY arangorestore, not before it.

    python-arango's db.collection() is lazy, so the writer constructs fine, and count() then
    404s ("database not found"). Without the existence guard the updater's populated-store
    check dies with an unhandled DocumentCountError on the very first run.
    """
    aw = writers.ArangoConsumerWriter(fake_arango_db)  # handles built while the db "exists"
    fake_arango_db.db_exists = False
    assert aw.entity_count() == 0


def test_entity_count_returns_zero_when_the_collection_is_missing(fake_arango_db):
    """The database exists (an empty Arango) but entities_v2 has never been created."""
    aw = writers.ArangoConsumerWriter(fake_arango_db)
    del fake_arango_db.collections["entities_v2"]
    assert aw.entity_count() == 0


@pytest.mark.parametrize(
    "error_code,message,status_code",
    [
        (11, "not authorized to execute this request", 401),  # per-database ACL (Arango 3.12)
        (11, "forbidden", 403),
        (0, "internal server error", 500),
        (0, "service unavailable", 503),  # still replaying the WAL while Qdrant already serves
    ],
)
def test_entity_count_propagates_a_real_arango_failure(
    fake_arango_db, error_code, message, status_code
):
    """A LIVE-but-unhappy Arango must never be reported as an empty graph.

    python-arango raises CollectionListError / DocumentCountError on ANY non-success response,
    so a 401/403/500/503 arrives as the same class as a genuine 404. Swallowing those as 0 is
    strictly worse than crashing: the updater's guard reads "Qdrant full, Arango empty", takes
    that for an interrupted import, and re-restores 828 MB over a healthy store.
    """
    aw = writers.ArangoConsumerWriter(fake_arango_db)
    fake_arango_db.server_error = (error_code, message, status_code)

    with pytest.raises(ArangoServerError) as exc:
        aw.entity_count()
    assert exc.value.http_code == status_code


def test_create_collection_maps_config(fake_qdrant_client):
    w = writers.QdrantConsumerWriter(fake_qdrant_client, "technology")
    fake_qdrant_client.exists = False
    w.create_collection(size=1024, distance="Cosine", hnsw_m=16, hnsw_ef_construct=100)
    assert fake_qdrant_client.created == {
        "size": 1024,
        "distance": "Cosine",
        "m": 16,
        "ef_construct": 100,
    }
    fake_qdrant_client.exists = True
    w.create_collection(size=1024)  # no-op second call


def test_upsert_points_batches(fake_qdrant_client):
    w = writers.QdrantConsumerWriter(fake_qdrant_client, "technology")
    w.upsert_points(((f"p{i}", [0.1], {"k": i}) for i in range(600)), batch=256)
    assert [len(b) for b in fake_qdrant_client.upsert_batches] == [256, 256, 88]


def test_entity_count_propagates_a_failure_raised_by_the_count_itself(fake_arango_db):
    """The second call site: has_collection() succeeds, then count() 500s.

    Guards the other half of the try-block -- a discriminator applied to only one of the two
    exception types would leave this path swallowing errors as 0.
    """
    aw = writers.ArangoConsumerWriter(fake_arango_db)
    original_has_collection = fake_arango_db.has_collection

    def has_collection(name):
        result = original_has_collection(name)
        fake_arango_db.server_error = (0, "internal server error", 500)  # dies at count() only
        return result

    fake_arango_db.has_collection = has_collection

    with pytest.raises(ArangoServerError) as exc:
        aw.entity_count()
    assert exc.value.http_code == 500


# --- read-modify-write surface for per-release feeds ---


def _point(w, pid, filename, release):
    w.upsert_point(pid, [0.1], {"filename": filename, "release": release})


def test_qdrant_delete_in_release_keeps_other_release(fake_qdrant_client):
    w = writers.QdrantConsumerWriter(fake_qdrant_client, collection="technology")
    _point(w, "pA", "a.md", "2026.01")
    _point(w, "pB", "a.md", "2026.02")
    _point(w, "pC", "b.md", "2026.01")
    w.delete_points_by_filename_in_release("a.md", "2026.01")
    assert set(fake_qdrant_client.points) == {"pB", "pC"}
    (flt,) = fake_qdrant_client.filters
    assert {c.key: c.match.value for c in flt.must} == {
        "filename": "a.md",
        "release": "2026.01",
    }


def test_arango_get_absent_returns_none(fake_arango_db):
    w = writers.ArangoConsumerWriter(fake_arango_db)
    assert w.get_entity("nope") is None
    assert w.get_edge("nope") is None
    w.put_entity("E1", {"name": "x"})
    assert w.get_entity("E1")["name"] == "x"


def test_arango_get_propagates_a_real_failure(fake_arango_db):
    class Boom:
        def get(self, key):
            raise ArangoServerError.__new__(ArangoServerError)

    w = writers.ArangoConsumerWriter(fake_arango_db)
    w._entities = Boom()
    with pytest.raises(ArangoServerError):
        w.get_entity("E1")


def test_arango_put_strips_store_managed_fields(fake_arango_db):
    w = writers.ArangoConsumerWriter(fake_arango_db)
    w.put_entity("E1", {"name": "x", "_id": "entities_v2/E1", "_rev": "_old"})
    stored = fake_arango_db.collections["entities_v2"]["E1"]
    assert "_id" not in stored and "_rev" not in stored and stored["_key"] == "E1"
    w.put_edge(
        "R1",
        "entities_v2/E1",
        "entities_v2/E2",
        {"predicate": "USES", "_id": "x/R1", "_rev": "_old", "_from": "stale", "_to": "stale"},
    )
    edge = fake_arango_db.collections["relationships_v2"]["R1"]
    assert "_id" not in edge and "_rev" not in edge
    assert (edge["_key"], edge["_from"], edge["_to"]) == ("R1", "entities_v2/E1", "entities_v2/E2")


def test_arango_entity_has_edges_from_and_to(fake_arango_db):
    w = writers.ArangoConsumerWriter(fake_arango_db)
    assert w.entity_has_edges("entities_v2/E1") is False
    w.put_edge("R1", "entities_v2/E1", "entities_v2/E2", {"predicate": "USES"})
    assert w.entity_has_edges("entities_v2/E1") is True  # as _from
    assert w.entity_has_edges("entities_v2/E2") is True  # as _to
    assert w.entity_has_edges("entities_v2/E3") is False


def test_arango_entity_id_follows_retarget(fake_arango_db):
    w = writers.ArangoConsumerWriter(fake_arango_db)
    assert w.entity_id("E1") == "entities_v2/E1"
    w.retarget(entities="entities_v3", relationships="relationships_v3")
    assert w.entity_id("E1") == "entities_v3/E1"


def test_apply_release_diff_through_real_writers(fake_qdrant_client, fake_arango_db):
    """Two releases share a filename, entities and an edge; a delete in one leaves the other."""
    from embeddington.apply.apply_release import apply_release_diff
    from tests.apply.test_apply_release import _bundle, _hdr

    qw = writers.QdrantConsumerWriter(fake_qdrant_client, collection="technology")
    aw = writers.ArangoConsumerWriter(fake_arango_db)

    def apply(bundle, release):
        return apply_release_diff(lambda: iter(bundle), release, qw, aw)

    apply(_bundle("a"), "a")
    apply(_bundle("b"), "b")
    apply(_bundle("a"), "a")  # re-applying a changes nothing
    deletes = [
        _hdr("a"),
        records.point_delete_in_release("a", "shared.md"),
        records.entity_delete_in_release("a", "E1"),
        records.entity_delete_in_release("a", "E2"),
    ]
    apply(deletes, "a")

    assert set(fake_qdrant_client.points) == {"b-p1"}
    entities = fake_arango_db.collections["entities_v2"]
    edges = fake_arango_db.collections["relationships_v2"]
    # The shared edge still touches both entities, so they stay, minus release a.
    assert entities["E1"]["releases"] == ["b"]
    assert entities["E2"]["releases"] == ["b"]
    assert edges["R1"]["_from"] == "entities_v3/E1"
    assert [e["release"] for e in edges["R1"]["provenance"]] == ["a", "b"]

    apply([_hdr("a"), records.edge_delete_in_release("a", "R1")], "a")
    assert [e["release"] for e in edges["R1"]["provenance"]] == ["b"]
    for stored in (*entities.values(), *edges.values()):
        assert "_id" not in stored and "_rev" not in stored


def test_bulk_put_replaces_and_strips_store_managed_fields(fake_arango_db):
    w = writers.ArangoConsumerWriter(
        fake_arango_db, entities="entities_v3", relationships="relationships_v3"
    )
    calls = []
    real = fake_arango_db.collection("entities_v3").import_bulk
    coll = w._entities
    coll.import_bulk = lambda docs, **kw: calls.append((docs, kw)) or real(docs, **kw)
    w.put_entities([{"_key": "E1", "_id": "entities_v3/E1", "_rev": "r1", "name": "x"}])
    ((docs, kw),) = calls
    assert docs == [{"_key": "E1", "name": "x"}]
    assert kw == {"on_duplicate": "replace"}


def test_release_reads_bind_their_values(fake_arango_db):
    seen = []
    real = fake_arango_db.aql.execute

    def spy(query, bind_vars=None, **kw):
        seen.append((query, dict(bind_vars)))
        return real(query, bind_vars=bind_vars, **kw)

    fake_arango_db.aql.execute = spy
    w = writers.ArangoConsumerWriter(
        fake_arango_db, entities="entities_v3", relationships="relationships_v3"
    )
    list(w.iter_edges_with_release("2026-q1'; DROP"))
    w.get_entities(["k"])
    w.entity_ids_with_edges(["entities_v3/k"])
    assert all("DROP" not in q and "2026" not in q and "'" not in q for q, _ in seen)
    assert seen[0][1] == {"@col": "relationships_v3", "release": "2026-q1'; DROP"}
    assert seen[1][1] == {"@col": "entities_v3", "keys": ["k"]}
    assert seen[2][1] == {"@col": "relationships_v3", "ids": ["entities_v3/k"]}


# --- final review: store timeouts, absent stores, materialised cursors (R44, M3) ---


def test_connect_gives_the_qdrant_client_a_300_second_timeout(monkeypatch):
    import qdrant_client

    built = []

    class Spy:
        def __init__(self, **kwargs):
            built.append(kwargs)

    monkeypatch.setattr(qdrant_client, "QdrantClient", Spy)

    w = writers.QdrantConsumerWriter.connect("http://127.0.0.1:9", "technology")

    assert built == [{"url": "http://127.0.0.1:9", "api_key": None, "timeout": 300}]
    assert w.collection == "technology"

    writers.QdrantConsumerWriter.connect("http://127.0.0.1:9", "technology", timeout=60)
    assert built[1]["timeout"] == 60  # what only reads a number needn't wait as long


def test_a_release_delete_and_scroll_tolerate_an_absent_collection(fake_qdrant_client):
    fake_qdrant_client.exists = False
    w = writers.QdrantConsumerWriter(fake_qdrant_client, "technology")

    w.delete_points_in_release("a")  # nothing to delete, and no 404
    assert list(w.scroll_points_in_release("a")) == []
    assert w.count_points_in_release("a") == 0


def test_the_fake_qdrant_refuses_a_delete_or_scroll_of_an_absent_collection(fake_qdrant_client):
    """The real client raises for both (a 404); the writer must check first, not rely on it."""
    fake_qdrant_client.exists = False

    with pytest.raises(ValueError, match="not found"):
        fake_qdrant_client.scroll("technology")
    with pytest.raises(ValueError, match="not found"):
        fake_qdrant_client.delete("technology", points_selector=None)


def test_release_aql_asks_for_a_materialised_cursor_that_outlives_a_long_walk(fake_arango_db):
    seen = []
    real = fake_arango_db.aql.execute

    def spy(query, bind_vars=None, **kw):
        seen.append(kw)
        return real(query, bind_vars=bind_vars, **kw)

    fake_arango_db.aql.execute = spy
    w = writers.ArangoConsumerWriter(
        fake_arango_db, entities="entities_v3", relationships="relationships_v3"
    )
    list(w.iter_edges_with_release("a"))
    w.count_entities_tagged("a")

    assert seen and all(kw == {"stream": False, "ttl": 3600} for kw in seen)


def test_release_aql_closes_its_cursor_when_a_walk_ends_and_when_it_stops_early(fake_arango_db):
    """A stopped walk must not leave its server-side result alive until the TTL runs out."""
    w = _v3(fake_arango_db)
    w.put_entities([{"_key": f"E{n}", "releases": ["a"]} for n in range(3)])
    aql = fake_arango_db.aql

    list(w.iter_entities_tagged("a", batch=1))  # walked to the end
    assert (aql.opened, aql.closed) == (1, 1)

    walk = w.iter_entities_tagged("a", batch=1)
    next(walk)  # stopped after its first page
    walk.close()
    assert (aql.opened, aql.closed) == (2, 2)

    with pytest.raises(RuntimeError):
        for _page in w.iter_entities_tagged("a", batch=1):
            raise RuntimeError("the caller fails part way through the walk")
    assert (aql.opened, aql.closed) == (3, 3)

    w.count_entities_tagged("a")  # reads its one row
    w.get_entities(["E1"])
    assert (aql.opened, aql.closed) == (5, 5)


# --- final review: counting a release in stores that are not there (F7) ---


def _v3(fake_arango_db):
    return writers.ArangoConsumerWriter(
        fake_arango_db, entities="entities_v3", relationships="relationships_v3"
    )


def test_release_counts_of_an_absent_database_are_zero(fake_arango_db):
    fake_arango_db.db_exists = False
    w = _v3(fake_arango_db)

    assert (w.count_entities_tagged("a"), w.count_edges_with_release("a")) == (0, 0)


def test_release_counts_of_an_absent_collection_are_zero(fake_arango_db):
    del fake_arango_db.collections["entities_v3"]
    del fake_arango_db.collections["relationships_v3"]
    w = _v3(fake_arango_db)

    assert (w.count_entities_tagged("a"), w.count_edges_with_release("a")) == (0, 0)


@pytest.mark.parametrize("status_code", [401, 500, 503])
def test_release_counts_propagate_a_real_arango_failure(fake_arango_db, status_code):
    fake_arango_db.server_error = (11, "not authorized", status_code)
    w = _v3(fake_arango_db)

    with pytest.raises(ArangoServerError) as exc:
        w.count_entities_tagged("a")
    assert exc.value.http_code == status_code
    with pytest.raises(ArangoServerError):
        w.count_edges_with_release("a")


# --- bulk writes that fail for one document, through the real driver ---


class _Canned(HTTPClient):
    """An HTTP layer without a network: every request gets the same answer."""

    def __init__(self, status, body):
        self._status, self._body = status, body

    def create_session(self, host):
        return None

    def send_request(self, session, method, url, headers=None, params=None, data=None, auth=None):
        return Response(method, url, {}, self._status, "", json.dumps(self._body))


def _over_http(status, body):
    db = ArangoClient(hosts="http://nowhere.invalid", http_client=_Canned(status, body)).db("kg")
    return _v3(db)


_BULK_PUTS = [
    ("put_entities", "entities_v3", {"_key": "E1", "name": "secret-text"}),
    ("put_edges", "relationships_v3", {"_key": "R1", "_from": "e/1", "_to": "e/2"}),
]


@pytest.mark.parametrize("put,collection,doc", _BULK_PUTS)
def test_a_bulk_write_that_leaves_a_document_out_raises(put, collection, doc):
    """The server can answer 201 and count errors; the driver hands that on as a success."""
    detail = "at position 1: creating document failed, offending document: secret-text"
    body = {"error": False, "created": 1, "errors": 1, "updated": 0, "details": [detail]}
    writer = _over_http(201, body)
    with pytest.raises(writers.StoreWriteError) as err:
        getattr(writer, put)([doc, doc])
    assert collection in str(err.value) and "1 of 2" in str(err.value)
    assert "secret-text" not in str(err.value)


@pytest.mark.parametrize("put,collection,doc", _BULK_PUTS)
def test_a_bulk_write_without_errors_is_a_success(put, collection, doc):
    body = {"error": False, "created": 1, "errors": 0, "updated": 1, "details": []}
    getattr(_over_http(201, body), put)([doc, doc])


def test_every_bulk_call_raises_when_the_collection_is_missing():
    body = {"error": True, "code": 404, "errorNum": 1203, "errorMessage": "not found"}
    writer = _over_http(404, body)
    calls = [(put, [doc]) for put, _, doc in _BULK_PUTS]
    calls += [("delete_edges", ["R1"]), ("delete_entities", ["E1"])]
    calls += [("get_edges", ["R1"]), ("get_entities", ["E1"])]
    for name, arg in calls:
        with pytest.raises(ArangoServerError) as err:
            getattr(writer, name)(arg)
        assert err.value.error_code == 1203


def test_a_bulk_delete_skips_a_missing_document_and_raises_for_any_other_failure():
    gone = {"error": True, "errorNum": 1202, "errorMessage": "document not found"}
    conflict = {"error": True, "errorNum": 1200, "errorMessage": "write-write conflict"}
    done = {"_id": "relationships_v3/R1", "_key": "R1", "_rev": "_x"}
    assert _over_http(202, [done, gone]).delete_edges(["R1", "R2"]) == 1
    with pytest.raises(writers.StoreWriteError, match="1200"):
        _over_http(202, [done, conflict]).delete_edges(["R1", "R2"])


def test_a_batch_with_one_bad_point_raises_and_sends_nothing(fake_qdrant_client):
    w = writers.QdrantConsumerWriter(fake_qdrant_client, "technology")
    good = {"filename": "a.md", "release": "a"}
    with pytest.raises(ValueError):
        w.upsert_points([("p1", [0.1], good), ("p2", "no vector", good)])
    assert fake_qdrant_client.upsert_batches == []


def test_deleting_several_files_leaves_other_files_and_releases(fake_qdrant_client):
    w = writers.QdrantConsumerWriter(fake_qdrant_client, collection="technology")
    _point(w, "p1", "a.md", "2026.01")
    _point(w, "p2", "b.md", "2026.01")
    _point(w, "p3", "c.md", "2026.01")
    _point(w, "p4", "a.md", "2026.02")
    w.delete_points_by_filenames_in_release(["a.md", "b.md", "none.md"], "2026.01")
    assert set(fake_qdrant_client.points) == {"p3", "p4"}
    (flt,) = fake_qdrant_client.filters
    assert flt.must == [
        qmodels.FieldCondition(
            key="filename", match=qmodels.MatchAny(any=["a.md", "b.md", "none.md"])
        ),
        qmodels.FieldCondition(key="release", match=qmodels.MatchValue(value="2026.01")),
    ]


def test_deleting_no_files_sends_nothing(fake_qdrant_client):
    w = writers.QdrantConsumerWriter(fake_qdrant_client, collection="technology")
    _point(w, "p1", "a.md", "2026.01")
    w.delete_points_by_filenames_in_release([], "2026.01")
    assert set(fake_qdrant_client.points) == {"p1"} and fake_qdrant_client.filters == []
