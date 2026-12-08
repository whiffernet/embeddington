"""The migrate backup and its undo on REAL Qdrant and Arango (throwaway stacks only).

Skipped unless EMBEDDINGTON_IT_QDRANT_URL and EMBEDDINGTON_IT_ARANGO_URL are both set. Each test
gets a uniquely named Qdrant collection and Arango database, dropped at teardown, and its own
state dir under tmp_path. The Arango half runs the one-shot ``arangodump`` and
``arangorestore`` containers of the pinned image against the throwaway Arango.

* A snapshot taken by ``snapshot_qdrant_collection`` restores, through
  ``restore_qdrant_snapshot``, to the same points and the same vectors, and its file is the one
  Qdrant reported a checksum for.
* A dump taken by ``dump_arango_database`` is counted by ``dump_counts`` exactly as the live
  collections count, and restores, through ``restore_arango_dump``, to the same per-collection
  counts and the same documents.
* A migrate whose first add fails backs up, checks and wipes the real stores, and its undo puts
  them back as they were.
* An undo stopped after its Qdrant restore (an error or a kill in the Arango restore) leaves the
  install refusing every other change, and running the undo again finishes and checks it.
"""

import copy
import dataclasses
import hashlib
import os
import random
import types
import uuid

import pytest

from consumer import restore_ops, writers
from consumer.releases import add as add_mod
from consumer.releases import errors
from consumer.releases import migrate as migrate_mod
from consumer.releases import state as state_mod
from consumer.releases.index import parse_index
from consumer.releases.stores import StoreEndpoints
from embeddington.apply.schema_names import resolve_schema_names
from tests.releases import fixtures as fx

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
DIM = 8
V3 = resolve_schema_names("v3")
ENTITIES, EDGES = 7, 5
POINTS = 12


def _system():
    from arango import ArangoClient

    return ArangoClient(hosts=ARANGO_URL).db("_system", username=USER, password=PASSWORD)


def _db(name):
    from arango import ArangoClient

    return ArangoClient(hosts=ARANGO_URL).db(name, username=USER, password=PASSWORD)


@pytest.fixture
def names():
    """A unique Qdrant collection and Arango database name, both removed at teardown."""
    from qdrant_client import QdrantClient

    tag = uuid.uuid4().hex[:10]
    collection, db_name = f"it_migrate_{tag}", f"it_migrate_{tag}"
    try:
        yield collection, db_name
    finally:
        client = QdrantClient(url=QDRANT_URL)
        if client.collection_exists(collection):
            client.delete_collection(collection)
        _system().delete_database(db_name, ignore_missing=True)


def _qdrant(collection):
    from qdrant_client import QdrantClient

    return writers.QdrantConsumerWriter(QdrantClient(url=QDRANT_URL), collection)


def _fill_qdrant(collection):
    """POINTS points with random DIM-long vectors in a Cosine collection."""
    from qdrant_client.models import PointStruct

    writer = _qdrant(collection)
    writer.ensure_collection(DIM, "Cosine", 16, 100)
    rng = random.Random(collection)
    writer._client.upsert(
        collection,
        points=[
            PointStruct(
                id=str(uuid.UUID(int=n + 1)),
                vector=[rng.uniform(-1, 1) for _ in range(DIM)],
                payload={"release": "pdf-legacy", "n": n},
            )
            for n in range(POINTS)
        ],
        wait=True,
    )
    return writer


def _points(collection):
    """Every point's id, vector and payload."""
    from qdrant_client import QdrantClient

    client = QdrantClient(url=QDRANT_URL)
    found, offset = {}, None
    while True:
        page, offset = client.scroll(
            collection, limit=100, offset=offset, with_vectors=True, with_payload=True
        )
        found.update({str(p.id): (list(p.vector), p.payload) for p in page})
        if offset is None:
            return found


def _fill_arango(db_name):
    """A v3 KG: entities, edges between them, and a search view over the entities."""
    _system().create_database(db_name)
    db = _db(db_name)
    entities = db.create_collection(V3["entities"])
    edges = db.create_collection(V3["relationships"], edge=True)
    entities.insert_many(
        [
            {"_key": f"L{n}", "name": f"entity {n}", "releases": ["pdf-legacy"]}
            for n in range(ENTITIES)
        ]
    )
    edges.insert_many(
        [
            {
                "_key": f"LR{n}",
                "_from": f"{V3['entities']}/L{n}",
                "_to": f"{V3['entities']}/L{n + 1}",
                "type": "relates_to",
            }
            for n in range(EDGES)
        ]
    )
    db.create_graph(V3["graph"]).create_edge_definition(
        edge_collection=V3["relationships"],
        from_vertex_collections=[V3["entities"]],
        to_vertex_collections=[V3["entities"]],
    )
    db.create_arangosearch_view(
        V3["search_view"],
        properties={"links": {V3["entities"]: {"fields": {"name": {"analyzers": ["text_en"]}}}}},
    )
    return db


