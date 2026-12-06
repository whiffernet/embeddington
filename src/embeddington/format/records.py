"""Builders, encoder, and decoder for diff-bundle records (one JSON object per line)."""

import json

from embeddington.errors import RecordError

_VALID_KINDS = {"point", "entity", "edge"}
_VALID_OPS = {"upsert", "delete"}


def header(schema_version, prev_sha, head_sha, points, entities, edges, release=None):
    """Build a bundle header record.

    Args:
        schema_version: Semver string governing compatibility (e.g. "1.0").
        prev_sha: The source git SHA this bundle applies on top of.
        head_sha: The source git SHA this bundle advances the cursor to.
        points: Count of point upserts in the bundle.
        entities: Count of entity upserts.
        edges: Count of edge upserts.
        release: Release name for a per-release (v5) bundle. Omitted from the
            header when None, so v4 headers are unchanged.

    Returns:
        A header record dict shaped ``{"_hdr": {...}}``.
    """
    hdr = {
        "schema_version": schema_version,
        "prev_sha": prev_sha,
        "head_sha": head_sha,
        "points": points,
        "entities": entities,
        "edges": edges,
    }
    if release is not None:
        hdr["release"] = release
    return {"_hdr": hdr}


def point_upsert(point_id, vector, payload):
    """Build a Qdrant point upsert record.

    Args:
        point_id: Unique identifier for the Qdrant point.
        vector: Embedding vector as a list of floats.
        payload: Metadata dict to store alongside the vector.

    Returns:
        A record dict with op="upsert", kind="point".
    """
    return {
        "op": "upsert",
        "kind": "point",
        "id": point_id,
        "vector": vector,
        "payload": payload,
    }


def entity_upsert(key, doc):
    """Build an Arango entity (vertex) upsert record.

    Args:
        key: ArangoDB _key for the entity document.
        doc: Attribute dict for the entity vertex.

    Returns:
        A record dict with op="upsert", kind="entity".
    """
    return {"op": "upsert", "kind": "entity", "_key": key, "doc": doc}


def edge_upsert(key, from_, to, predicate, doc):
    """Build an Arango relationship (edge) upsert record.

    Args:
        key: ArangoDB _key for the edge document.
        from_: Full ArangoDB document handle for the source vertex.
        to: Full ArangoDB document handle for the target vertex.
        predicate: Relationship label (e.g. "DEPENDS_ON").
        doc: Extra attributes to store on the edge.

    Returns:
        A record dict with op="upsert", kind="edge".
    """
    return {
        "op": "upsert",
        "kind": "edge",
        "_key": key,
        "_from": from_,
        "_to": to,
        "predicate": predicate,
        "doc": doc,
    }


def point_delete_by_filename(filename):
    """Build a tombstone deleting all points whose payload.filename matches.

    Args:
        filename: The filename value to match against payload.filename.

    Returns:
        A record dict with op="delete", kind="point".
    """
    return {"op": "delete", "kind": "point", "filename": filename}


def entity_delete(key):
    """Build a tombstone deleting one entity by _key.

    Args:
        key: ArangoDB _key of the entity to delete.

    Returns:
        A record dict with op="delete", kind="entity".
    """
    return {"op": "delete", "kind": "entity", "_key": key}


def edge_delete(key):
    """Build a tombstone deleting one edge by _key.

    Args:
        key: ArangoDB _key of the edge to delete.

    Returns:
        A record dict with op="delete", kind="edge".
    """
    return {"op": "delete", "kind": "edge", "_key": key}


def is_header(record):
    """Return True if the record is a bundle header.

    Args:
        record: A decoded record dict.

    Returns:
        True when the record contains a ``_hdr`` key.
    """
    return isinstance(record, dict) and "_hdr" in record


def validate(record):
    """Raise RecordError if the record is not a well-formed header/upsert/delete.

    Args:
        record: A decoded record dict.

    Raises:
        RecordError: On unknown op, unknown kind, or missing structure.
    """
    if is_header(record):
        return
    op = record.get("op")
    kind = record.get("kind")
    if op not in _VALID_OPS:
        raise RecordError(f"unknown op: {op!r}")
    if kind not in _VALID_KINDS:
        raise RecordError(f"unknown kind: {kind!r}")


