"""Shared fixtures: in-memory fakes implementing the writer protocols, and the port guard."""

import copy
import errno
import hashlib
import json
import socket

import pytest

from consumer import qdrant_key

# The ports a real embeddington answers on. Whoever runs the tests may well have one running.
REAL_PORTS = {6333, 6334, 8529, 8100}


@pytest.fixture(autouse=True)
def _no_real_qdrant_key(tmp_path, monkeypatch):
    """Nor does a test read the key of the Qdrant the developer really runs."""
    monkeypatch.setattr(qdrant_key, "ENV_FILE", tmp_path / "no-consumer.env")
    monkeypatch.delenv("QDRANT_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def _no_real_stores(request, monkeypatch):
    """Nobody listens on embeddington's ports in a test, as on a CI machine.

    A test whose fake misses an address would otherwise ask the developer's own databases, and
    pass there and nowhere else. The integration tests, which want real stores, are let through.
    """
    if request.node.get_closest_marker("integration"):
        return
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def real_store(address):
        return isinstance(address, tuple) and address[1] in REAL_PORTS

    def connect(self, address):
        if real_store(address):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "refused by the tests' port guard")
        return real_connect(self, address)

    def connect_ex(self, address):
        return errno.ECONNREFUSED if real_store(address) else real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)


class FakeQdrant:
    """In-memory stand-in for the Qdrant technology collection."""

    def __init__(self):
        self.points = {}  # id -> {"vector": [...], "payload": {...}}
        self.vector_dim = None  # set by ensure_collection; None = no collection yet

    def upsert_point(self, point_id, vector, payload):
        self.points[point_id] = {"vector": vector, "payload": payload}

    def delete_point(self, point_id):
        self.points.pop(point_id, None)

    def delete_points_by_filename(self, filename):
        for pid in [p for p, v in self.points.items() if v["payload"].get("filename") == filename]:
            del self.points[pid]

    def delete_points_by_filename_in_release(self, filename, release):
        doomed = [
            p
            for p, v in self.points.items()
            if v["payload"].get("filename") == filename and v["payload"].get("release") == release
        ]
        for pid in doomed:
            del self.points[pid]

    def delete_points_by_filenames_in_release(self, filenames, release):
        for filename in filenames:
            self.delete_points_by_filename_in_release(filename, release)

    def upsert_points(self, points, batch=256):
        for point_id, vector, payload in points:
            self.upsert_point(point_id, vector, payload)

    def ensure_collection(self, size, distance, hnsw_m, hnsw_ef_construct):
        if self.vector_dim is None:
            self.vector_dim = size

    def vector_size(self):
        return self.vector_dim

    def delete_collection(self):
        """Drop the collection and its points; an absent one is a no-op (parity with the writer)."""
        self.points = {}
        self.vector_dim = None

    def count_points_in_release(self, release):
        return sum(1 for v in self.points.values() if v["payload"].get("release") == release)

    def has_points_in_release(self, release):
        return self.count_points_in_release(release) > 0

    def delete_points_in_release(self, release):
        for pid in [p for p, v in self.points.items() if v["payload"].get("release") == release]:
            del self.points[pid]

    def scroll_points_in_release(self, release, batch=256):
        found = [
            {
                "id": pid,
                "vector": copy.deepcopy(v["vector"]),
                "payload": copy.deepcopy(v["payload"]),
            }
            for pid, v in self.points.items()
            if v["payload"].get("release") == release
        ]
        for i in range(0, len(found), batch):
            yield found[i : i + batch]