def _documents(db_name):
    """Every document of the two KG collections, ``_rev`` left out."""
    db = _db(db_name)
    return {
        coll: {d["_key"]: {k: v for k, v in d.items() if k != "_rev"} for d in db.collection(coll)}
        for coll in (V3["entities"], V3["relationships"])
    }


def test_a_snapshot_restores_to_the_same_points_and_vectors(names, tmp_path):
    collection, _ = names
    _fill_qdrant(collection)
    before = _points(collection)

    snapshot = restore_ops.snapshot_qdrant_collection(QDRANT_URL, collection, tmp_path / "bk")

    assert snapshot == tmp_path / "bk" / restore_ops.SNAPSHOT_FILE
    assert oct(snapshot.stat().st_mode & 0o777) == oct(0o600)
    sha = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    listed = _qdrant(collection)._client.list_snapshots(collection)
    assert listed == []  # the server's copy was removed once downloaded

    _qdrant(collection).delete_collection()
    _qdrant(collection).delete_collection()  # absent-tolerant on a real Qdrant
    assert not _qdrant(collection)._client.collection_exists(collection)
    restore_ops.restore_qdrant_snapshot(QDRANT_URL, collection, snapshot)

    assert _qdrant(collection).point_count() == POINTS
    assert _points(collection) == before
    assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == sha


def test_a_snapshot_of_a_collection_qdrant_lacks_is_refused_without_the_url(names, tmp_path):
    collection, _ = names

    with pytest.raises(restore_ops.SnapshotError) as err:
        restore_ops.snapshot_qdrant_collection(QDRANT_URL, collection, tmp_path / "bk")

    assert collection in str(err.value) and QDRANT_URL not in str(err.value)
    assert list((tmp_path / "bk").iterdir()) == []


def test_a_dump_counts_as_the_live_collections_and_restores_to_the_same_documents(names, tmp_path):
    _, db_name = names
    _fill_arango(db_name)
    before = _documents(db_name)
    live = restore_ops.collection_counts(
        ARANGO_URL, db_name, USER, PASSWORD, [V3["entities"], V3["relationships"], "absent"]
    )
    assert live == {V3["entities"]: ENTITIES, V3["relationships"]: EDGES}

    dump = restore_ops.dump_arango_database(ARANGO_URL, db_name, USER, PASSWORD, tmp_path / "d")

    assert dump == tmp_path / "d"
    assert any(p.name.endswith(".data.json.gz") for p in dump.iterdir())  # 3.12 gzips by default
    assert migrate_mod.dump_counts(dump) == live

    restore_ops.drop_old_schema_collections(ARANGO_URL, db_name, USER, PASSWORD, V3)
    restore_ops.drop_search_view(ARANGO_URL, db_name, USER, PASSWORD, V3["search_view"])
    restore_ops.drop_search_view(ARANGO_URL, db_name, USER, PASSWORD, V3["search_view"])
    assert restore_ops.collection_counts(ARANGO_URL, db_name, USER, PASSWORD, list(live)) == {}
    restore_ops.restore_arango_dump(ARANGO_URL, db_name, USER, PASSWORD, dump)

    assert restore_ops.collection_counts(ARANGO_URL, db_name, USER, PASSWORD, list(live)) == live
    assert _documents(db_name) == before
    assert V3["search_view"] in {v["name"] for v in _db(db_name).views()}
    arango = writers.ArangoConsumerWriter(
        _db(db_name), entities=V3["entities"], relationships=V3["relationships"]
    )
    assert (arango.entity_count(), arango.edge_count()) == (ENTITIES, EDGES)
    assert arango.count_collections([*live, "absent"]) == live


def test_counts_of_an_absent_database_are_empty(names):
    _, db_name = names

    assert restore_ops.collection_counts(ARANGO_URL, db_name, USER, PASSWORD, ["x"]) == {}