def in_release(record, release):
    """Return a copy of a record tagged with the release it belongs to.

    Args:
        record: A record dict from one of the builders.
        release: The release name.

    Returns:
        A new dict equal to ``record`` plus ``"release": release``.
    """
    return {**record, "release": release}


def point_delete_in_release(release, filename):
    """Build a per-release tombstone for points matching a filename.

    Args:
        release: The release name.
        filename: The payload.filename value to match.

    Returns:
        A point delete record tagged with ``release``.
    """
    return in_release(point_delete_by_filename(filename), release)


def edge_delete_in_release(release, key):
    """Build a per-release tombstone for one edge.

    Args:
        release: The release name.
        key: ArangoDB _key of the edge.

    Returns:
        An edge delete record tagged with ``release``.
    """
    return in_release(edge_delete(key), release)


def entity_delete_in_release(release, key):
    """Build a per-release tombstone for one entity.

    Args:
        release: The release name.
        key: ArangoDB _key of the entity.

    Returns:
        An entity delete record tagged with ``release``.
    """
    return in_release(entity_delete(key), release)


def _nonempty_str(value):
    """Return True when ``value`` is a non-empty string."""
    return isinstance(value, str) and bool(value)


def validate_release_record(record, release):
    """Raise RecordError unless a record is well formed and belongs to ``release``.

    Runs :func:`validate` first. A header must carry ``_hdr.release == release``.
    Every other record must carry ``release == release`` plus per-kind rules:
    point upserts need ``payload.release``; point deletes need ``filename``; edge
    upserts need a non-empty ``doc.provenance`` list whose entries all name this
    release; entity upserts need ``doc.releases == [release]``; edge and entity
    deletes need ``_key``.

    Args:
        record: A decoded record dict.
        release: The release the bundle is for.

    Raises:
        RecordError: On any violation; the message names the failing field.
    """
    validate(record)
    if is_header(record):
        if record["_hdr"].get("release") != release:
            raise RecordError(f"header release {record['_hdr'].get('release')!r} != {release!r}")
        return
    if record.get("release") != release:
        raise RecordError(f"record release {record.get('release')!r} != {release!r}")
    op, kind = record["op"], record["kind"]
    if op == "upsert":
        if kind == "point":
            payload = record.get("payload")
            if not isinstance(payload, dict) or payload.get("release") != release:
                raise RecordError(f"point payload.release must be {release!r}")
        elif kind == "edge":
            doc = record.get("doc")
            prov = doc.get("provenance") if isinstance(doc, dict) else None
            if not isinstance(prov, list) or not prov:
                raise RecordError("edge doc.provenance must be a non-empty list")
            for entry in prov:
                if not isinstance(entry, dict) or entry.get("release") != release:
                    raise RecordError(f"edge provenance entry is not from release {release!r}")
        else:
            doc = record.get("doc")
            if not isinstance(doc, dict) or doc.get("releases") != [release]:
                raise RecordError(f"entity doc.releases must be exactly [{release!r}]")
    elif kind == "point":
        if not _nonempty_str(record.get("filename")):
            raise RecordError("point delete requires filename to be a non-empty string")
    elif not _nonempty_str(record.get("_key")):
        raise RecordError(f"{kind} delete requires _key to be a non-empty string")


def encode(record):
    """Serialize a record dict to a single JSON line (sorted keys for determinism).

    Args:
        record: A record dict produced by one of the builder functions.

    Returns:
        A JSON string with sorted keys and no trailing newline.
    """
    return json.dumps(record, sort_keys=True, ensure_ascii=False)


def decode(line):
    """Parse and validate a JSON line into a record dict.

    Args:
        line: A single JSON line string.

    Returns:
        A validated record dict.

    Raises:
        RecordError: On invalid JSON or a malformed record.
    """
    try:
        record = json.loads(line)
    except json.JSONDecodeError as exc:
        raise RecordError(f"invalid JSON: {exc}") from exc
    validate(record)
    return record
