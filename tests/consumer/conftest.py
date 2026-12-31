"""Consumer-test fixtures: fake qdrant/arango clients matching the adapter call surface."""

import copy
import types

import pytest
from arango.exceptions import (
    AQLQueryExecuteError,
    CollectionListError,
    DocumentCountError,
    DocumentDeleteError,
)
from arango.request import Request
from arango.response import Response
from qdrant_client import models as qmodels


def _arango_server_error(exc_cls, error_code, message, status_code=404):
    """Build a real python-arango server error, as the driver would raise it.

    python-arango raises the SAME exception class for every non-success response, so the
    status_code knob is what lets a test express the difference between "not there" (404) and
    "broken/forbidden" (401, 500, 503) -- a distinction entity_count() must honour.

    Args:
        exc_cls: The python-arango exception class to construct.
        error_code: ArangoDB ERR code (e.g. 1228 = database not found).
        message: The server's error message.
        status_code: HTTP status the fake server "returned" (default 404).

    Returns:
        An instance of exc_cls carrying the given HTTP response.
    """
    resp = Response(
        method="get",
        url="http://fake/_api/collection",
        headers={},
        status_code=status_code,
        status_text="Not Found" if status_code == 404 else "Error",
        raw_body="",
    )
    resp.error_code = error_code
    resp.error_message = message
    return exc_cls(resp, Request(method="get", endpoint="/_api/collection"))


class FakeQdrantClient:
    """Mimics the qdrant_client methods QdrantConsumerWriter calls."""

    def __init__(self):
        self.points = {}  # id -> {"vector","payload"}
        self.exists = True  # flip to False to simulate a missing collection
        self.created = None  # captures the config passed to create_collection
        self.upsert_batches = []  # each upsert() call's points list, in call order
        self.deleted = False  # True once delete_collection has been called
        self.filters = []  # each filter-based delete()'s Filter, in call order
        self.vector_params = {"size": 4, "distance": qmodels.Distance.COSINE}
        self.payload_schema = {}  # field -> index info, as GET /collections/<c> reports it

    def collection_exists(self, collection_name):
        return self.exists

    def delete_collection(self, collection_name):
        """Drop the collection and everything in it, as Qdrant does."""
        self.points = {}
        self.payload_schema = {}
        self.exists = False
        self.deleted = True

    def create_collection(self, collection_name, vectors_config, hnsw_config):
        self.exists = True
        self.vector_params = {"size": vectors_config.size, "distance": vectors_config.distance}
        self.created = {
            "size": vectors_config.size,
            "distance": str(vectors_config.distance),
            "m": hnsw_config.m,
            "ef_construct": hnsw_config.ef_construct,
        }

    def count(self, collection_name, count_filter=None, exact=True):
        if not self.exists:
            # Mirrors the real qdrant_client, which raises (UnexpectedResponse / 404)
            # rather than returning zero when the collection doesn't exist.
            raise ValueError("collection not found")
        return types.SimpleNamespace(count=len(self._matching(count_filter)))

    def _matching(self, flt):
        """Ids of points whose payload meets every ``must`` condition (all of them if None)."""
        if flt is None:
            return list(self.points)
        conds = {
            c.key: c.match.any if isinstance(c.match, qmodels.MatchAny) else [c.match.value]
            for c in flt.must
        }
        return [
            pid
            for pid, v in self.points.items()
            if all(v["payload"].get(k) in wanted for k, wanted in conds.items())
        ]

    def get_collection(self, collection_name):
        """Return the created vector config, shaped like qdrant_client's CollectionInfo."""
        if not self.exists:
            raise ValueError("collection not found")
        params = types.SimpleNamespace(vectors=qmodels.VectorParams(**self.vector_params))
        return types.SimpleNamespace(config=types.SimpleNamespace(params=params))

    def scroll(
        self,
        collection_name,
        scroll_filter=None,
        limit=10,
        offset=None,
        with_payload=True,
        with_vectors=False,
    ):
        """Page through matching points; ``offset`` is an opaque position, None at the end."""
        if not self.exists:
            raise ValueError("collection not found")  # the real client raises a 404 too
        ids = self._matching(scroll_filter)
        start = offset or 0
        page = ids[start : start + limit]
        nxt = start + limit if start + limit < len(ids) else None
        found = [
            types.SimpleNamespace(
                id=pid,
                vector=self.points[pid]["vector"] if with_vectors else None,
                payload=self.points[pid]["payload"] if with_payload else None,
            )
            for pid in page
        ]
        return found, nxt

    def upsert(self, collection_name, points):
        self.upsert_batches.append(list(points))
        for p in points:
            self.points[p.id] = {"vector": p.vector, "payload": p.payload}

    def delete(self, collection_name, points_selector):
        if not self.exists:
            raise ValueError("collection not found")  # the real client raises a 404 too
        if isinstance(points_selector, qmodels.PointIdsList):
            for pid in points_selector.points:
                self.points.pop(pid, None)
        else:  # FilterSelector: every `must` condition is an exact payload-field match
            self.filters.append(points_selector.filter)
            for pid in self._matching(points_selector.filter):
                del self.points[pid]


