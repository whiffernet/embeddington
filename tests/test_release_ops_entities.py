"""Tests for the per-release entity rules in ``embeddington.release_ops``."""

import copy

import pytest

from embeddington.errors import RecordError
from embeddington.release_ops import drop_release_from_entity, merge_entity


def ent(release="brazil", **over):
    """Build an entity doc for ``release``; keyword args override fields."""
    doc = {
        "_key": "e1",
        "name": "Widget",
        "type": "concept",
        "name_variants": ["widget"],
        "source_documents": ["a.md"],
        "releases": [release],
        "updated_at": "2026-01-01T00:00:00Z",
        "schema_version": 5,
    }
    doc.update(over)
    return doc


def test_merge_entity_without_stored_canonicalizes_lists():
    incoming = ent(name_variants=["b", "a", "b"], source_documents=["z.md", "a.md", "z.md"])
    assert merge_entity(None, incoming, "brazil") == ent(
        name_variants=["a", "b"], source_documents=["a.md", "z.md"]
    )


def test_merge_entity_keeps_name_and_type():
    stored = ent("brazil", name="Widget", type="concept", note="kept")
    incoming = ent("china", name="WIDGET!", type="product", note="ignored")
    out = merge_entity(stored, incoming, "china")
    assert out["name"] == "Widget"
    assert out["type"] == "concept"
    assert out["note"] == "kept"


def test_merge_entity_unions_lists_sorted():
    stored = ent(
        "brazil",
        name_variants=["widget", "w"],
        source_documents=["b.md", "a.md"],
    )
    incoming = ent(
        "china",
        name_variants=["gadget", "w"],
        source_documents=["c.md", "a.md"],
    )
    assert merge_entity(stored, incoming, "china") == ent(
        name_variants=["gadget", "w", "widget"],
        source_documents=["a.md", "b.md", "c.md"],
        releases=["brazil", "china"],
    )


def test_merge_entity_takes_max_of_updated_at_and_schema_version():
    stored = ent("brazil", updated_at="2026-03-01T00:00:00Z", schema_version=5)
    incoming = ent("china", updated_at="2026-02-01T00:00:00Z", schema_version=6)
    out = merge_entity(stored, incoming, "china")
    assert out["updated_at"] == "2026-03-01T00:00:00Z"
    assert out["schema_version"] == 6


def test_merge_entity_missing_lists_are_empty():
    stored = ent("brazil")
    del stored["name_variants"], stored["source_documents"]
    incoming = ent("china")
    del incoming["name_variants"]
    out = merge_entity(stored, incoming, "china")
    assert out["name_variants"] == []
    assert out["source_documents"] == ["a.md"]


@pytest.mark.parametrize("field", ["name_variants", "source_documents"])
@pytest.mark.parametrize("side", ["stored", "incoming"])
def test_merge_entity_refuses_non_list_field(field, side):
    stored, incoming = ent("brazil"), ent("china")
    {"stored": stored, "incoming": incoming}[side][field] = "oops"
    with pytest.raises(RecordError):
        merge_entity(stored, incoming, "china")


def test_merge_entity_commutes():
    a = ent("brazil", name_variants=["x"], source_documents=["a.md"], updated_at="2026-01-01")
    b = ent("china", name_variants=["y"], source_documents=["b.md"], updated_at="2026-02-01")
    ab = merge_entity(merge_entity(None, a, "brazil"), b, "china")
    ba = merge_entity(merge_entity(None, b, "china"), a, "brazil")
    assert ab == ba
    assert ab["releases"] == ["brazil", "china"]


def test_merge_entity_is_idempotent():
    stored = ent("brazil")
    once = merge_entity(stored, ent("china"), "china")
    assert merge_entity(once, ent("china"), "china") == once


@pytest.mark.parametrize("stored", [None, ent("brazil")])
@pytest.mark.parametrize("releases", [["china", "brazil"], ["brazil"], [], ["china", "china"]])
def test_merge_entity_refuses_incoming_not_exactly_release(stored, releases):
    incoming = ent("china", releases=releases)
    with pytest.raises(RecordError):
        merge_entity(stored, incoming, "china")


def test_merge_entity_refuses_incoming_releases_not_a_list():
    with pytest.raises(RecordError):
        merge_entity(None, ent("china", releases="china"), "china")


@pytest.mark.parametrize("bad", [None, "brazil"])
def test_merge_entity_refuses_stored_releases_not_a_list(bad):
    stored = ent("brazil")
    if bad is None:
        del stored["releases"]
    else:
        stored["releases"] = bad
    with pytest.raises(RecordError):
        merge_entity(stored, ent("china"), "china")


def test_drop_release_keeps_entity_with_other_release():
    entity = ent(releases=["brazil", "china"], source_documents=["a.md", "b.md"])
    assert drop_release_from_entity(entity, "china", has_edges=False) == ent(
        releases=["brazil"], source_documents=["a.md", "b.md"]
    )


def test_drop_last_release_with_edges_keeps_untagged_entity():
    out = drop_release_from_entity(ent("brazil"), "brazil", has_edges=True)
    assert out == ent(releases=[])
    assert out["releases"] == []


def test_drop_last_release_without_edges_returns_none():
    assert drop_release_from_entity(ent("brazil"), "brazil", has_edges=False) is None


def test_drop_absent_release_changes_nothing_and_keeps_entity():
    entity = ent("brazil")
    assert drop_release_from_entity(entity, "china", has_edges=False) == entity


def test_drop_release_from_untagged_entity_without_edges_returns_none():
    assert drop_release_from_entity(ent(releases=[]), "brazil", has_edges=False) is None


@pytest.mark.parametrize("bad", [None, "brazil"])
def test_drop_release_refuses_releases_not_a_list(bad):
    entity = ent("brazil")
    if bad is None:
        del entity["releases"]
    else:
        entity["releases"] = bad
    with pytest.raises(RecordError):
        drop_release_from_entity(entity, "brazil", has_edges=True)


def test_entity_inputs_not_mutated():
    stored = ent("brazil", name_variants=["w", "a"])
    incoming = ent("china", name_variants=["z"])
    s0, i0 = copy.deepcopy(stored), copy.deepcopy(incoming)
    out = merge_entity(stored, incoming, "china")
    assert (stored, incoming) == (s0, i0)
    out["name_variants"].append("mutate")
    out["releases"].append("mutate")
    assert (stored, incoming) == (s0, i0)

    fresh = merge_entity(None, incoming, "china")
    fresh["name_variants"].append("mutate")
    assert incoming == i0

    entity = ent(releases=["brazil", "china"])
    e0 = copy.deepcopy(entity)
    dropped = drop_release_from_entity(entity, "china", has_edges=True)
    dropped["releases"].append("mutate")
    dropped["source_documents"].append("mutate")
    assert entity == e0
