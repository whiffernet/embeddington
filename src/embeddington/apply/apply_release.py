"""Apply one release's (schema major 5) diff bundle onto a store shared by several releases.

A per-release bundle only ever speaks for its own release. Points are deleted only
where both the filename and the release match; edges and entities are merged with
what the store already holds, so the data other releases put there survives (see
``embeddington.release_ops`` for the merge rules).

The apply runs in two passes over the bundle. Pass 1 writes nothing: it validates
every record, then dry-runs the same merge rules pass 2 will use against the
documents already stored (reads only), so a truncated or malformed bundle, or one
that cannot merge with what is stored, is refused whole, a bad line at the very end
included. That guarantee assumes ``open_records()`` yields the same records on both
calls. Pass 2 applies the records in file order. Every write is a keyed merge or a
delete that tolerates an absent target, so re-applying a bundle leaves the store
unchanged, with one exception: an entity delete that comes before the delete of the last
edge that kept the entity finds no such edge the second time. Upsert bundles for
different releases commute when the releases' docs agree on
the keys the merge does not combine (an edge's other keys are last-writer-wins; an
entity keeps its name, type and other keys from the stored doc). Deletes do not always
commute with another release's upserts, because an entity's ``source_documents``
carry no release tag and an entity delete leaves them in place.

Both passes work in batches, because a request per record takes hours for a large bundle.
The documents a batch needs are read together, the merge rules run on them in memory in
file order, and what came of it is written together. The stores end up as if each record
had been read, merged and written by itself (see ``_GraphBatches`` and ``_PointBatches``).
"""

from collections import Counter
from collections.abc import Callable, Iterable

from embeddington import release_ops
from embeddington.apply.apply_diff import _require
from embeddington.apply.cursor import RELEASE_SCHEMA_MAJOR
from embeddington.apply.protocols import ReleaseArangoWriter, ReleaseQdrantWriter
from embeddington.errors import ManifestError, RecordError, SchemaVersionError
from embeddington.format import records
from embeddington.format.manifest import manifest_major

GRAPH_BATCH = 1000  # relationship and entity records read, merged and written together
POINT_BATCH = 256  # points per upsert, and files per delete

# Fields each (op, kind) needs at apply time, checked in pass 1 so pass 2 never
# meets a record it cannot apply.
_REQUIRED_FIELDS = {
    ("upsert", "point"): ("id", "vector", "payload"),
    ("upsert", "entity"): ("_key", "doc"),
    ("upsert", "edge"): ("_key", "_from", "_to", "doc"),
    ("delete", "point"): ("filename",),
    ("delete", "entity"): ("_key",),
    ("delete", "edge"): ("_key",),
}

_COUNTED_AS = {"point": "points", "entity": "entities", "edge": "edges"}


def _check_header(rec, release):
    """Raise unless ``rec`` is a schema major 5 header for ``release``.

    Raises:
        RecordError: If ``rec`` is not a header, or names another release.
        SchemaVersionError: If the header's ``schema_version`` major is not 5
            or cannot be read.
    """
    if not records.is_header(rec):
        raise RecordError("bundle must start with a header record")
    try:
        major = manifest_major(rec["_hdr"])
    except ManifestError as exc:
        raise SchemaVersionError("bundle header has no readable schema_version") from exc
    if major != RELEASE_SCHEMA_MAJOR:
        raise SchemaVersionError(
            f"bundle header schema major {major} is not {RELEASE_SCHEMA_MAJOR}"
        )
    records.validate_release_record(rec, release)


def _check_record(rec, release):
    """Raise RecordError unless a non-header record is one both passes can work with.

    A key that can't name a document is refused here: a read of many keys reports it as
    absent, and only the write, with other batches already written, would fail.
    """
    records.validate_release_record(rec, release)
    op, kind = rec["op"], rec["kind"]
    _require(rec, *_REQUIRED_FIELDS[(op, kind)])
    if kind == "point":
        return
    key = rec["_key"]
    if not isinstance(key, str) or not key or "/" in key or key in (".", ".."):
        raise RecordError(f"{op} {kind} _key {key!r} is not a document key")
    if (op, kind) == ("upsert", "edge"):
        for end in ("_from", "_to"):
            if not isinstance(rec[end], str):
                raise RecordError(f"edge {key!r} {end} {rec[end]!r} is not a document handle")


