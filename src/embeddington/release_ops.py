"""Pure rules for combining per-release graph data on one shared store.

A graph can hold several releases at once, and one edge can be asserted by
more than one of them. Each edge carries a ``provenance`` list whose entries
name the release that asserted them. These functions decide how one release's
entries replace that release's earlier entries without touching any other
release's, and how the edge's top-level display fields are derived from the
combined list.

Both a feed producer and an install apply the same rules, so they live here as
pure functions: no store access, and inputs are never mutated (every result is
a new dict).
"""

import copy
import json

from embeddington.errors import RecordError

ORIGIN_PDF_LEGACY = "pdf-legacy"

_EXTRACTION_TYPE_RANK = {"explicit": 1, "inferred": 0}


def derive_edge_fields(entries):
    """Derive top-level ``confidence``/``source_quote``/``extraction_type``/``origins``.

    The best entry supplies the first three fields. In order: an origin other
    than ``pdf-legacy`` wins outright, then the highest confidence, then
    ``explicit`` over ``inferred``, then the latest ``extracted_at``, then the
    lowest ``source_document``, so the choice is deterministic.

    Origin outranks confidence because the top-level ``source_quote`` should
    cite a document a reader can retrieve, and a ``pdf-legacy`` entry names a
    document that is not distributed with the feed.

    Args:
        entries: Non-empty provenance list (not mutated).

    Returns:
        A dict with exactly the four derived fields. ``origins`` is the sorted
        list of distinct non-empty origins across all entries.

    Raises:
        ValueError: If ``entries`` is empty (an edge must cite something).
    """
    if not entries:
        raise ValueError("an edge needs at least one provenance entry")
    # Sort by path first so max() (which keeps the FIRST maximal element)
    # resolves full ties to the lowest source_document.
    ordered = sorted(entries, key=lambda e: str(e.get("source_document", "")))
    best = max(ordered, key=_entry_rank)
    return {
        "confidence": float(best.get("confidence") or 0.0),
        "source_quote": str(best.get("source_quote", "")),
        "extraction_type": str(best.get("extraction_type", "explicit")),
        "origins": sorted({str(e.get("origin", "")) for e in entries if e.get("origin")}),
    }


def _entry_rank(entry):
    """Rank one provenance entry; the greatest tuple is the best entry.

    Order: origin other than ``pdf-legacy``, confidence, ``explicit`` over
    ``inferred`` (an unknown type ranks below both), then freshness. Type sits
    above freshness because a stated fact outranks a newer guess.

    ``extracted_at`` is compared as a string: ISO-8601 UTC sorts
    lexicographically, and a missing or null value sorts lowest.
    """
    return (
        0 if entry.get("origin") == ORIGIN_PDF_LEGACY else 1,
        float(entry.get("confidence") or 0.0),
        _EXTRACTION_TYPE_RANK.get(str(entry.get("extraction_type", "")), -1),
        str(entry.get("extracted_at") or ""),
    )


def canonical_provenance(entries):
    """Return provenance entries in canonical order.

    Entries sort by ``(release, source_document, full entry JSON)``. A single
    canonical order is what makes merges commute: the same set of entries
    gives the same list whichever release was merged first.

    Args:
        entries: Provenance entries (not mutated).

    Returns:
        A new list of deep copies, in canonical order.
    """
    return sorted(
        (copy.deepcopy(e) for e in entries),
        key=lambda e: (
            str(e.get("release", "")),
            str(e.get("source_document", "")),
            json.dumps(e, sort_keys=True),
        ),
    )


def _provenance_of(doc, which):
    """Return ``doc["provenance"]`` after checking it is a list of dicts.

    Raises:
        RecordError: If ``doc`` is not a dict, or its provenance is missing,
            not a list, or holds a non-dict entry.
    """
    if not isinstance(doc, dict):
        raise RecordError(f"{which} edge must be a dict")
    prov = doc.get("provenance")
    if not isinstance(prov, list):
        raise RecordError(f"{which} edge has no provenance list; refusing to guess")
    for e in prov:
        if not isinstance(e, dict):
            raise RecordError(f"{which} edge provenance entry must be a dict")
    return prov


def _with_entries(doc, entries):
    """Return a copy of ``doc`` with canonical ``entries`` and fresh derived fields."""
    out = copy.deepcopy(doc)
    out["provenance"] = canonical_provenance(entries)
    out.update(derive_edge_fields(out["provenance"]))
    return out


def _max_present(a, b):
    """Return the larger of two optional values; None when both are None."""
    present = [v for v in (a, b) if v is not None]
    return max(present) if present else None