class _FakeCollection:
    """Mimics python-arango's StandardCollection, including its 404 behavior.

    The real handle is LAZY: db.collection(name) never touches the server, so a handle to a
    missing collection (or one in a database that does not exist) constructs happily and only
    blows up on first use. count() raises DocumentCountError; it does NOT return 0.
    """

    def __init__(self, db, name):
        self._db = db
        self._name = name

    @property
    def _store(self):
        return self._db.collections[self._name]

    def count(self):
        if self._db.server_error is not None:
            raise _arango_server_error(DocumentCountError, *self._db.server_error)
        if not self._db.db_exists:
            raise _arango_server_error(DocumentCountError, 1228, "database not found")
        if self._name not in self._db.collections:
            raise _arango_server_error(DocumentCountError, 1203, "collection or view not found")
        return len(self._store)

    def insert(self, doc, overwrite=False):
        self._store[doc["_key"]] = copy.deepcopy(doc)

    def delete(self, key, ignore_missing=False):
        self._store.pop(key, None)

    def get(self, key):
        """Return the stored document, or None when absent (as python-arango does for 1202)."""
        return copy.deepcopy(self._store.get(key))

    def import_bulk(self, documents, on_duplicate=None, halt_on_error=True):
        """Bulk insert; only ``on_duplicate="replace"`` may overwrite an existing key."""
        for doc in documents:
            if doc["_key"] in self._store and on_duplicate != "replace":
                raise ValueError(f"duplicate key {doc['_key']}")
            self._store[doc["_key"]] = copy.deepcopy(doc)
        return {"created": len(documents), "errors": 0}

    def delete_many(self, documents, return_old=False, check_rev=True, sync=None, silent=False):
        """Delete by key. Like python-arango: a missing key is an error ENTRY, never a raise."""
        out = []
        for key in documents:
            if self._db.delete_error_code is not None:  # e.g. a conflict or read-only database
                out.append(
                    _arango_server_error(DocumentDeleteError, self._db.delete_error_code, "no", 409)
                )
            elif key in self._store:
                del self._store[key]
                out.append({"_key": key})
            else:
                out.append(_arango_server_error(DocumentDeleteError, 1202, "document not found"))
        return out

    def find(self, filters, limit=None):
        """Return an iterator over documents whose fields equal every filter value."""
        hits = [d for d in self._store.values() if all(d.get(k) == v for k, v in filters.items())]
        return iter(hits if limit is None else hits[:limit])


class _FakeCursor:
    """What python-arango's ``aql.execute`` returns: an iterator over the rows, and ``close``.

    Each ``close`` is counted on the fake AQL API (``closed``), so a test can check that every
    cursor the writer opened (``opened``) was closed, as the real one frees its server result.
    """

    def __init__(self, rows, aql):
        self._rows = iter(rows)
        self._aql = aql

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._rows)

    def close(self, ignore_missing=False):
        self._aql.closed += 1


class _FakeAql:
    """Runs ONLY the writer's own AQL constants, matched by exact text.

    A query formatted with values (rather than bind variables) would not equal any constant
    and fails here, so the fake doubles as a check that the writer binds its values. Every
    cursor it hands out is counted in ``opened``, and every close of one in ``closed``.
    """

    def __init__(self, db):
        self._db = db
        self.opened = 0
        self.closed = 0

    def execute(self, query, bind_vars=None, batch_size=None, **cursor_options):
        """Run one writer AQL constant; ``cursor_options`` (``stream``, ``ttl``) are accepted.

        Raises as python-arango does: the configured ``server_error``; a 404 with error 1228
        for a database that does not exist; a 404 with error 1203 for an absent collection.
        """
        from consumer import writers as w

        bind = dict(bind_vars or {})
        name = bind.pop("@col")
        if self._db.server_error is not None:
            raise _arango_server_error(AQLQueryExecuteError, *self._db.server_error)
        if not self._db.db_exists:
            raise _arango_server_error(AQLQueryExecuteError, 1228, "database not found")
        if name not in self._db.collections:
            raise _arango_server_error(AQLQueryExecuteError, 1203, "collection or view not found")
        docs = list(self._db.collections[name].values())
        rel = bind.get("release")
        handlers = {
            w._AQL_ALL: lambda: docs,
            w._AQL_BY_KEYS: lambda: [d for d in docs if d["_key"] in bind["keys"]],
            w._AQL_EDGES_WITH_RELEASE: lambda: [d for d in docs if _prov_has(d, rel)],
            w._AQL_COUNT_EDGES_WITH_RELEASE: lambda: [sum(1 for d in docs if _prov_has(d, rel))],
            w._AQL_ENTITIES_TAGGED: lambda: [d for d in docs if _tagged(d, rel)],
            w._AQL_COUNT_ENTITIES_TAGGED: lambda: [sum(1 for d in docs if _tagged(d, rel))],
            w._AQL_HAS_ENTITY_TAGGED: lambda: [1 for d in docs if _tagged(d, rel)][:1],
            w._AQL_COUNTS_BY_TYPE: lambda: _group(docs, "type", None, bind),
            w._AQL_COUNTS_BY_TYPE_IN_RELEASE: lambda: _group(
                [d for d in docs if _tagged(d, rel)], "type", None, bind
            ),
            w._AQL_COUNTS_BY_PREDICATE: lambda: _group(docs, "predicate", None, bind),
            w._AQL_COUNTS_BY_PREDICATE_IN_RELEASE: lambda: _group(
                [d for d in docs if _prov_has(d, rel)], "predicate", None, bind
            ),
            w._AQL_BARE_ENTITIES: lambda: [d for d in docs if d.get("releases") == []],
            w._AQL_IDS_WITH_EDGES: lambda: sorted(
                {x for d in docs for x in (d["_from"], d["_to"]) if x in bind["ids"]}
            ),
            w._AQL_IDS_WITH_OTHER_EDGES: lambda: sorted(
                {
                    x
                    for d in docs
                    if d["_key"] not in bind["skip"]
                    for x in (d["_from"], d["_to"])
                    if x in bind["ids"]
                }
            ),
        }
        assert query in handlers, f"unexpected AQL (values must be bound): {query!r}"
        self.opened += 1
        return _FakeCursor(copy.deepcopy(handlers[query]()), self)


