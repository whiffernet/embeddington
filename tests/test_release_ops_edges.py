"""Tests for the per-release edge rules in ``embeddington.release_ops``."""

import copy

import pytest

from embeddington.errors import RecordError
from embeddington.release_ops import (
    ORIGIN_PDF_LEGACY,
    canonical_provenance,
    derive_edge_fields,
    merge_edge_provenance,
    trim_edge_provenance,
)

merge = merge_edge_provenance


def entry(
    release="brazil",
    source_document="a.md",
    origin="markdown",
    confidence=0.8,
    extraction_type="explicit",
    extracted_at="2026-01-01T00:00:00Z",
    source_quote=None,
):
    """Build one provenance entry; the quote defaults to the release:path label."""
    return {
        "release": release,
        "source_document": source_document,
        "origin": origin,
        "confidence": confidence,
        "extraction_type": extraction_type,
        "extracted_at": extracted_at,
        "source_quote": source_quote or f"{release}:{source_document}",
    }


def edge(specs, updated_at="2026-01-01", schema_version=5, **extra):
    """Build an edge doc from ``"release:path"`` specs or ready-made entry dicts."""
    prov = []
    for s in specs:
        if isinstance(s, dict):
            prov.append(s)
        else:
            release, path = s.split(":", 1)
            prov.append(entry(release=release, source_document=path))
    doc = {
        "_key": "e1",
        "_from": "entities/a",
        "_to": "entities/b",
        "predicate": "uses",
        "updated_at": updated_at,
        "schema_version": schema_version,
        "provenance": prov,
    }
    doc.update(extra)
    return doc


def sources(doc):
    """Return the ``(release, source_document)`` set of an edge's provenance."""
    return {(e["release"], e["source_document"]) for e in doc["provenance"]}


def release_part(doc, release):
    """Return an incoming edge doc holding only ``release``'s entries of ``doc``."""
    part = copy.deepcopy(doc)
    part["provenance"] = [e for e in part["provenance"] if e["release"] == release]
    return part


def brazil_part(doc):
    """Return the brazil-only incoming doc for ``doc``."""
    return release_part(doc, "brazil")


# --- derive_edge_fields -------------------------------------------------------


def test_derive_non_pdf_legacy_beats_higher_confidence():
    legacy = entry(source_document="a.pdf", origin=ORIGIN_PDF_LEGACY, confidence=0.99)
    md = entry(source_document="z.md", origin="markdown", confidence=0.50)
    out = derive_edge_fields([legacy, md])
    assert out["confidence"] == 0.50
    assert out["source_quote"] == "brazil:z.md"


def test_derive_higher_confidence_beats_explicit():
    low = entry(source_document="a.md", confidence=0.6, extraction_type="explicit")
    high = entry(source_document="b.md", confidence=0.7, extraction_type="inferred")
    out = derive_edge_fields([low, high])
    assert out["confidence"] == 0.7
    assert out["extraction_type"] == "inferred"
    assert out["source_quote"] == "brazil:b.md"


def test_derive_explicit_beats_fresher_inferred():
    explicit = entry(source_document="b.md", extraction_type="explicit", extracted_at="2025")
    inferred = entry(source_document="a.md", extraction_type="inferred", extracted_at="2026")
    out = derive_edge_fields([inferred, explicit])
    assert out["extraction_type"] == "explicit"
    assert out["source_quote"] == "brazil:b.md"


def test_derive_fresher_beats_older_and_missing_is_lowest():
    old = entry(source_document="a.md", extracted_at="2025-01-01")
    new = entry(source_document="b.md", extracted_at="2026-01-01")
    missing = entry(source_document="0.md", extracted_at=None)
    assert derive_edge_fields([old, new, missing])["source_quote"] == "brazil:b.md"
    assert derive_edge_fields([missing, old])["source_quote"] == "brazil:a.md"


def test_derive_full_tie_resolves_to_lowest_source_document():
    a = entry(source_document="a.md")
    b = entry(source_document="b.md")
    assert derive_edge_fields([b, a])["source_quote"] == "brazil:a.md"
    assert derive_edge_fields([a, b])["source_quote"] == "brazil:a.md"