def merge_edge_provenance(stored, incoming, release):
    """Merge one release's version of an edge into the stored edge.

    The stored entries from ``release`` are replaced by the incoming entries;
    entries from every other release are kept. ``predicate`` comes from the
    stored doc, ``updated_at`` and ``schema_version`` are the larger of the
    two, and any other top-level key is the stored doc's overlaid by the
    incoming doc's. The derived fields are recomputed over the merged list.

    Args:
        stored: The edge doc already in the store, or None if there is none.
        incoming: The release's edge doc; its provenance holds only that
            release's entries.
        release: The release being applied.

    Returns:
        A new edge doc with canonical provenance and derived fields.

    Raises:
        RecordError: If ``incoming`` has no non-empty provenance list or holds
            an entry not from ``release``, if ``stored`` has no provenance
            list, or if the two docs' ``_from`` or ``_to`` differ.
    """
    incoming_prov = _provenance_of(incoming, "incoming")
    if not incoming_prov:
        raise RecordError("incoming edge provenance must be a non-empty list")
    for e in incoming_prov:
        if e.get("release") != release:
            raise RecordError(
                f"incoming edge provenance entry is from release {e.get('release')!r}, "
                f"not {release!r}"
            )
    if stored is None:
        return _with_entries(incoming, incoming_prov)

    stored_prov = _provenance_of(stored, "stored")
    for end in ("_from", "_to"):
        if stored.get(end) != incoming.get(end):
            raise RecordError(
                f"edge {end} mismatch: stored {stored.get(end)!r}, incoming {incoming.get(end)!r}"
            )

    merged = {**stored, **incoming}
    if "predicate" in stored:
        merged["predicate"] = stored["predicate"]
    for key in ("updated_at", "schema_version"):
        value = _max_present(stored.get(key), incoming.get(key))
        if value is not None:
            merged[key] = value
    kept = [e for e in stored_prov if e.get("release") != release]
    return _with_entries(merged, kept + list(incoming_prov))


def trim_edge_provenance(stored, release):
    """Remove one release's entries from a stored edge.

    Args:
        stored: The edge doc in the store (not mutated).
        release: The release whose entries are dropped.

    Returns:
        None when no entries remain (the edge should be deleted); otherwise a
        new edge doc with canonical provenance and recomputed derived fields.
        Entries with no ``release`` key (or an empty one) never match, so they
        are always kept; an edge holding only such entries is never deleted.

    Raises:
        RecordError: If ``stored`` has no provenance list.
    """
    stored_prov = _provenance_of(stored, "stored")
    kept = [e for e in stored_prov if e.get("release") != release]
    if not kept:
        return None
    return _with_entries(stored, kept)


_ENTITY_LIST_FIELDS = ("name_variants", "source_documents")


def _entity_list(doc, field, which):
    """Return ``doc[field]`` as a list, treating a missing key as empty.

    Raises:
        RecordError: If ``doc`` is not a dict or the field is present but not
            a list.
    """
    if not isinstance(doc, dict):
        raise RecordError(f"{which} entity must be a dict")
    value = doc.get(field, [])
    if not isinstance(value, list):
        raise RecordError(f"{which} entity {field} must be a list; refusing to guess")
    return value


def _entity_releases(doc, which):
    """Return ``doc["releases"]``, which must be present and a list."""
    if not isinstance(doc, dict):
        raise RecordError(f"{which} entity must be a dict")
    releases = doc.get("releases")
    if not isinstance(releases, list):
        raise RecordError(f"{which} entity has no releases list; refusing to guess")
    return releases


def merge_entity(stored, incoming, release):
    """Merge one release's version of an entity into the stored entity.

    ``name`` and ``type`` never change once stored. ``name_variants``,
    ``source_documents`` and ``releases`` become the sorted union of both
    docs' values (a missing list counts as empty). ``updated_at`` and
    ``schema_version`` are the larger of the two, and every other key is the
    stored doc's.

    Args:
        stored: The entity doc already in the store, or None if there is none.
        incoming: The release's entity doc; its ``releases`` must be exactly
            ``[release]``.
        release: The release being applied.

    Returns:
        A new entity doc with canonical (sorted, de-duplicated) lists.

    Raises:
        RecordError: If ``incoming["releases"]`` is not ``[release]``, if
            ``stored`` has no ``releases`` list, or if a list field on either
            doc is present but not a list.
    """
    if _entity_releases(incoming, "incoming") != [release]:
        raise RecordError(f"incoming entity releases must be exactly [{release!r}]")
    base = incoming if stored is None else stored
    stored_releases = [] if stored is None else _entity_releases(stored, "stored")
    out = copy.deepcopy(base)
    for field in _ENTITY_LIST_FIELDS:
        both = _entity_list(stored or {}, field, "stored") + _entity_list(
            incoming, field, "incoming"
        )
        out[field] = sorted(set(both))
    out["releases"] = sorted(set(stored_releases) | {release})
    if stored is not None:
        for key in ("updated_at", "schema_version"):
            value = _max_present(stored.get(key), incoming.get(key))
            if value is not None:
                out[key] = value
    return out


def drop_release_from_entity(entity, release, has_edges):
    """Remove one release from an entity's ``releases``.

    ``source_documents`` is left alone.

    Args:
        entity: The entity doc in the store (not mutated).
        release: The release to drop.
        has_edges: Whether any edge, from any release, still touches the entity.

    Returns:
        None when no releases remain and no edge touches the entity (it should
        be deleted); otherwise a new doc. An entity kept only by an edge ends
        up with ``releases == []``.

    Raises:
        RecordError: If ``entity`` has no ``releases`` list.
    """
    releases = _entity_releases(entity, "stored")
    kept = [r for r in releases if r != release]
    if not kept and not has_edges:
        return None
    out = copy.deepcopy(entity)
    out["releases"] = kept
    return out