def _read_docs(recs, arango):
    """Read the stored documents a batch of edge and entity records is about.

    Returns:
        ``(edges, entities)``: two dicts of stored documents by key, without absent ones. A
        kind with no record in the batch costs no request.
    """
    keys = {"edge": {}, "entity": {}}  # dicts for their order, and to ask for a key once
    for rec in recs:
        keys[rec["kind"]][rec["_key"]] = None
    edges = arango.get_edges(list(keys["edge"])) if keys["edge"] else {}
    entities = arango.get_entities(list(keys["entity"])) if keys["entity"] else {}
    return edges, entities


class _StorePreflight:
    """Read-only dry run of pass 2's merge rules against the pre-bundle store.

    Each record is checked with the same ``release_ops`` function pass 2 will
    call, against the document stored before the bundle, and the result is
    thrown away. Only ``get_entities`` and ``get_edges`` are called on the writer,
    and their documents are kept for one batch only: nothing is written in this
    pass, so a later batch reads the same.
    """

    def __init__(self, arango, release):
        self._arango = arango
        self._release = release
        self._endpoints = {}  # edge key -> (_from, _to) first seen in this bundle

    def check(self, recs):
        """Raise RecordError if pass 2 would fail to merge one of ``recs`` with the store.

        A malformed value that makes a merge rule raise TypeError or ValueError
        (for example a non-numeric confidence) is reported as a RecordError.
        """
        edges, entities = _read_docs(recs, self._arango)
        for rec in recs:
            stored = (edges if rec["kind"] == "edge" else entities).get(rec["_key"])
            try:
                self._check(rec, stored)
            except (TypeError, ValueError) as exc:
                raise RecordError(
                    f"cannot merge {rec['op']} {rec['kind']} {rec['_key']!r}: {exc}"
                ) from exc

    def _check(self, rec, stored):
        if rec["op"] == "upsert":
            if rec["kind"] == "edge":
                self._check_endpoints(rec)
                release_ops.merge_edge_provenance(stored, _incoming_edge(rec), self._release)
            else:
                release_ops.merge_entity(stored, rec["doc"], self._release)
        elif stored is not None:
            if rec["kind"] == "edge":
                release_ops.trim_edge_provenance(stored, self._release)
            else:
                # has_edges=True never deletes, so this checks the shape only.
                release_ops.drop_release_from_entity(stored, self._release, True)

    def _check_endpoints(self, rec):
        """Refuse an edge key whose records disagree on ``_from``/``_to``."""
        ends = (rec["_from"], rec["_to"])
        first = self._endpoints.setdefault(rec["_key"], ends)
        if first != ends:
            raise RecordError(
                f"edge {rec['_key']!r} has endpoints {ends!r} here but {first!r} "
                "earlier in the bundle"
            )


def _incoming_edge(rec):
    """Return an edge record's doc with the endpoints, as a stored edge carries them."""
    return {**rec["doc"], "_from": rec["_from"], "_to": rec["_to"]}


