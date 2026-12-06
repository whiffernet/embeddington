"""Shared fixtures: in-memory fakes implementing the writer protocols."""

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
        return None if doc is None else dict(doc)

    def get_edge(self, key):
        edge = self.edges.get(key)
        return None if edge is None else dict(edge["doc"])

    def put_entity(self, key, doc):
        self.entities[key] = {k: v for k, v in doc.items() if k not in ("_id", "_rev")}

    def put_edge(self, key, from_, to, doc):
        stored = {k: v for k, v in doc.items() if k not in ("_id", "_rev")}
        self.edges[key] = {"_from": from_, "_to": to, "doc": stored}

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