def test_derive_origins_sorted_unique_and_skip_empty():
    es = [
        entry(source_document="a.md", origin="markdown"),
        entry(source_document="b.pdf", origin=ORIGIN_PDF_LEGACY),
        entry(source_document="c.md", origin="markdown"),
        entry(source_document="d.md", origin=""),
    ]
    out = derive_edge_fields(es)
    assert out["origins"] == ["markdown", ORIGIN_PDF_LEGACY]
    assert isinstance(out["origins"], list)


def test_derive_defaults_for_missing_fields():
    out = derive_edge_fields([{"source_document": "a.md"}])
    assert out == {
        "confidence": 0.0,
        "source_quote": "",
        "extraction_type": "explicit",
        "origins": [],
    }


def test_derive_returns_exactly_four_keys():
    out = derive_edge_fields([entry()])
    assert set(out) == {"confidence", "source_quote", "extraction_type", "origins"}


def test_derive_empty_raises():
    with pytest.raises(ValueError):
        derive_edge_fields([])


# --- canonical_provenance ----------------------------------------------------


def test_canonical_sorts_by_release_then_path():
    es = [entry("brazil", "b.md"), entry("australia", "z.md"), entry("brazil", "a.md")]
    out = canonical_provenance(es)
    assert [(e["release"], e["source_document"]) for e in out] == [
        ("australia", "z.md"),
        ("brazil", "a.md"),
        ("brazil", "b.md"),
    ]
    assert canonical_provenance(list(reversed(es))) == out


# --- merge_edge_provenance ---------------------------------------------------


def test_merge_into_absent_creates():
    incoming = edge(["brazil:b.md", "brazil:a.md"])
    out = merge_edge_provenance(None, incoming, "brazil")
    assert [e["source_document"] for e in out["provenance"]] == ["a.md", "b.md"]
    assert out["predicate"] == "uses"
    assert out["_from"] == "entities/a" and out["_to"] == "entities/b"
    assert out["confidence"] == 0.8
    assert out["source_quote"] == "brazil:a.md"
    assert out["extraction_type"] == "explicit"
    assert out["origins"] == ["markdown"]


def test_merge_replaces_only_that_releases_entries():
    stored = merge(
        merge(None, edge(["brazil:a.md"]), "brazil"), edge(["australia:a.md"]), "australia"
    )
    incoming = edge(["brazil:b.md"])
    out = merge_edge_provenance(stored, incoming, "brazil")
    assert sources(out) == {("australia", "a.md"), ("brazil", "b.md")}
    assert out["source_quote"] == "australia:a.md"


def test_merge_takes_predicate_from_stored_and_max_timestamps():
    stored = merge(None, edge(["australia:a.md"], updated_at="2026-03-01"), "australia")
    incoming = edge(["brazil:b.md"], updated_at="2026-02-01", schema_version=6)
    incoming["predicate"] = "other"
    incoming["extra"] = "new"
    out = merge(stored, incoming, "brazil")
    assert out["predicate"] == "uses"
    assert out["updated_at"] == "2026-03-01"
    assert out["schema_version"] == 6
    assert out["extra"] == "new"


def test_merge_recomputes_derived_fields_over_all_entries():
    stored = merge(None, edge([entry("australia", "a.md", confidence=0.9)]), "australia")
    incoming = edge([entry("brazil", "b.md", confidence=0.4, origin="other")])
    out = merge(stored, incoming, "brazil")
    assert out["confidence"] == 0.9
    assert out["origins"] == ["markdown", "other"]


def test_merge_refuses_mismatched_endpoints():
    stored = merge(None, edge(["australia:a.md"]), "australia")
    other = edge(["brazil:b.md"])
    other["_to"] = "entities/c"
    with pytest.raises(RecordError):
        merge(stored, other, "brazil")
    other = edge(["brazil:b.md"])
    other["_from"] = "entities/c"
    with pytest.raises(RecordError):
        merge(stored, other, "brazil")


def test_merge_commutes():
    base = None
    a = edge(["brazil:a.md"], updated_at="2026-01-01")
    b = edge(["australia:b.md"], updated_at="2026-02-01")
    ab = merge(merge(base, a, "brazil"), b, "australia")
    ba = merge(merge(base, b, "australia"), a, "brazil")
    assert ab == ba
    assert ab["updated_at"] == "2026-02-01"
    assert sources(ab) == {("brazil", "a.md"), ("australia", "b.md")}