class FakeArango:
    """In-memory stand-in for entities_v2 / relationships_v2."""

    def __init__(self):
        self.entities = {}  # key -> doc
        self.edges = {}  # key -> {"_from", "_to", "doc"}
        self.entities_collection = "entities_v3"  # fixed name used by entity_id()
        self.edges_collection = "relationships_v3"
        self.extra_collections = set()  # other collections the database holds

    def upsert_entity(self, key, doc):
        self.entities[key] = doc

    def upsert_edge(self, key, from_, to, doc):
        self.edges[key] = {"_from": from_, "_to": to, "doc": doc}

    def delete_entity(self, key):
        self.entities.pop(key, None)

    def delete_edge(self, key):
        self.edges.pop(key, None)

    # --- ReleaseArangoWriter surface ---

    def get_entity(self, key):
        doc = self.entities.get(key)
        if doc is None:
            return None
        return self._as_read(self.entities_collection, key, copy.deepcopy(doc))

    def get_edge(self, key):
        edge = self.edges.get(key)
        if edge is None:
            return None
        body = {**copy.deepcopy(edge["doc"]), "_from": edge["_from"], "_to": edge["_to"]}
        return self._as_read(self.edges_collection, key, body)

    def put_entity(self, key, doc):
        self.entities[key] = {**self._strip(doc), "_key": key}

    def put_edge(self, key, from_, to, doc):
        stored = {**self._strip(doc), "_key": key, "_from": from_, "_to": to}
        self.edges[key] = {"_from": from_, "_to": to, "doc": stored}

    @staticmethod
    def _strip(doc):
        """Deep-copy a doc minus the store-managed _id/_rev, as the real writer does."""
        return {k: copy.deepcopy(v) for k, v in doc.items() if k not in ("_id", "_rev")}

    @staticmethod
    def _as_read(collection, key, body):
        """Add what a real read carries: _key, _id, and a content-derived _rev."""
        body["_key"] = key
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:12]
        return {**body, "_id": f"{collection}/{key}", "_rev": f"_{digest}"}

    def entity_has_edges(self, entity_id):
        return any(entity_id in (e["_from"], e["_to"]) for e in self.edges.values())

    def entity_id(self, key):
        return f"{self.entities_collection}/{key}"

    # --- store primitives (parity with ArangoConsumerWriter) ---

    @staticmethod
    def _batches(rows, batch):
        for i in range(0, len(rows), batch):
            yield rows[i : i + batch]

    def _all_entities(self):
        return [self.get_entity(k) for k in list(self.entities)]

    def _all_edges(self):
        return [self.get_edge(k) for k in list(self.edges)]

    def collection_names(self):
        return {self.entities_collection, self.edges_collection} | set(self.extra_collections)

    def edge_count(self):
        return len(self.edges)

    def count_collections(self, names):
        """Per-collection counts, as the writer gives them; extra collections hold nothing."""
        held = {n: 0 for n in self.extra_collections}
        held.update(
            {self.entities_collection: len(self.entities), self.edges_collection: len(self.edges)}
        )
        counts = {}
        for name in names:
            if name in held:
                counts.setdefault(name, held[name])
        return counts

    def iter_entities(self, batch=1000):
        return self._batches(self._all_entities(), batch)

    def iter_edges(self, batch=1000):
        return self._batches(self._all_edges(), batch)

    @staticmethod
    def _edge_in_release(edge, release):
        prov = edge.get("provenance")
        return isinstance(prov, list) and release in [
            p.get("release") for p in prov if isinstance(p, dict)
        ]

    @staticmethod
    def _entity_in_release(entity, release):
        rels = entity.get("releases")
        return isinstance(rels, list) and release in rels

    def iter_edges_with_release(self, release, batch=1000):
        rows = [e for e in self._all_edges() if self._edge_in_release(e, release)]
        return self._batches(rows, batch)

    def iter_entities_tagged(self, release, batch=1000):
        rows = [e for e in self._all_entities() if self._entity_in_release(e, release)]
        return self._batches(rows, batch)

    def iter_bare_entities(self, batch=1000):
        rows = [e for e in self._all_entities() if e.get("releases") == []]
        return self._batches(rows, batch)

    def count_edges_with_release(self, release):
        return sum(1 for e in self._all_edges() if self._edge_in_release(e, release))

    def count_entities_tagged(self, release):
        return sum(1 for e in self._all_entities() if self._entity_in_release(e, release))

    def has_entities_tagged(self, release):
        return self.count_entities_tagged(release) > 0

    def get_edges(self, keys):
        return {k: e for k in keys if (e := self.get_edge(k)) is not None}

    def get_entities(self, keys):
        return {k: e for k in keys if (e := self.get_entity(k)) is not None}

    def put_edges(self, docs):
        for doc in docs:
            self.put_edge(doc["_key"], doc["_from"], doc["_to"], doc)

    def put_entities(self, docs):
        for doc in docs:
            self.put_entity(doc["_key"], doc)

    def delete_edges(self, keys):
        gone = [k for k in keys if k in self.edges]
        for key in gone:
            self.delete_edge(key)
        return len(gone)

    def delete_entities(self, keys):
        gone = [k for k in keys if k in self.entities]
        for key in gone:
            self.delete_entity(key)
        return len(gone)

    def entity_ids_with_edges(self, ids):
        wanted = set(ids)
        return {x for e in self.edges.values() for x in (e["_from"], e["_to"]) if x in wanted}

    def entity_ids_with_edges_excluding(self, ids, edge_keys):
        wanted, skip = set(ids), set(edge_keys)
        return {
            x
            for key, e in self.edges.items()
            if key not in skip
            for x in (e["_from"], e["_to"])
            if x in wanted
        }


@pytest.fixture
def fake_qdrant():
    return FakeQdrant()


@pytest.fixture
def fake_arango():
    return FakeArango()