def _group(docs, field, _unused, bind):
    """``[value, count]`` rows, biggest first (ties by value), cut at ``bind["limit"]``."""
    counts = {}
    for d in docs:
        counts[d.get(field)] = counts.get(d.get(field), 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], str(kv[0])))
    return [[k, n] for k, n in ordered[: bind["limit"]]]


def _prov_has(doc, release):
    prov = doc.get("provenance")
    return isinstance(prov, list) and release in [
        p.get("release") for p in prov if isinstance(p, dict)
    ]


def _tagged(doc, release):
    rels = doc.get("releases")
    return isinstance(rels, list) and release in rels


class _CollectionTable(dict):
    """name -> {key: doc}; calling it lists collections, like python-arango's db.collections().

    Listing honours the owning database's ``db_exists`` and ``server_error`` knobs the way the
    driver does: it raises CollectionListError (404, error 1228) for a database that does not
    exist, and the configured error for a server that says no.
    """

    owner = None  # the FakeArangoDb this table belongs to, when there is one

    def __call__(self):
        if self.owner is not None:
            if self.owner.server_error is not None:
                raise _arango_server_error(CollectionListError, *self.owner.server_error)
            if not self.owner.db_exists:
                raise _arango_server_error(CollectionListError, 1228, "database not found")
        return [{"name": n, "system": False} for n in self]


class FakeArangoDb:
    """Mimics db.collection(name) / db.has_collection(name) on a python-arango database.

    Three knobs reproduce the states a consumer really passes through:
      * ``db_exists = False`` -- the fresh consumer stack, before arangorestore
        ``--create-database`` has made ``technology_kg``. has_collection() and count() both
        raise (HTTP 404), exactly as the driver does.
      * dropping a key from ``collections`` -- the database exists but the collection does
        not; count() on its (lazy) handle raises.
      * ``server_error = (error_code, message, status_code)`` -- the database is THERE but the
        server says no: a per-database ACL (401), a 500, a 503 from a node still in WAL
        recovery. python-arango raises the same exception classes as for a 404, which is
        precisely why entity_count() must not read these as "empty".
    """

    def __init__(self):
        # Both schema generations pre-seeded so a test can construct an
        # ArangoConsumerWriter against either without extra fixture wiring.
        self.collections = _CollectionTable(
            {
                "entities_v2": {},
                "relationships_v2": {},
                "entities_v3": {},
                "relationships_v3": {},
            }
        )
        self.collections.owner = self
        self.db_exists = True  # flip to False to simulate "database not found"
        self.server_error = None  # (error_code, message, status_code) to raise on any access
        self.aql = _FakeAql(self)
        self.delete_error_code = None  # set to make every delete_many entry fail with this code

    def has_collection(self, name):
        if self.server_error is not None:
            raise _arango_server_error(CollectionListError, *self.server_error)
        if not self.db_exists:
            raise _arango_server_error(CollectionListError, 1228, "database not found")
        return name in self.collections

    def collection(self, name):
        return _FakeCollection(self, name)  # lazy: no existence check, like the real client


@pytest.fixture
def fake_qdrant_client():
    return FakeQdrantClient()


@pytest.fixture
def fake_arango_db():
    return FakeArangoDb()