def _half_migrated(names, tmp_path):
    """A real legacy install whose migrate backed up and wiped, then stopped in its first add.

    Returns a namespace with what the tests need: the endpoints and writers, the state dir,
    the legacy cursor, the index and release, the migrate's own arguments, and the legacy
    points and documents as they were before the migrate.
    """
    collection, db_name = names
    qdrant = _fill_qdrant(collection)
    _fill_arango(db_name)
    points, documents = _points(collection), _documents(db_name)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    cursor = state_dir / ".cursor"
    cursor.write_text("v4-head")
    (state_dir / "current_release").write_text("pdf-legacy\n")
    endpoints = StoreEndpoints(
        qdrant_url=QDRANT_URL,
        collection=collection,
        arango_url=ARANGO_URL,
        database=db_name,
        username=USER,
        password=PASSWORD,
        kg_schema="v3",
    )
    arango = writers.ArangoConsumerWriter(
        _db(db_name), entities=V3["entities"], relationships=V3["relationships"]
    )

    # A release named for this test alone, so its staging database is unique on the stack.
    release = "it" + db_name.rsplit("_", 1)[-1]
    doc = copy.deepcopy(fx.INDEX_DOC)
    doc["current"] = doc["releases"][0]["name"] = release
    index = parse_index(doc)

    def no_feed(entry):
        raise ConnectionError("no feed in this test")

    migrate_args = dict(
        index=index,
        client_for=no_feed,
        endpoints=endpoints,
        qdrant=qdrant,
        arango=arango,
        state_dir=state_dir,
        work_dir=tmp_path / "work",
        legacy_cursor=cursor,
        now=lambda: fx.NOW,
    )
    with pytest.raises(errors.MigrateIncomplete) as err:
        migrate_mod.migrate([release], **migrate_args)
    assert err.value.held == [] and isinstance(err.value.__cause__, ConnectionError)
    return types.SimpleNamespace(
        collection=collection,
        db_name=db_name,
        qdrant=qdrant,
        endpoints=endpoints,
        state_dir=state_dir,
        cursor=cursor,
        index=index,
        release=release,
        migrate_args=migrate_args,
        points=points,
        documents=documents,
    )


def _assert_the_legacy_install_is_back(run):
    assert _points(run.collection) == run.points
    assert _documents(run.db_name) == run.documents
    assert _db(run.db_name).has_graph(V3["graph"])
    assert V3["search_view"] in {v["name"] for v in _db(run.db_name).views()}
    assert run.cursor.read_text() == "v4-head"
    assert (run.state_dir / "current_release").read_text() == "pdf-legacy\n"
    assert state_mod.load(run.state_dir) is None


def test_a_migrate_whose_add_fails_is_undone_on_real_stores(names, tmp_path):
    run = _half_migrated(names, tmp_path)
    staging = add_mod.staging_database(run.release)

    assert not run.qdrant._client.collection_exists(run.collection)  # wiped
    assert (
        restore_ops.collection_counts(ARANGO_URL, run.db_name, USER, PASSWORD, list(run.documents))
        == {}
    )
    assert V3["search_view"] not in {v["name"] for v in _db(run.db_name).views()}
    state = state_mod.load(run.state_dir)
    backup = migrate_mod.backups_dir(run.state_dir) / state.migrate_backup
    assert state.migrated_at is None and (backup / "backup.json").is_file()
    assert not list(migrate_mod.backups_dir(run.state_dir).glob("*.part"))

    _system().create_database(staging)  # as a kill mid-add would leave it
    try:
        migrate_mod.undo_migrate(state_dir=run.state_dir, endpoints=run.endpoints, index=run.index)
        assert not _system().has_database(staging)
    finally:
        _system().delete_database(staging, ignore_missing=True)

    _assert_the_legacy_install_is_back(run)
    assert backup.is_dir()  # kept until pruned; prune needs a finished migrate


class _Killed(BaseException):
    """Stands in for the process being killed: nothing in the engine handles it."""


@pytest.mark.parametrize("stop", ["error", "kill"])
def test_an_undo_stopped_after_its_qdrant_restore_is_finished_by_running_it_again(
    names, tmp_path, stop
):
    run = _half_migrated(names, tmp_path)
    real = migrate_mod.MigrateOps.real(run.endpoints)

    def arango_restore_fails(dump_dir):
        if stop == "error":
            raise RuntimeError("arangorestore failed")
        raise _Killed()

    broken = dataclasses.replace(real, restore_arango=arango_restore_fails)
    with pytest.raises(errors.UndoIncomplete if stop == "error" else _Killed):
        migrate_mod.undo_migrate(
            state_dir=run.state_dir, endpoints=run.endpoints, ops=broken, index=run.index
        )

    # Half way back: the real Qdrant collection is restored, the KG is not.
    assert _points(run.collection) == run.points
    kg = list(run.documents)
    assert restore_ops.collection_counts(ARANGO_URL, run.db_name, USER, PASSWORD, kg) == {}
    assert state_mod.load(run.state_dir).undo_started is not None

    # Nothing but the undo may go on: the migrate refuses, prune keeps the backup.
    with pytest.raises(errors.UndoUnfinished):
        migrate_mod.migrate([run.release], **run.migrate_args)
    later = "2027-01-30T00:00:00+00:00"
    assert migrate_mod.prune_migrate_backup(run.state_dir, lambda: later) is None
    assert _points(run.collection) == run.points
    assert restore_ops.collection_counts(ARANGO_URL, run.db_name, USER, PASSWORD, kg) == {}

    migrate_mod.undo_migrate(state_dir=run.state_dir, endpoints=run.endpoints, index=run.index)

    _assert_the_legacy_install_is_back(run)