def test_merge_is_idempotent():
    a = edge(["brazil:a.md", "brazil:c.md"])
    b = edge(["australia:b.md"])
    once = merge(merge(None, a, "brazil"), b, "australia")
    assert merge(once, a, "brazil") == once
    assert merge(once, b, "australia") == once


def test_trim_then_merge_round_trips():
    d = merge(None, edge(["brazil:a.md", "brazil:c.md"]), "brazil")
    d = merge(d, edge(["australia:b.md"], updated_at="2026-02-01"), "australia")
    trimmed = trim_edge_provenance(d, "brazil")
    assert sources(trimmed) == {("australia", "b.md")}
    assert trimmed["source_quote"] == "australia:b.md"
    assert merge_edge_provenance(trimmed, brazil_part(d), "brazil") == d


def test_trim_last_release_returns_none():
    d = merge(None, edge(["brazil:a.md", "brazil:b.md"]), "brazil")
    assert trim_edge_provenance(d, "brazil") is None


def test_trim_absent_release_keeps_doc():
    d = merge(None, edge(["brazil:a.md"]), "brazil")
    assert trim_edge_provenance(d, "australia") == d


def test_merge_and_trim_refuse_stored_without_provenance():
    stored = merge(None, edge(["australia:a.md"]), "australia")
    del stored["provenance"]
    with pytest.raises(RecordError):
        merge_edge_provenance(stored, edge(["brazil:b.md"]), "brazil")
    with pytest.raises(RecordError):
        trim_edge_provenance(stored, "brazil")
    stored["provenance"] = "not-a-list"
    with pytest.raises(RecordError):
        merge_edge_provenance(stored, edge(["brazil:b.md"]), "brazil")
    with pytest.raises(RecordError):
        trim_edge_provenance(stored, "brazil")


def test_merge_refuses_incoming_without_provenance_list():
    bad = edge(["brazil:a.md"])
    bad["provenance"] = None
    with pytest.raises(RecordError):
        merge_edge_provenance(None, bad, "brazil")
    stored = merge(None, edge(["australia:a.md"]), "australia")
    with pytest.raises(RecordError):
        merge_edge_provenance(stored, bad, "brazil")


def test_inputs_are_not_mutated():
    stored = merge(
        merge(None, edge(["brazil:a.md"]), "brazil"), edge(["australia:a.md"]), "australia"
    )
    incoming = edge(["brazil:b.md", "brazil:a.md"], updated_at="2027-01-01")
    entries = list(reversed(stored["provenance"]))
    snap = copy.deepcopy((stored, incoming, entries))

    out = merge_edge_provenance(stored, incoming, "brazil")
    created = merge_edge_provenance(None, incoming, "brazil")
    trimmed = trim_edge_provenance(stored, "brazil")
    canonical_provenance(entries)
    derive_edge_fields(entries)

    assert (stored, incoming, entries) == snap
    # Results share no mutable state with the inputs.
    out["provenance"][0]["source_quote"] = "changed"
    created["provenance"][0]["source_quote"] = "changed"
    trimmed["provenance"][0]["source_quote"] = "changed"
    assert (stored, incoming, entries) == snap


def test_merge_refuses_incoming_entry_from_another_release():
    stored = merge(None, edge(["brazil:a.md"]), "brazil")
    foreign = edge(["australia:b.md", "brazil:a.md"])
    with pytest.raises(RecordError):
        merge_edge_provenance(stored, foreign, "australia")
    with pytest.raises(RecordError):
        merge_edge_provenance(None, foreign, "australia")
    untagged = edge([{k: v for k, v in entry("australia", "c.md").items() if k != "release"}])
    with pytest.raises(RecordError):
        merge_edge_provenance(stored, untagged, "australia")


def test_trim_keeps_entries_without_a_release_tag():
    """Pins current behaviour: untagged entries are never trimmed, so an edge holding
    only untagged entries is rewritten rather than deleted."""
    empty_tag = entry(release="", source_document="old.md")
    no_tag = {k: v for k, v in entry(source_document="older.md").items() if k != "release"}

    mixed = trim_edge_provenance(edge([empty_tag, no_tag, "brazil:a.md"]), "brazil")
    assert mixed is not None
    assert {e["source_document"] for e in mixed["provenance"]} == {"old.md", "older.md"}

    only_untagged = trim_edge_provenance(edge([empty_tag, no_tag]), "brazil")
    assert only_untagged is not None
    assert len(only_untagged["provenance"]) == 2
