"""Store-level primitives for one release: look for it, count it, and remove it.

Everything here takes already-built writers (or ``StoreEndpoints`` for the one function
that talks HTTP), so the engine never reads a default store address on its own. The merge
and trim rules are not here: edge trimming and entity untagging come from
``embeddington.release_ops`` and nowhere else.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from consumer import lexical_index
from embeddington import release_ops

ARANGO_BATCH = 1000  # entities fetched, checked and deleted per call in the orphan pass and sweep


@dataclass(frozen=True, repr=False)
class StoreEndpoints:
    """Where the two stores live and how to log in; a pure parameter bundle.

    Attributes:
        qdrant_url: Qdrant base URL.
        collection: Qdrant collection name.
        arango_url: Arango base URL.
        database: Arango database name.
        username: Arango user.
        password: Arango password. Never shown by ``repr()`` or ``str()``.
        kg_schema: KG schema tag ("v2" or "v3"); see ``apply.schema_names``.
    """

    qdrant_url: str
    collection: str
    arango_url: str
    database: str
    username: str
    password: str
    kg_schema: str

    def __repr__(self) -> str:
        """Render every field except the password, which is masked."""
        return (
            f"StoreEndpoints(qdrant_url={self.qdrant_url!r}, collection={self.collection!r}, "
            f"arango_url={self.arango_url!r}, database={self.database!r}, "
            f"username={self.username!r}, password='***', kg_schema={self.kg_schema!r})"
        )


@dataclass(frozen=True)
class ReleaseCounts:
    """How much of one release the stores hold."""

    points: int
    entities: int
    edges: int


@dataclass(frozen=True)
class RemovalCounts:
    """What ``remove_release_data`` did."""

    points: int
    edges_trimmed: int
    edges_deleted: int
    entities_untagged: int
    entities_deleted: int


def count_release(qdrant, arango, release: str) -> ReleaseCounts:
    """Count one release's points, tagged entities and edges.

    Args:
        qdrant: A Qdrant writer with ``count_points_in_release``.
        arango: An Arango writer with ``count_entities_tagged`` and ``count_edges_with_release``.
        release: The release name.

    Returns:
        The three counts.
    """
    return ReleaseCounts(
        points=qdrant.count_points_in_release(release),
        entities=arango.count_entities_tagged(release),
        edges=arango.count_edges_with_release(release),
    )


def emptied(qdrant, arango, release: str) -> bool:
    """Whether a release this install holds is gone from a store.

    It is when Qdrant has no point of it or ArangoDB no entity of it, also because the
    collection or the database is gone altogether. One record is looked for in each store,
    nothing is counted. Both are always asked: when one of them can't tell, nobody knows what
    the release is missing, so that is an error, whatever the other one said.

    Args:
        qdrant: A Qdrant writer with ``has_points_in_release``.
        arango: An Arango writer with ``has_entities_tagged``.
        release: The release name.

    Returns:
        Whether either store holds nothing of it.

    Raises:
        Exception: What a store raises when it can't tell: it is still starting, it is down, it
            refuses the login, it ran out of time.
    """
    points = qdrant.has_points_in_release(release)
    entities = arango.has_entities_tagged(release)
    return not (points and entities)


def holds_any(qdrant, arango, release: str) -> bool:
    """Whether either store holds a point or an entity of ``release``; see `emptied`."""
    return qdrant.has_points_in_release(release) or arango.has_entities_tagged(release)


def ensure_payload_indexes(endpoints: StoreEndpoints) -> dict[str, str]:
    """Make sure the ``release`` and ``filename`` payload indexes exist.

    Qdrant answers "created" and "already there" the same way for our purposes, so each
    outcome is ``"ensured"``.

    Args:
        endpoints: The stores to talk to (only the Qdrant half is used).

    Returns:
        ``{field_name: outcome}`` for ``release`` and ``filename``.

    Raises:
        LexicalIndexError: A create call failed.
    """
    lexical_index.ensure_release_index(endpoints.qdrant_url, endpoints.collection)
    lexical_index.ensure_filename_index(endpoints.qdrant_url, endpoints.collection)
    return {"release": "ensured", "filename": "ensured"}


LEXICAL_TIMEOUT = 300.0  # seconds per Qdrant call; a large release's pages are big (R44)


def ensure_lexical_index(endpoints: StoreEndpoints) -> str:
    """Fill ``chunk_text`` where it is missing and make sure its full-text index exists.

    The lexical search lane reads ``chunk_text``. A baseline's points and a diff's new points
    arrive without it, so after every change the engine runs this: it touches only points that
    still lack the field (one empty scroll page when none do), then (re-)ensures the index.

    Args:
        endpoints: The stores to talk to (only the Qdrant half is used).

    Returns:
        The index status after the pass (``"ready"``, ``"building"``, ...).

    Raises:
        LexicalIndexError: A scroll, payload write or index create failed.
    """
    return lexical_index.incremental_chunk_text_index(
        endpoints.qdrant_url, endpoints.collection, timeout=LEXICAL_TIMEOUT
    )


def _delete_bare_orphans(arango, release: str, endpoints: set[str]) -> int:
    """Delete untagged entities among ``endpoints`` that no edge touches any more.

    The endpoints are fetched ``ARANGO_BATCH`` keys at a time, as the drop's preview reads them:
    a large release deletes hundreds of thousands of edges, and their ends must not all be held
    in memory at once. The edge pass is finished before this runs, and deleting entities changes
    no edge, so each batch's "still touched by an edge" answer is final.

    Args:
        arango: An Arango writer.
        release: The release being removed (passed through to the untag rule).
        endpoints: Entity handles (``<collection>/<key>``) at the ends of deleted edges.

    Returns:
        How many entities were deleted.
    """
    keys = sorted(handle.split("/", 1)[1] for handle in endpoints)
    deleted = 0
    for start in range(0, len(keys), ARANGO_BATCH):
        chunk = keys[start : start + ARANGO_BATCH]
        bare = [
            e
            for e in arango.get_entities(chunk).values()
            if isinstance(e.get("releases"), list) and not e["releases"]
        ]
        if not bare:
            continue
        touched = arango.entity_ids_with_edges([arango.entity_id(e["_key"]) for e in bare])
        doomed = [
            e["_key"]
            for e in bare
            if release_ops.drop_release_from_entity(
                e, release, arango.entity_id(e["_key"]) in touched
            )
            is None
        ]
        deleted += arango.delete_entities(doomed)
    return deleted


def sweep_pages(arango, release: str) -> Iterator[tuple[list[dict], list[str]]]:
    """Read the sweep's candidates a page at a time and pick the ones it deletes; reads only.

    The candidates are the entities whose ``releases`` list is empty, ``ARANGO_BATCH`` at a
    time. The sweep deletes those that no edge touches: the ones ``release_ops``' untag rule
    leaves nothing of. A drop killed after its edge pass and before its orphan pass reached
    them leaves such entities: they hold no release and nothing points at them, and the ends of
    the edges a later run deletes do not include them. An entity that holds a release, or that
    any edge touches, is never picked.

    This is the one place the choice is made. The removal deletes what it picks, a drop's
    preview counts it, and a drop's journal keeps every candidate page, so the preview always
    promises what the removal does (R22b) and a rollback can put back all of it.

    Args:
        arango: An Arango writer.
        release: The release being removed (passed through to the untag rule).

    Yields:
        ``(candidates, keys)``: a page of entity documents with an empty ``releases`` list,
        and the keys among them the sweep deletes (possibly none).
    """
    for bare in arango.iter_bare_entities(ARANGO_BATCH):
        handles = [arango.entity_id(e["_key"]) for e in bare]
        touched = arango.entity_ids_with_edges(handles)
        keys = [
            e["_key"]
            for e, handle in zip(bare, handles, strict=True)
            if release_ops.drop_release_from_entity(e, release, handle in touched) is None
        ]
        yield bare, keys


def _sweep_bare_entities(arango, release: str) -> int:
    """Delete what ``sweep_pages`` picks: every entity with no release and no edge.

    The walk's result is fixed when it starts, so the deletes made between pages cannot
    change it.

    Returns:
        How many entities were deleted.
    """
    deleted = 0
    for _, keys in sweep_pages(arango, release):
        if keys:
            deleted += arango.delete_entities(keys)
    return deleted


def remove_release_data(release: str, *, qdrant, arango) -> RemovalCounts:
    """Remove one release's data from both stores, leaving every other release intact.

    The order matters: points first, then edges, then entities. An entity is deleted only
    if no edge touches it, and that is asked AFTER the edge pass, so an entity whose only
    edges were this release's goes too. Last, every entity left with no release and no edge
    is swept, whichever run left it. This touches no state and writes no journal; it refuses
    nothing.

    Args:
        release: The release to remove.
        qdrant: A Qdrant writer.
        arango: An Arango writer.

    Returns:
        What was removed or rewritten.

    Raises:
        RecordError: A stored edge or entity is malformed (propagated, never swallowed).
    """
    points = qdrant.count_points_in_release(release)
    qdrant.delete_points_in_release(release)

    edges_trimmed = edges_deleted = 0
    orphan_candidates: set[str] = set()  # endpoints of edges that were deleted outright
    for batch in arango.iter_edges_with_release(release):
        keep, doomed = [], []
        for edge in batch:
            trimmed = release_ops.trim_edge_provenance(edge, release)
            if trimmed is None:
                doomed.append(edge)
            else:
                keep.append(trimmed)
        arango.put_edges(keep)
        edges_deleted += arango.delete_edges([e["_key"] for e in doomed])
        edges_trimmed += len(keep)
        for edge in doomed:
            orphan_candidates.update((edge["_from"], edge["_to"]))

    entities_untagged = entities_deleted = 0
    for batch in arango.iter_entities_tagged(release):
        touched = arango.entity_ids_with_edges([arango.entity_id(e["_key"]) for e in batch])
        keep, doomed = [], []
        for entity in batch:
            has_edges = arango.entity_id(entity["_key"]) in touched
            updated = release_ops.drop_release_from_entity(entity, release, has_edges)
            if updated is None:
                doomed.append(entity["_key"])
            else:
                keep.append(updated)
        arango.put_entities(keep)
        entities_deleted += arango.delete_entities(doomed)
        entities_untagged += len(keep)

    # An entity kept bare (releases == []) only by another release's edge is never tagged with
    # this release, so the pass above cannot see it when that edge goes. Re-check the ends of
    # every edge deleted above.
    entities_deleted += _delete_bare_orphans(arango, release, orphan_candidates)
    # An earlier removal killed before its orphan pass can have left bare entities with no
    # edge, which no edge deleted here leads to. Sweep them (R59).
    entities_deleted += _sweep_bare_entities(arango, release)

    return RemovalCounts(points, edges_trimmed, edges_deleted, entities_untagged, entities_deleted)