def _validate_bundle(record_iter, release, arango):
    """Pass 1: validate the whole bundle without writing anything.

    Args:
        record_iter: The bundle's records, in file order.
        release: The release the bundle must belong to.
        arango: The writer to read stored docs from (reads only).

    Returns:
        The number of records seen, header included.

    Raises:
        RecordError: On a missing, misplaced or repeated header, any record
            that is malformed or belongs to another release, a stored doc
            pass 2 could not merge with (for example an edge with no
            provenance list), or an edge key whose records disagree on
            endpoints.
        SchemaVersionError: If the header's schema major is not 5.
    """
    preflight = _StorePreflight(arango, release)
    count = 0
    unchecked: list[dict] = []
    try:
        for rec in record_iter:
            if not isinstance(rec, dict):
                raise RecordError(f"record {count} is not an object")
            if count == 0:
                _check_header(rec, release)
            elif records.is_header(rec):
                raise RecordError(f"record {count} is a second header")
            else:
                _check_record(rec, release)
                if rec["kind"] != "point":
                    unchecked.append(rec)
            count += 1
            if len(unchecked) >= GRAPH_BATCH:
                batch, unchecked = unchecked, []
                preflight.check(batch)
    except Exception:
        # The first bad record is the one to name, and it may be among those that wait.
        preflight.check(unchecked)
        raise
    preflight.check(unchecked)
    if count == 0:
        raise RecordError("bundle is empty; a header record is required")
    return count


class _PointBatches:
    """Collects point upserts and file deletes, and sends them together.

    A flush sends the deletes first. That is the same as file order as long as no waiting
    upsert put a point into a file that is deleted after it, so such a delete sends what
    waits before it is taken in. A point upserted twice goes out once, as it was last.
    """

    def __init__(self, qdrant, release):
        self._qdrant = qdrant
        self._release = release
        self._points = {}  # repr of the id (1 and "1" are two) -> (id, vector, payload)
        self._filenames = {}  # a dict for its order

    def upsert(self, rec):
        """Take in a point upsert."""
        # Taken out first, so that it takes the last place: a UUID has more than one spelling.
        self._points.pop(repr(rec["id"]), None)
        self._points[repr(rec["id"])] = (rec["id"], rec["vector"], rec["payload"])
        if len(self._points) >= POINT_BATCH:
            self.flush()

    def delete_file(self, filename):
        """Take in the delete of one file's points."""
        if any(self._may_match(p, filename) for _, _, p in self._points.values()):
            self.flush()
        self._filenames[filename] = None
        if len(self._filenames) >= POINT_BATCH:
            self.flush()

    @staticmethod
    def _may_match(payload, filename):
        """Whether a delete of ``filename`` could hit this payload (a list matches by element)."""
        held = payload.get("filename")
        return held == filename or not isinstance(held, str)

    def flush(self):
        """Send what waits."""
        if self._filenames:
            self._qdrant.delete_points_by_filenames_in_release(list(self._filenames), self._release)
        if self._points:
            self._qdrant.upsert_points(self._points.values(), batch=POINT_BATCH)
        self._filenames, self._points = {}, {}


