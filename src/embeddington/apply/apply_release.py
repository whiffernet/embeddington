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
unchanged. Upsert bundles for different releases commute when the releases' docs agree on
the keys the merge does not combine (an edge's other keys are last-writer-wins; an
entity keeps its name, type and other keys from the stored doc). Deletes do not always
commute with another release's upserts, because an entity's ``source_documents``
carry no release tag and an entity delete leaves them in place.
"""

from collections.abc import Callable, Iterable

from embeddington import release_ops
from embeddington.apply.apply_diff import _require
from embeddington.apply.cursor import RELEASE_SCHEMA_MAJOR
from embeddington.apply.protocols import ReleaseArangoWriter, ReleaseQdrantWriter
from embeddington.errors import ManifestError, RecordError, SchemaVersionError
from embeddington.format import records
from embeddington.format.manifest import manifest_major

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


class _StorePreflight:
    """Read-only dry run of pass 2's merge rules against the pre-bundle store.

    Each record is checked with the same ``release_ops`` function pass 2 will
    call, against the document stored before the bundle, and the result is
    thrown away. Every key is read at most once. Only ``get_entity`` and
    ``get_edge`` are called on the writer.
    """

    _ABSENT = object()

    def __init__(self, arango, release):
        self._arango = arango
        self._release = release
        self._edges = {}
        self._entities = {}
        self._endpoints = {}  # edge key -> (_from, _to) first seen in this bundle

    def _stored(self, cache, read, key):
        """Return the stored doc for ``key`` (None when absent), reading it once."""
        doc = cache.get(key, self._ABSENT)
        if doc is self._ABSENT:
            doc = cache[key] = read(key)
        return doc

    def check(self, rec):
        """Raise RecordError if pass 2 would fail to merge ``rec`` with the store.

        A malformed value that makes a merge rule raise TypeError or ValueError
        (for example a non-numeric confidence) is reported as a RecordError.
        """
        try:
            self._check(rec)
        except (TypeError, ValueError) as exc:
            raise RecordError(
                f"cannot merge {rec['op']} {rec['kind']} {rec.get('_key')!r}: {exc}"
            ) from exc

    def _check(self, rec):
        op, kind = rec["op"], rec["kind"]
        if kind == "edge":
            stored = self._stored(self._edges, self._arango.get_edge, rec["_key"])
            if op == "upsert":
                self._check_endpoints(rec)
                incoming = {**rec["doc"], "_from": rec["_from"], "_to": rec["_to"]}
                release_ops.merge_edge_provenance(stored, incoming, self._release)
            elif stored is not None:
                release_ops.trim_edge_provenance(stored, self._release)
        elif kind == "entity":
            stored = self._stored(self._entities, self._arango.get_entity, rec["_key"])
            if op == "upsert":
                release_ops.merge_entity(stored, rec["doc"], self._release)
            elif stored is not None:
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
    for rec in record_iter:
        if not isinstance(rec, dict):
            raise RecordError(f"record {count} is not an object")
        if count == 0:
            _check_header(rec, release)
        elif records.is_header(rec):
            raise RecordError(f"record {count} is a second header")
        else:
            records.validate_release_record(rec, release)
            _require(rec, *_REQUIRED_FIELDS[(rec["op"], rec["kind"])])
            preflight.check(rec)
        count += 1
    if count == 0:
        raise RecordError("bundle is empty; a header record is required")
    return count


def _apply_edge_upsert(rec, release, arango):
    """Merge one release's edge into the stored edge and write the result."""
    key, from_, to, doc = rec["_key"], rec["_from"], rec["_to"], rec["doc"]
    # The stored read carries _from/_to; the record carries them beside the doc.
    incoming = {**doc, "_from": from_, "_to": to}
    merged = release_ops.merge_edge_provenance(arango.get_edge(key), incoming, release)
    arango.put_edge(key, from_, to, merged)


def _apply_edge_delete(rec, release, arango):
    """Drop one release's entries from an edge, deleting it when none remain."""
    key = rec["_key"]
    stored = arango.get_edge(key)
    if stored is None:
        return
    trimmed = release_ops.trim_edge_provenance(stored, release)
    if trimmed is None:
        arango.delete_edge(key)
    else:
        arango.put_edge(key, stored["_from"], stored["_to"], trimmed)


def _apply_entity_delete(rec, release, arango):
    """Drop one release from an entity, deleting it when nothing still holds it."""
    key = rec["_key"]
    stored = arango.get_entity(key)
    if stored is None:
        return
    # Checked now, in file order, so earlier edge deletes in this bundle count.
    has_edges = arango.entity_has_edges(arango.entity_id(key))
    kept = release_ops.drop_release_from_entity(stored, release, has_edges)
    if kept is None:
        arango.delete_entity(key)
    else:
        arango.put_entity(key, kept)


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
            hands back the same exhausted iterator twice; if the bundle changes
            between passes; or if a stored document cannot be merged (for
            example a stored edge with no provenance list). All of these are
            raised before any write.
        SchemaVersionError: If the header's schema major is not 5.
    """
    first = open_records()
    expected = _validate_bundle(first, release, arango)

    second = open_records()
    if second is first and iter(second) is second:
        raise RecordError("open_records must return a fresh iterable on each call")

    header = None
    counts = {"points": 0, "entities": 0, "edges": 0, "deletes": 0}
    seen = 0
    for rec in second:
        seen += 1
        if records.is_header(rec):
            header = rec["_hdr"]
            continue
        # Cheap re-check in case the source changed between passes.
        records.validate_release_record(rec, release)
        op, kind = rec["op"], rec["kind"]
        if op == "upsert":
            if kind == "point":
                qdrant.upsert_point(rec["id"], rec["vector"], rec["payload"])
                counts["points"] += 1
            elif kind == "entity":
                key = rec["_key"]
                merged = release_ops.merge_entity(arango.get_entity(key), rec["doc"], release)
                arango.put_entity(key, merged)
                counts["entities"] += 1
            else:  # edge
                _apply_edge_upsert(rec, release, arango)
                counts["edges"] += 1
        else:  # delete
            if kind == "point":
                qdrant.delete_points_by_filename_in_release(rec["filename"], release)
            elif kind == "entity":
                _apply_entity_delete(rec, release, arango)
            else:  # edge
                _apply_edge_delete(rec, release, arango)
            counts["deletes"] += 1

    if seen != expected:
        raise RecordError(f"bundle changed between passes: validated {expected}, applied {seen}")
    return {"header": header, "counts": counts}
