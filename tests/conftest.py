"""Shared fixtures: in-memory fakes implementing the writer protocols."""

import copy
import hashlib
import json

import pytest


class FakeQdrant:
    """In-memory stand-in for the Qdrant technology collection."""

    def __init__(self):
        self.points = {}  # id -> {"vector": [...], "payload": {...}}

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


class FakeArango:
    """In-memory stand-in for entities_v2 / relationships_v2."""

    def __init__(self):
        self.entities = {}  # key -> doc
        self.edges = {}  # key -> {"_from", "_to", "doc"}
        self.entities_collection = "entities_v3"  # fixed name used by entity_id()
        self.edges_collection = "relationships_v3"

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


@pytest.fixture
def fake_qdrant():
    return FakeQdrant()


@pytest.fixture
def fake_arango():
    return FakeArango()