class _GraphBatches:
    """Collects edge and entity records, and merges and writes them a batch at a time."""

    def __init__(self, arango, release):
        self._arango = arango
        self._release = release
        self._recs = []

    def add(self, rec):
        """Take in an edge or entity record."""
        self._recs.append(rec)
        if len(self._recs) >= GRAPH_BATCH:
            self.flush()

    def flush(self):
        """Replay the waiting records in file order on their documents, and write the result.

        Entities are written before edges. If the apply stops in between and the bundle is
        applied again, an entity's delete then meets the edges it met the first time. The
        other way around, it could be kept by an edge that comes only after it.
        """
        recs, self._recs = self._recs, []
        if not recs:
            return
        stored_edges, stored_entities = _read_docs(recs, self._arango)
        edges, entities = self._replay(recs, stored_edges, stored_entities)
        self._arango.put_entities(list(entities.values()))
        self._arango.delete_entities([k for k in stored_entities if k not in entities])
        self._arango.put_edges(list(edges.values()))
        self._arango.delete_edges([k for k in stored_edges if k not in edges])

    def _replay(self, recs, stored_edges, stored_entities):
        """Run the merge rules over ``recs`` in file order, without a request per record.

        Whether an edge touches an entity is judged at the entity's delete: by the edges this
        batch has no record of, which it can't change, and by its own edges as they are then.

        Returns:
            ``(edges, entities)``: the documents there are after the batch, by key, of all
            the keys it has a record of.
        """
        edges, entities = dict(stored_edges), dict(stored_entities)
        ends = Counter(e[end] for e in edges.values() for end in ("_from", "_to"))
        touched = self._touched_by_other_edges(recs)
        for rec in recs:
            key, upsert = rec["_key"], rec["op"] == "upsert"
            if rec["kind"] == "edge":
                before = edges.pop(key, None)
                if upsert:
                    after = release_ops.merge_edge_provenance(
                        before, _incoming_edge(rec), self._release
                    )
                else:
                    after = before and release_ops.trim_edge_provenance(before, self._release)
                if before:
                    ends.subtract((before["_from"], before["_to"]))
                if after:
                    edges[key] = {**after, "_key": key}
                    ends.update((after["_from"], after["_to"]))
            else:
                before = entities.pop(key, None)
                if upsert:
                    after = release_ops.merge_entity(before, rec["doc"], self._release)
                else:
                    handle = self._arango.entity_id(key)
                    has_edges = handle in touched or ends[handle] > 0
                    after = before and release_ops.drop_release_from_entity(
                        before, self._release, has_edges
                    )
                if after:
                    entities[key] = {**after, "_key": key}
        return edges, entities

    def _touched_by_other_edges(self, recs):
        """Return the handles of the entities to delete that an edge not in ``recs`` touches."""
        doomed = {r["_key"]: None for r in recs if (r["op"], r["kind"]) == ("delete", "entity")}
        if not doomed:
            return set()
        return self._arango.entity_ids_with_edges_excluding(
            [self._arango.entity_id(key) for key in doomed],
            list({r["_key"]: None for r in recs if r["kind"] == "edge"}),
        )


def apply_release_diff(
    open_records: Callable[[], Iterable[dict]],
    release: str,
    qdrant: ReleaseQdrantWriter,
    arango: ReleaseArangoWriter,
) -> dict:
    """Apply one release's bundle in merge mode, refusing it whole if any record is bad.

    Args:
        open_records: Returns a fresh iterable over the bundle's decoded records
            each time it is called. It is called twice: once to validate, once
            to apply.
        release: The release this bundle is for. The header and every record
            must name it.
        qdrant: A ReleaseQdrantWriter.
        arango: A ReleaseArangoWriter.

    Returns:
        dict with keys ``header`` (the bundle's ``_hdr`` dict) and ``counts``
        (``points``/``entities``/``edges`` upserts applied, and ``deletes``, the
        number of tombstones of every kind, including those whose target was
        already absent).

    Raises:
        RecordError: If any record is malformed, belongs to another release, or
            the header is missing, misplaced or repeated; if ``open_records``
            hands back the same exhausted iterator twice; or if a stored document
            cannot be merged (for example a stored edge with no provenance list).
            All of these are raised before any write. Also if the bundle changes
            between passes, which can show only after a part of it is written.
        SchemaVersionError: If the header's schema major is not 5.
    """
    first = open_records()
    expected = _validate_bundle(first, release, arango)

    second = open_records()
    if second is first and iter(second) is second:
        raise RecordError("open_records must return a fresh iterable on each call")

    header = None
    counts = {"points": 0, "entities": 0, "edges": 0, "deletes": 0}
    points, graph = _PointBatches(qdrant, release), _GraphBatches(arango, release)
    seen = 0
    for rec in second:
        seen += 1
        if records.is_header(rec):
            header = rec["_hdr"]
            continue
        # Cheap re-check in case the source changed between passes.
        _check_record(rec, release)
        op, kind = rec["op"], rec["kind"]
        if kind != "point":
            graph.add(rec)
        elif op == "upsert":
            points.upsert(rec)
        else:
            points.delete_file(rec["filename"])
        counts["deletes" if op == "delete" else _COUNTED_AS[kind]] += 1
    points.flush()
    graph.flush()

    if seen != expected:
        raise RecordError(f"bundle changed between passes: validated {expected}, applied {seen}")
    return {"header": header, "counts": counts}
