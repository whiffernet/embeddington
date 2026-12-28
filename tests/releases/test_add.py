"""Tests for adding a release (and re-adding one) to an install shared by several releases.

Every test runs the real Qdrant and Arango writers over the fake clients, a fake Arango server
for the staging database, and recording doubles for every op that would touch a container or
the network. The feeds are built in ``tests/releases/fixtures.py``.
"""

import copy
import dataclasses
import json
import subprocess

import pytest

from consumer import lexical_index, restore_ops, writers
from consumer.releases import add as add_mod
from consumer.releases import chain, errors, index, state, stores
from consumer.releases import update as update_mod
from consumer.releases.index import feed_client
from embeddington import release_ops
from embeddington.errors import ChainGapError, ChecksumError, EmbeddingtonError, ManifestError
from embeddington.format import records
from tests.releases import fixtures as fx

# --- adding into an empty install, then a second release ---


def test_add_into_an_empty_install_creates_the_structure_and_holds_one_release(tmp_path):
    stack = fx.Stack(tmp_path)

    result = stack.add("a", mode="follow-current")

    assert stack.live.db_exists
    assert set(stack.live.collections) == {fx.ENTITIES, fx.RELATIONSHIPS}
    assert ("restore", fx.LIVE_DB, False) in stack.recorder.calls  # structure only, no data
    assert ("graph",) in stack.recorder.calls
    assert stack.qclient.created == {
        "size": fx.SIZE,
        "distance": "Cosine",
        "m": 16,
        "ef_construct": 100,
    }
    assert result == add_mod.AddResult(
        release="a",
        baseline_tag="feed-a",
        head_sha="a-base",
        counts=stores.ReleaseCounts(points=2, entities=3, edges=2),
        diffs_applied=0,
        readd=False,
    )
    held = state.load(stack.state_dir)
    assert held.held == {
        "a": state.HeldRelease(
            "a", "follow-current", "a-base", {"at": fx.NOW, "outcome": "added", "applied": 0}
        )
    }
    assert (stack.state_dir / "current_release").read_text() == "a\n"
    assert not state.restoring_path(stack.state_dir, "a").exists()
    assert fx.staging_db("a") not in stack.server.databases
    # The staged docs land as they were dumped, minus the store-managed _id and _rev.
    e1 = stack.live.collections[fx.ENTITIES]["E1"]
    assert "_rev" not in e1 and "_id" not in e1 and e1["releases"] == ["a"]
    assert set(stack.qclient.points) == {"a-p1", "a-p2"}
    assert stack.qclient.points["a-p1"]["payload"]["release"] == "a"
    # Scratch downloads are removed once everything is in the stores.
    assert not any(stack.work_dir.rglob("*.zst"))


def test_add_b_after_a_merges_shared_edges_and_entities(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.add("a")
    a_points = copy.deepcopy({k: v for k, v in stack.qclient.points.items() if k.startswith("a")})

    result = stack.add("b")

    ents = stack.live.collections[fx.ENTITIES]
    eds = stack.live.collections[fx.RELATIONSHIPS]
    assert [p["release"] for p in eds["R1"]["provenance"]] == ["a", "b"]
    assert ents["E1"]["releases"] == ["a", "b"]
    assert ents["E1"]["name_variants"] == ["e1", "e1-a", "e1-b"]
    assert ents["E1"]["updated_at"] == "2026-12-02"
    assert [p["release"] for p in eds["RA"]["provenance"]] == ["a"]
    assert [p["release"] for p in eds["RB"]["provenance"]] == ["b"]
    assert ents["E3"]["releases"] == ["a"] and ents["E4"]["releases"] == ["b"]
    assert {k: v for k, v in stack.qclient.points.items() if k.startswith("a")} == a_points
    assert stores.count_release(stack.qdrant, stack.arango, "a") == stores.ReleaseCounts(2, 3, 2)
    assert result.counts == stores.ReleaseCounts(2, 3, 2)
    assert sorted(state.load(stack.state_dir).held) == ["a", "b"]
    # The structure already existed, so the second add restored no live structure.
    assert stack.recorder.calls.count(("restore", fx.LIVE_DB, False)) == 1


def test_add_order_does_not_matter(tmp_path):
    ab, ba = fx.Stack(tmp_path / "ab"), fx.Stack(tmp_path / "ba")
    ab.add("a")
    ab.add("b")
    ba.add("b")
    ba.add("a")

    assert ab.docs() == ba.docs()


# --- every check runs before anything is written live ---


def _bad_feeds(scratch):
    """(case id, feed for b, expected words in the detail) for every check that refuses b."""
    ents, eds = fx.graph("b")
    foreign_entity = [*ents[:2], fx.entity("b", "E4", releases=["a"])]
    mixed_entity = [*ents[:2], fx.entity("b", "E4", releases=["b", "a"])]
    foreign_edge = [eds[0], fx.edge("b", "RB", "E2", "E4", provenance=[fx.prov("b"), fx.prov("a")])]
    bare_edge = [eds[0], fx.edge("b", "RB", "E2", "E4", provenance=[])]
    v2_names = {"entities_v2": ents, "relationships_v2": eds}
    extra_coll = {fx.ENTITIES: ents, fx.RELATIONSHIPS: eds, "scratch": []}
    foreign_point = [fx.point("b", 1), fx.point("b", 2, payload_release="a")]
    short_vector = [fx.point("b", 1), fx.point("b", 2, vector=[0.1, 0.2])]
    delete_rec = records.point_delete_by_filename("shared.md")
    return [
        ("empty-feed", fx.build_feed("b", scratch, entities=[], edges=[], pts=[]), "no entities"),
        ("no-entities", fx.build_feed("b", scratch, entities=[], edges=[]), "no entities"),
        ("no-points", fx.build_feed("b", scratch, pts=[]), "no points"),
        ("header-count", fx.build_feed("b", scratch, header_points=3), "counts 3 points"),
        ("foreign-entity", fx.build_feed("b", scratch, entities=foreign_entity), "1 staged entity"),
        ("mixed-entity", fx.build_feed("b", scratch, entities=mixed_entity), "1 staged entity"),
        ("foreign-edge", fx.build_feed("b", scratch, edges=foreign_edge), "1 staged edge"),
        ("bare-edge", fx.build_feed("b", scratch, edges=bare_edge), "1 staged edge"),
        ("v2-names", fx.build_feed("b", scratch, collections=v2_names), "collections"),
        ("extra-collection", fx.build_feed("b", scratch, collections=extra_coll), "collections"),
        ("foreign-point", fx.build_feed("b", scratch, pts=foreign_point), "1 point"),
        ("short-vector", fx.build_feed("b", scratch, pts=short_vector), "1 point"),
        (
            "not-a-point",
            fx.build_feed("b", scratch, extra_point_records=[delete_rec]),
            "1 record",
        ),
    ]


CHECK_CASES = [
    "empty-feed",
    "no-entities",
    "no-points",
    "header-count",
    "foreign-entity",
    "mixed-entity",
    "foreign-edge",
    "bare-edge",
    "v2-names",
    "extra-collection",
    "foreign-point",
    "short-vector",
    "not-a-point",
]


@pytest.mark.parametrize("case", CHECK_CASES)
def test_every_check_refuses_before_any_live_write(tmp_path, case):
    stack = fx.Stack(tmp_path)
    stack.add("a")
    feed, words = {c[0]: (c[1], c[2]) for c in _bad_feeds(tmp_path / "bad")}[case]
    stack.set_feed(feed)
    before = stack.snapshot()
    calls_before = len(stack.recorder.calls)

    with pytest.raises(errors.ReleaseCheckFailed) as caught:
        stack.add("b")

    assert caught.value.release == "b"
    assert words in caught.value.detail
    assert stack.snapshot() == before  # live stores and the state dir, byte for byte
    assert fx.staging_db("b") not in stack.server.databases
    new_calls = stack.recorder.calls[calls_before:]
    assert ("graph",) not in new_calls and ("indexes",) not in new_calls
    assert ("restore", fx.LIVE_DB, False) not in new_calls
    assert fx.CANARY not in str(caught.value)


def test_add_refuses_a_staged_entity_from_another_release_and_writes_nothing(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.add("a")
    ents, _ = fx.graph("b")
    secret_name = "a document body that must never reach an error message"
    bad = [*ents, fx.entity("b", "E9", releases=["a"]), fx.entity("b", "E8", releases=["a"])]
    bad[-1]["name"] = secret_name
    stack.set_feed(fx.build_feed("b", tmp_path / "bad", entities=bad))
    before = stack.snapshot()

    with pytest.raises(errors.ReleaseCheckFailed) as caught:
        stack.add("b")

    assert caught.value.detail == "2 staged entities belong to another release"
    assert stack.snapshot() == before
    assert fx.staging_db("b") not in stack.server.databases
    assert secret_name not in str(caught.value) and fx.CANARY not in str(caught.value)


def test_add_refuses_a_point_from_another_release_and_writes_nothing(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.add("a")
    pts = [
        fx.point("b", 1),
        fx.point("b", 2, payload_release="a"),
        fx.point("b", 3, payload_release=""),
    ]
    stack.set_feed(fx.build_feed("b", tmp_path / "bad", pts=pts))
    before = stack.snapshot()

    with pytest.raises(errors.ReleaseCheckFailed) as caught:
        stack.add("b")

    assert caught.value.detail == "2 points in the bundle belong to another release"
    assert stack.snapshot() == before
    assert fx.staging_db("b") not in stack.server.databases


@pytest.mark.parametrize("bad", ["foreign-point", "empty-feed"])
def test_a_failed_check_on_an_empty_install_leaves_it_empty(tmp_path, bad):
    stack = fx.Stack(tmp_path)
    if bad == "empty-feed":
        feed = fx.build_feed("a", tmp_path / "bad", entities=[], edges=[], pts=[])
    else:
        feed = fx.build_feed("a", tmp_path / "bad", pts=[fx.point("a", 1, payload_release="b")])
    stack.set_feed(feed)
    before = stack.snapshot()

    with pytest.raises(errors.ReleaseCheckFailed):
        stack.add("a")

    assert stack.snapshot() == before
    assert not stack.live.db_exists and not stack.qclient.exists
    assert state.load(stack.state_dir) is None
    assert not state.restoring_path(stack.state_dir, "a").exists()


def test_add_refuses_a_feed_whose_vectors_do_not_fit_the_collection(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.add("a")
    stack.qclient.vector_params["size"] = 8  # the live collection was built for 8 dimensions
    before = stack.snapshot()
    start = len(stack.recorder.calls)

    with pytest.raises(errors.ReleaseCheckFailed) as caught:
        stack.add("b")

    assert "8" in caught.value.detail and str(fx.SIZE) in caught.value.detail
    assert stack.snapshot() == before
    # Checked from the manifest, before any download (M4).
    assert stack.recorder.calls[start:] == []
    assert [u.rsplit("/", 1)[1] for u in stack.last_fetcher.requested] == ["manifest.json"]


def test_the_vector_size_is_not_checked_against_a_collection_that_is_not_there(tmp_path):
    stack = fx.Stack(tmp_path)  # no collection yet: the add creates it at the feed's size

    stack.add("a")

    assert stack.qclient.vector_params["size"] == fx.SIZE


# --- final review: staged documents are checked by the merge rules, then written canonical (M2)


def _feed_with(tmp_path, *, entity_changes=None, edge_changes=None):
    """a's feed with one staged entity (E3) and one staged edge (RA) changed."""
    ents, eds = fx.graph("a")
    for doc in ents:
        if doc["_key"] == "E3":
            doc.update(entity_changes or {})
    for doc in eds:
        if doc["_key"] == "RA":
            for entry in doc["provenance"]:
                entry.update(edge_changes or {})
    return fx.build_feed("a", tmp_path / "odd", entities=ents, edges=eds)


@pytest.mark.parametrize(
    ("entity_changes", "edge_changes", "what"),
    [
        ({"name_variants": "e3"}, None, "1 staged entity is malformed"),
        ({"source_documents": [["a/e3.md"]]}, None, "1 staged entity is malformed"),
        (None, {"confidence": "very"}, "1 staged edge is malformed"),
    ],
    ids=["variants-not-a-list", "unhashable-document", "confidence-not-a-number"],
)
def test_a_malformed_staged_document_is_refused_before_any_live_write(
    tmp_path, entity_changes, edge_changes, what
):
    stack = fx.Stack(tmp_path)
    stack.add("b")
    stack.set_feed(_feed_with(tmp_path, entity_changes=entity_changes, edge_changes=edge_changes))
    before = stack.snapshot()

    with pytest.raises(errors.ReleaseCheckFailed) as caught:
        stack.add("a")

    assert caught.value.detail.startswith(what)
    assert "very" not in caught.value.detail  # no document text in the error
    assert stack.snapshot() == before  # no live write, no marker, no state change
    assert not stack.server.exists(fx.staging_db("a"))


def test_new_documents_are_written_in_their_canonical_form(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.set_feed(
        _feed_with(
            tmp_path,
            entity_changes={"name_variants": ["e3-z", "e3", "e3"], "source_documents": []},
        )
    )

    stack.add("a")

    _, ents, eds = stack.docs()
    assert ents["E3"]["name_variants"] == ["e3", "e3-z"]  # sorted, de-duplicated
    staged_ra = next(d for d in fx.graph("a")[1] if d["_key"] == "RA")
    assert eds["RA"] == add_mod._bare(release_ops.merge_edge_provenance(None, staged_ra, "a"))


def test_a_well_formed_add_writes_its_documents_as_staged(tmp_path):
    stack = fx.Stack(tmp_path)

    stack.add("a")

    _, ents, eds = stack.docs()
    staged_ents, staged_eds = fx.graph("a")
    assert ents == {d["_key"]: add_mod._bare(d) for d in staged_ents}
    assert eds == {d["_key"]: add_mod._bare(d) for d in staged_eds}


# --- final review: a re-add keeps the release's mode (R55) ---


def test_a_readd_keeps_the_mode_the_release_is_held_with(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.add("a", mode="follow-current")
    stack.add("b")

    stack.add("a", mode="follow-current", readd=True)

    assert state.load(stack.state_dir).held["a"].mode == "follow-current"


def test_a_readd_with_another_mode_is_refused_before_anything_is_written(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.add("a", mode="follow-current")
    before = stack.snapshot()
    fetcher = stack.fetcher()

    with pytest.raises(ValueError, match="follow-current"):
        stack.add("a", mode="pinned", readd=True, fetcher=fetcher)

    assert stack.snapshot() == before and fetcher.requested == []
    assert state.load(stack.state_dir).held["a"].mode == "follow-current"


def test_a_readd_of_a_release_not_held_takes_the_mode_given(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.add("b")

    stack.add("a", mode="follow-current", readd=True)  # e.g. undoing a drop

    assert state.load(stack.state_dir).held["a"].mode == "follow-current"


# --- final review: a free-space check before any download (R51) ---


def _needed():
    """What an add of a needs free: its baseline download plus its disk estimate."""
    a = index.parse_index(copy.deepcopy(fx.INDEX_DOC)).get("a")
    return a.baseline_size_bytes + a.disk_estimate_bytes


def test_an_add_without_the_disk_it_needs_is_refused_before_anything_is_written(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.recorder.free = _needed() - 1
    before = stack.snapshot()
    fetcher = stack.fetcher()

    with pytest.raises(errors.NotEnoughDisk) as caught:
        stack.add("a", fetcher=fetcher)

    assert (caught.value.needed, caught.value.free) == (_needed(), _needed() - 1)
    assert isinstance(caught.value, EmbeddingtonError)
    assert stack.snapshot() == before  # no marker, no state, no store write
    assert fetcher.requested == [] and stack.recorder.calls == []  # nothing downloaded
    assert stack.recorder.free_asked == [stack.work_dir]


def test_the_first_add_on_a_mac_needs_room_for_its_virtual_disk_to_grow(tmp_path, monkeypatch):
    """Measured: loading a first release took over four times what the index says (#224)."""
    monkeypatch.setattr(add_mod, "_on_mac", lambda: True)
    offered = index.parse_index(copy.deepcopy(fx.INDEX_DOC))
    a, b = offered.get("a"), offered.get("b")
    first = a.baseline_size_bytes + 5 * a.disk_estimate_bytes
    stack = fx.Stack(tmp_path)
    stack.recorder.free = first - 1

    with pytest.raises(errors.NotEnoughDisk) as caught:
        stack.add("a")
    assert caught.value.needed == first

    stack.recorder.free = first
    stack.add("a")
    stack.recorder.free = b.baseline_size_bytes + b.disk_estimate_bytes
    stack.add("b")  # it already holds one: only what the index says


def test_the_mac_load_that_ran_out_of_disk_would_have_been_refused(monkeypatch):
    """#224's numbers: 14 GB free on the first screen, 2.3 GB of it gone to the search model."""
    monkeypatch.setattr(add_mod, "_on_mac", lambda: True)
    offered = index.parse_index(copy.deepcopy(fx.INDEX_DOC)).get("a")
    release = dataclasses.replace(
        offered, baseline_size_bytes=628_090_435, disk_estimate_bytes=2_512_361_740
    )
    free_before_the_load = 14 * 2**30 - 2_300_000_000
    assert add_mod.disk_needed(release, first=True) > free_before_the_load
    # What the first screen lets through still has room for it after the model.
    assert add_mod.disk_needed(release, first=True) < 15 * 2**30 - 2_300_000_000


def test_not_enough_disk_says_both_sizes_as_the_wizard_does():
    err = errors.NotEnoughDisk(3_160_000_000, 1_740_000_000)

    assert str(err) == (
        "not enough free disk space to add this release: it needs about 3.2 GB and 1.7 GB is free"
    )


def test_an_add_with_exactly_the_disk_it_needs_goes_ahead(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.recorder.free = _needed()

    result = stack.add("a")

    assert result.counts == stores.ReleaseCounts(points=2, entities=3, edges=2)


def test_the_real_free_space_reads_the_nearest_folder_that_exists(tmp_path, monkeypatch):
    """Which folder it asks about, not how much is free: that changes while tests run (#221)."""
    asked = []

    def disk_usage(path):
        asked.append(path)
        return type("Usage", (), {"total": 100, "used": 58, "free": 42})()

    monkeypatch.setattr(add_mod.shutil, "disk_usage", disk_usage)
    ops = add_mod.AddOps.real(fx.ENDPOINTS)
    (tmp_path / "work").mkdir()

    assert ops.free_space(tmp_path / "work" / "not" / "yet") == 42
    assert asked == [tmp_path / "work"]


# --- final review: an add checks it left every other release as it was (M5) ---


def test_an_add_that_changes_another_release_fails_and_says_nothing_was_rolled_back(
    tmp_path, monkeypatch
):
    stack = fx.Stack(tmp_path)
    stack.add("b")
    real_merge = add_mod._merge_entities

    def merge_and_harm_b(staged, live, release):
        real_merge(staged, live, release)
        stack.qclient.points.pop("b-p2")  # a bug that deletes another release's point

    monkeypatch.setattr(add_mod, "_merge_entities", merge_and_harm_b)
    state_before = _state_bytes(stack)

    with pytest.raises(errors.ReleaseCheckFailed) as caught:
        stack.add("a")

    assert caught.value.release == "a"
    assert caught.value.detail == (
        "the add changed what release 'b' holds (points 2 -> 1); nothing was rolled back, "
        "because an add keeps no journal: 'a' stays marked incomplete, and 'b' should be "
        "added again"
    )
    assert state.restoring_path(stack.state_dir, "a").exists()  # reads incomplete
    assert _state_bytes(stack) == state_before  # a was never recorded
    assert not stack.server.exists(fx.staging_db("a"))


def test_a_readd_that_changes_another_release_fails_too(tmp_path, monkeypatch):
    stack = fx.Stack(tmp_path)
    stack.add("a")
    stack.add("b")
    real_merge = add_mod._merge_edges

    def merge_and_untag_b(staged, live, release):
        real_merge(staged, live, release)
        doc = stack.live.collections[fx.ENTITIES]["E4"]
        doc["releases"] = [r for r in doc["releases"] if r != "b"]

    monkeypatch.setattr(add_mod, "_merge_edges", merge_and_untag_b)

    with pytest.raises(errors.ReleaseCheckFailed) as caught:
        stack.add("a", readd=True)

    assert "release 'b' holds (entities 3 -> 2)" in caught.value.detail
    assert state.restoring_path(stack.state_dir, "a").exists()


def test_add_refuses_a_baseline_that_is_not_a_point_bundle(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.set_feed(fx.build_feed("a", tmp_path / "bad", fmt="snapshot"))

    with pytest.raises(errors.ReleaseCheckFailed) as caught:
        stack.add("a")

    assert "bundle" in caught.value.detail
    assert stack.recorder.calls == []  # refused before downloading anything
    assert not state.restoring_path(stack.state_dir, "a").exists()


def test_add_refuses_a_live_graph_holding_only_one_of_its_collections(tmp_path):
    stack = fx.Stack(tmp_path)
    state.save(stack.state_dir, state.ReleaseState())  # a release install that holds nothing yet
    stack.live.db_exists = True
    stack.live.collections[fx.ENTITIES] = {"X": {"_key": "X", "releases": []}}
    before = stack.snapshot()

    with pytest.raises(errors.ReleaseCheckFailed) as caught:
        stack.add("a")

    assert fx.RELATIONSHIPS in caught.value.detail
    assert stack.snapshot() == before  # a structure restore would have wiped entities_v3
    assert ("restore", fx.LIVE_DB, False) not in stack.recorder.calls


# --- legacy installs, held releases, modes ---


@pytest.mark.parametrize("stale_marker", [None, "a", "b"])
def test_add_refuses_on_a_legacy_install(tmp_path, stale_marker):
    stack = fx.Stack(tmp_path)
    # A single-release install: data in both stores, no release tags, no release state.
    stack.live.db_exists = True
    stack.live.collections[fx.ENTITIES] = {"E1": {"_key": "E1", "name": "E1"}}
    stack.live.collections[fx.RELATIONSHIPS] = {}
    stack.qclient.exists = True
    stack.qclient.points["legacy"] = {"vector": [0.0] * 4, "payload": {"filename": "x.md"}}
    if stale_marker:  # a leftover marker, ours or another's, holds none of this data
        _mark(stack, stale_marker)
    before = stack.snapshot()
    fetcher = stack.fetcher()

    with pytest.raises(errors.LegacyInstall):
        stack.add("a", fetcher=fetcher)

    assert stack.snapshot() == before
    assert fetcher.requested == []  # refused before fetching anything
    assert stack.recorder.calls == []


def test_add_of_a_held_release_needs_readd(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.add("a")
    before = stack.snapshot()

    with pytest.raises(ValueError, match="already holds"):
        stack.add("a")

    assert stack.snapshot() == before


@pytest.mark.parametrize("baseline", ["same", "refreshed"])
def test_readd_replaces_a_held_release_and_equals_a_clean_add(tmp_path, baseline):
    clean, again = fx.Stack(tmp_path / "clean"), fx.Stack(tmp_path / "again")
    again.add("a")
    again.add("b")
    if baseline == "refreshed":  # the new baseline no longer has E1, R1 or b-p1
        for stack in (clean, again):
            stack.set_feed(fx.refreshed_feed("b", tmp_path / "refresh"))
    clean.add("a")
    clean.add("b")

    result = again.add("b", readd=True)

    assert result.readd is True
    assert result.counts == stores.count_release(clean.qdrant, clean.arango, "b")
    assert again.tagging() == clean.tagging()
    if baseline == "same":
        assert again.docs() == clean.docs()


def test_add_refuses_an_unknown_mode(tmp_path):
    stack = fx.Stack(tmp_path)

    with pytest.raises(ValueError, match="mode"):
        stack.add("a", mode="sometimes")

    assert stack.recorder.calls == []


# --- an add killed part way, then added again ---


class Killed(RuntimeError):
    """Stands in for the process dying mid-merge."""


def _killing_writer(inner, method, on_call):
    seen = {"n": 0}

    def hook(name):
        if name == method:
            seen["n"] += 1
            if seen["n"] == on_call:
                raise Killed(f"killed in {name}")

    return fx.GuardedWriter(inner, hook)


@pytest.mark.parametrize("baseline", ["same", "refreshed"])
@pytest.mark.parametrize("scenario", ["a-into-empty", "b-after-a"])
@pytest.mark.parametrize("kill_at", ["entities", "edges", "points"])
def test_add_killed_mid_merge_then_added_again_equals_a_clean_add(
    tmp_path, monkeypatch, scenario, kill_at, baseline
):
    """The leftovers are removed before the second add merges anything.

    With the same baseline a second merge would hide leftovers anyway (the merge replaces a
    release's own entries). A refreshed baseline that no longer has E1, R1 or point 1 is what
    shows they were removed: every kill below lands after at least one of those was written.
    Where the leftovers touched docs another release shares, the promise is equal counts,
    points and release tags; the shared docs keep their untagged unions (see
    ``Stack.tagging``).
    """
    monkeypatch.setattr(add_mod, "ARANGO_BATCH", 1)  # several batches, so a kill lands mid-way
    monkeypatch.setattr(add_mod, "QDRANT_BATCH", 1)
    release = scenario[0]
    clean, killed = fx.Stack(tmp_path / "clean"), fx.Stack(tmp_path / "killed")
    if scenario == "b-after-a":
        clean.add("a")
        killed.add("a")
    if baseline == "refreshed":
        clean.set_feed(fx.refreshed_feed(release, tmp_path / "refresh"))
    clean_result = clean.add(release)

    qdrant, arango = killed.qdrant, killed.arango
    if kill_at == "points":
        real_upsert = killed.qclient.upsert
        start = len(killed.qclient.upsert_batches)

        def upsert(collection_name, points):
            if len(killed.qclient.upsert_batches) > start:  # one batch of this add is in
                raise Killed("killed in a Qdrant batch")
            real_upsert(collection_name, points)

        killed.qclient.upsert = upsert
    else:
        arango = _killing_writer(arango, f"put_{kill_at}", on_call=2)

    with pytest.raises(Killed):
        killed.add(release, qdrant=qdrant, arango=arango)

    # Some of the release is in the stores, but the state does not hold it.
    marker = state.restoring_path(killed.state_dir, release)
    assert marker.exists()
    partial = stores.count_release(killed.qdrant, killed.arango, release)
    assert partial != stores.ReleaseCounts(0, 0, 0)
    held = state.load(killed.state_dir)
    assert held is None or release not in held.held

    if kill_at == "points":
        killed.qclient.upsert = real_upsert
    if baseline == "refreshed":
        killed.set_feed(fx.refreshed_feed(release, tmp_path / "refresh"))
    result = killed.add(release)

    assert result.readd is True
    assert result.counts == clean_result.counts
    assert killed.tagging() == clean.tagging()  # every count, point and release tag
    if baseline == "same" or scenario == "a-into-empty":
        assert killed.docs() == clean.docs()  # nothing shared, so field for field too
    assert state.load(killed.state_dir) == state.load(clean.state_dir)
    assert not marker.exists()


# --- a re-add whose check fails: the release's data stays (leftovers go only in step 6) ---


@pytest.mark.parametrize("bad", ["foreign-entity", "foreign-point"])
@pytest.mark.parametrize("before", ["held", "unfinished"])
def test_a_readd_whose_check_fails_keeps_the_release_data(tmp_path, monkeypatch, bad, before):
    stack = fx.Stack(tmp_path)
    stack.add("a")
    if before == "held":
        stack.add("b")
    else:
        _leave_unfinished(stack, "b", monkeypatch)  # b's partial data and marker; a is held
    counts = stores.count_release(stack.qdrant, stack.arango, "b")
    assert counts != stores.ReleaseCounts(0, 0, 0)
    stack.set_feed({c[0]: c[1] for c in _bad_feeds(tmp_path / "bad")}[bad])
    snapshot = stack.snapshot()

    with pytest.raises(errors.ReleaseCheckFailed):
        stack.add("b", readd=before == "held")

    assert stack.snapshot() == snapshot  # stores, state file and b's marker (if any)
    assert stores.count_release(stack.qdrant, stack.arango, "b") == counts


# --- no release state: another release's unfinished add ---


def _mark(stack, release):
    """Leave a restoring marker for ``release``, as an add that died before writing data does."""
    marker = state.restoring_path(stack.state_dir, release)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{}")


def _leave_unfinished(stack, release, monkeypatch):
    """Kill an add of ``release`` after its first point batch: its data in both stores, its
    marker left behind, no release state."""
    monkeypatch.setattr(add_mod, "QDRANT_BATCH", 1)
    real_upsert = stack.qclient.upsert
    start = len(stack.qclient.upsert_batches)

    def upsert(collection_name, points):
        if len(stack.qclient.upsert_batches) > start:
            raise Killed("killed in a Qdrant batch")
        real_upsert(collection_name, points)

    stack.qclient.upsert = upsert
    try:
        with pytest.raises(Killed):
            stack.add(release)
    finally:
        stack.qclient.upsert = real_upsert
    assert stores.count_release(stack.qdrant, stack.arango, release).points == 1


def _refused_without_a_write(stack, release, unfinished):
    before = stack.snapshot()
    calls = list(stack.recorder.calls)
    fetcher = stack.fetcher()

    with pytest.raises(errors.UnfinishedAdd) as caught:
        stack.add(release, fetcher=fetcher)

    assert caught.value.release == unfinished
    assert f"add {unfinished!r} again" in str(caught.value)
    assert stack.snapshot() == before  # live stores, state file and every marker
    assert fetcher.requested == []  # refused before fetching anything
    assert stack.recorder.calls == calls


def test_add_names_another_releases_unfinished_add_and_writes_nothing(tmp_path, monkeypatch):
    stack = fx.Stack(tmp_path)
    _leave_unfinished(stack, "b", monkeypatch)
    assert state.load(stack.state_dir) is None

    _refused_without_a_write(stack, "a", unfinished="b")


def test_once_the_unfinished_add_is_finished_the_other_release_adds(tmp_path, monkeypatch):
    clean = fx.Stack(tmp_path / "clean")
    clean.add("b")
    clean.add("a")
    stack = fx.Stack(tmp_path / "stack")
    _leave_unfinished(stack, "b", monkeypatch)
    with pytest.raises(errors.UnfinishedAdd):
        stack.add("a")

    assert stack.add("b").readd is True  # the advice in the error works
    stack.add("a")

    assert stack.docs() == clean.docs()
    assert state.load(stack.state_dir) == state.load(clean.state_dir)


@pytest.mark.parametrize("data_of", ["none", "a", "b", "both"])
def test_markers_for_two_releases_and_no_state(tmp_path, monkeypatch, data_of):
    """Markers for both a and b; which release's partial data is in the stores varies.

    a's own leftovers path wins for a only when every stored point and entity is a's. b's
    marker with none of b's data in the stores blocks nothing. b's data in the stores blocks a,
    fail closed, even when a's data is there too. Two adds that both left data can only come
    from adds run at the same time (each add refuses at step 1 while another's unfinished data
    is stored), and then neither can finish the other: each names the other, nothing is
    written, and the stores need repair by hand.
    """
    stack = fx.Stack(tmp_path)
    if data_of in ("none", "a"):
        _mark(stack, "b")  # b's add died before writing data
    if data_of in ("none", "b"):
        _mark(stack, "a")
    if data_of in ("a", "both"):
        _leave_unfinished(stack, "a", monkeypatch)
    if data_of == "b":
        _leave_unfinished(stack, "b", monkeypatch)
    if data_of == "both":
        with monkeypatch.context() as m:  # two adds at once: b passed step 1 before a wrote
            m.setattr(add_mod, "refuse_foreign_data", lambda *a, **k: None)
            _leave_unfinished(stack, "b", monkeypatch)

    if data_of in ("b", "both"):
        _refused_without_a_write(stack, "a", unfinished="b")
        if data_of == "both":
            _refused_without_a_write(stack, "b", unfinished="a")
        return

    result = stack.add("a")

    assert result.readd is (data_of == "a")
    assert "a" in state.load(stack.state_dir).held
    assert not state.restoring_path(stack.state_dir, "a").exists()
    assert state.restoring_path(stack.state_dir, "b").exists()  # not a's to remove


# --- the named graph is ensured on every add ---


def test_a_run_killed_before_the_named_graph_gets_it_on_the_next_add(tmp_path):
    stack = fx.Stack(tmp_path)

    def kill_at_graph(name):
        if name == "graph":
            raise Killed("killed between the structure restore and the named graph")

    stack.recorder.before_live_write = kill_at_graph
    with pytest.raises(Killed):
        stack.add("a")
    assert ("restore", fx.LIVE_DB, False) in stack.recorder.calls  # the structure is there
    stack.recorder.before_live_write = None

    start = len(stack.recorder.calls)
    stack.add("a")
    assert ("graph",) in stack.recorder.calls[start:]
    assert ("restore", fx.LIVE_DB, False) not in stack.recorder.calls[start:]

    start = len(stack.recorder.calls)
    stack.add("b")  # and on an add into a graph that is already whole
    assert ("graph",) in stack.recorder.calls[start:]


# --- manifest asset names are plain file names ---

UNSAFE_NAMES = ["/etc/x", "../x", "a/b", "a\\b", "", ".", ".."]


def _tree(root):
    """Every file and directory under ``root``, with each file's bytes.

    The install lock file, and a state directory holding nothing else, are not counted: the
    lock is taken (and its file made) before any check runs, and is not state.
    """
    out = {}
    for p in sorted(root.rglob("*")):
        if p.name == "install.lock":
            continue
        if p.is_dir() and [c.name for c in p.iterdir()] == ["install.lock"]:
            continue
        out[str(p.relative_to(root))] = p.read_bytes() if p.is_file() else None
    return out


def _rename_asset(feed, which, name):
    """Point ``which`` asset ("qdrant", "arango" or "diff") of ``feed`` at ``name``.

    The bytes are served under the new name too, except for an absolute name: a run that
    failed to refuse it then finds nothing to download, so no run of this test can write
    outside its temp dir.
    """
    if which == "diff":
        entry = feed.manifest["diffs"][0]
        old, entry["asset"] = entry["asset"], name
    else:
        assets = feed.manifest["baselines"][0]["assets"]
        old, assets[which] = assets[which], name
    if not name.startswith("/"):
        feed.assets[name] = feed.assets[old]


@pytest.mark.parametrize("name", UNSAFE_NAMES)
@pytest.mark.parametrize("which", ["qdrant", "arango", "diff"])
def test_add_refuses_an_unsafe_asset_name_before_anything(tmp_path, which, name):
    stack = fx.Stack(tmp_path / "install")
    feed = fx.build_feed("a", tmp_path / "feed", diffs=[_a_diff()])
    _rename_asset(feed, which, name)
    stack.set_feed(feed)
    tree = _tree(tmp_path)
    fetcher = stack.fetcher()

    with pytest.raises(ManifestError):
        stack.add("a", fetcher=fetcher)

    assert _tree(tmp_path) == tree  # nothing created or removed, in the work dir or outside
    assert [u for u in fetcher.requested if not u.endswith("/manifest.json")] == []
    assert stack.recorder.calls == []


@pytest.mark.parametrize("name", UNSAFE_NAMES)
def test_apply_chain_refuses_an_unsafe_diff_asset_name(tmp_path, name):
    stack = fx.Stack(tmp_path)
    stack.add("a")
    feed = fx.build_feed("a", tmp_path / "feed", diffs=[_a_diff()])
    _rename_asset(feed, "diff", name)
    stack.set_feed(feed)
    fetcher = stack.fetcher()
    client = feed_client(fetcher, fx.REPO, stack.index.get("a"))
    (tmp_path / "x").write_bytes(b"not the chain's")  # where "../x" would land, and be discarded
    tree = _tree(tmp_path)
    before = stack.snapshot()

    with pytest.raises(ManifestError):
        _chain(stack, client, feed.manifest["diffs"])

    assert _tree(tmp_path) == tree
    assert stack.snapshot() == before  # the cursor did not move
    assert fetcher.requested == []


def test_apply_chain_checks_every_asset_name_before_the_first_download(tmp_path):
    second = fx.diff_records("a", "a-d1", "a-d2", [records.edge_delete_in_release("a", "R1")])
    stack = fx.Stack(tmp_path)
    stack.add("a")
    feed = fx.build_feed("a", tmp_path / "feed", diffs=[_a_diff(), second])
    feed.manifest["diffs"][1]["asset"] = "../a-d2.jsonl.zst"
    stack.set_feed(feed)
    fetcher = stack.fetcher()
    client = feed_client(fetcher, fx.REPO, stack.index.get("a"))
    before = stack.snapshot()

    with pytest.raises(ManifestError):
        _chain(stack, client, feed.manifest["diffs"])

    assert stack.snapshot() == before  # the good first diff was not applied either
    assert fetcher.requested == []


def test_asset_path_joins_only_a_plain_file_name(tmp_path):
    assert index.asset_path(tmp_path, "feed-a.qdrant.jsonl.zst") == (
        tmp_path / "feed-a.qdrant.jsonl.zst"
    )
    for name in [*UNSAFE_NAMES, None, "x\x00y"]:
        with pytest.raises(ManifestError):
            index.asset_path(tmp_path, name)


# --- diffs after the baseline ---


def _a_diff():
    body = [
        records.in_release(
            records.point_upsert(
                "a-p3", [0.3, 0.2, 0.3, 0.4], {"filename": "new.md", "release": "a"}
            ),
            "a",
        ),
        records.in_release(
            records.entity_upsert(
                "E5",
                {
                    "name": "E5",
                    "type": "Thing",
                    "releases": ["a"],
                    "name_variants": ["e5"],
                    "source_documents": ["a/e5.md"],
                },
            ),
            "a",
        ),
        records.edge_delete_in_release("a", "RA"),
    ]
    return fx.diff_records("a", "a-base", "a-d1", body)


def test_add_replays_diffs_after_the_baseline(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.set_feed(fx.build_feed("a", tmp_path / "d", diffs=[_a_diff()]))

    result = stack.add("a")

    assert result.diffs_applied == 1 and result.head_sha == "a-d1"
    assert result.baseline_tag == "feed-a"
    held = state.load(stack.state_dir).held["a"]
    assert held.cursor == "a-d1"
    assert held.last_update == {"at": fx.NOW, "outcome": "added", "applied": 1}
    assert "a-p3" in stack.qclient.points
    assert "E5" in stack.live.collections[fx.ENTITIES]
    assert "RA" not in stack.live.collections[fx.RELATIONSHIPS]
    diff_url = f"https://github.com/{fx.REPO}/releases/download/feed-a/a-d1.jsonl.zst"
    assert diff_url in stack.last_fetcher.requested
    assert result.counts == stores.ReleaseCounts(points=3, entities=4, edges=1)


def _chain_setup(tmp_path, diffs):
    stack = fx.Stack(tmp_path)
    stack.add("a")  # from a feed with no diffs yet: the cursor is the baseline's
    stack.set_feed(fx.build_feed("a", tmp_path / "d", diffs=diffs))  # then the diffs appear
    entry = stack.index.get("a")
    client = feed_client(stack.fetcher(), fx.REPO, entry)
    return stack, client


def _chain(stack, client, diffs):
    return chain.apply_chain(
        "a",
        diffs,
        client=client,
        qdrant=stack.qdrant,
        arango=stack.arango,
        state_dir=stack.state_dir,
        work_dir=stack.work_dir,
    )


def test_apply_chain_advances_the_cursor_after_each_diff_and_stops_at_a_bad_one(tmp_path):
    second = fx.diff_records(
        "a",
        "a-d1",
        "a-d2",
        [records.edge_delete_in_release("a", "R1")],
    )
    stack, client = _chain_setup(tmp_path, [_a_diff(), second])
    feed = stack.feeds["a"]
    diffs = copy.deepcopy(feed.manifest["diffs"])
    diffs[1]["sha256"] = "0" * 64  # the second diff's download fails its checksum

    with pytest.raises(ChecksumError):
        _chain(stack, client, diffs)

    assert state.load(stack.state_dir).held["a"].cursor == "a-d1"
    assert "R1" in stack.live.collections[fx.RELATIONSHIPS]  # the bad diff changed nothing


def test_a_state_file_that_vanishes_during_the_chain_is_a_state_error(tmp_path, monkeypatch):
    stack = fx.Stack(tmp_path)
    stack.set_feed(fx.build_feed("a", tmp_path / "d", diffs=[_a_diff()]))
    real_chain = add_mod.apply_chain

    def chain_then_vanish(*args, **kwargs):
        applied = real_chain(*args, **kwargs)
        state.state_path(stack.state_dir).unlink()
        return applied

    monkeypatch.setattr(add_mod, "apply_chain", chain_then_vanish)

    with pytest.raises(errors.ReleaseStateError, match="disappeared"):
        stack.add("a")


def test_refuse_foreign_data_is_the_public_step_one_check(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.qclient.exists = True  # a single-release install's collection, with one point
    stack.qdrant.upsert_points([("x", [0.1, 0.2, 0.3, 0.4], {"filename": "x.md"})])

    with pytest.raises(errors.LegacyInstall):
        add_mod.refuse_foreign_data(stack.qdrant, stack.arango, None, stack.state_dir)


def test_apply_chain_holds_the_install_lock(tmp_path):
    stack, client = _chain_setup(tmp_path, [_a_diff()])
    before = stack.snapshot()

    with fx.lock_held_by_another_process(stack.state_dir):
        with pytest.raises(errors.InstallBusy):
            _chain(stack, client, stack.feeds["a"].manifest["diffs"])

    assert stack.snapshot() == before
    assert _chain(stack, client, stack.feeds["a"].manifest["diffs"]) == 1  # re-entrant here


def test_apply_chain_applies_every_diff_and_returns_the_count(tmp_path):
    second = fx.diff_records("a", "a-d1", "a-d2", [records.edge_delete_in_release("a", "R1")])
    stack, client = _chain_setup(tmp_path, [_a_diff(), second])

    applied = _chain(stack, client, stack.feeds["a"].manifest["diffs"])

    assert applied == 2
    assert state.load(stack.state_dir).held["a"].cursor == "a-d2"
    assert "R1" not in stack.live.collections[fx.RELATIONSHIPS]
    assert not any(stack.work_dir.glob("a-d*.jsonl.zst"))  # consumed downloads are removed


def test_apply_chain_refuses_a_release_the_state_does_not_hold(tmp_path):
    stack, client = _chain_setup(tmp_path, [_a_diff()])

    with pytest.raises(errors.ReleaseNotHeld):
        chain.apply_chain(
            "b",
            [],
            client=client,
            qdrant=stack.qdrant,
            arango=stack.arango,
            state_dir=stack.state_dir,
            work_dir=stack.work_dir,
        )


def test_apply_chain_refuses_a_diff_that_does_not_follow_the_cursor(tmp_path):
    stack, client = _chain_setup(tmp_path, [_a_diff()])
    st = state.load(stack.state_dir)
    st.held["a"].cursor = "somewhere-else"
    state.save(stack.state_dir, st)
    before = stack.snapshot()

    with pytest.raises(ChainGapError):
        _chain(stack, client, stack.feeds["a"].manifest["diffs"])

    assert stack.snapshot() == before


def test_add_streams_in_batches_and_reads_the_bundle_twice(tmp_path, monkeypatch):
    monkeypatch.setattr(add_mod, "ARANGO_BATCH", 2)
    monkeypatch.setattr(add_mod, "QDRANT_BATCH", 1)
    reads = []
    real_read = add_mod.bundle.read_bundle

    def read_bundle(path):
        reads.append(str(path))
        return real_read(path)

    monkeypatch.setattr(add_mod.bundle, "read_bundle", read_bundle)
    stack = fx.Stack(tmp_path)
    puts = []
    arango = fx.GuardedWriter(stack.arango, puts.append)

    stack.add("a", arango=arango)

    assert [len(b) for b in stack.qclient.upsert_batches] == [1, 1]
    assert puts.count("put_entities") == 2 and puts.count("put_edges") == 1  # 3 and 2 docs
    assert len([p for p in reads if p.endswith(".qdrant.jsonl.zst")]) == 2  # check, then write


# --- ops: no subprocess, staging dropped, the restoring marker ---


def test_add_never_runs_a_subprocess(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a subprocess was started: {args!r}")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(subprocess, "run", refuse)
    stack = fx.Stack(tmp_path)

    stack.add("a")
    first = list(stack.recorder.calls)
    stack.add("b")

    assert [c[0] for c in first] == [
        "download",
        "download",
        "decompress",
        "drop",
        "restore",
        "staging_writer",
        "restore",
        "graph",
        "drop",
        "indexes",
        "lexical",
    ]
    assert first[3] == ("drop", fx.staging_db("a"))
    assert first[4] == ("restore", fx.staging_db("a"), True)
    assert first[6] == ("restore", fx.LIVE_DB, False)
    assert first[8] == ("drop", fx.staging_db("a"))
    assert "subprocess" not in add_mod.__dict__ and "subprocess" not in chain.__dict__


@pytest.mark.parametrize("outcome", ["success", "check-failed", "merge-failed"])
def test_add_drops_the_staging_database_on_success_and_on_failure(tmp_path, outcome):
    stack = fx.Stack(tmp_path)
    arango = stack.arango
    if outcome == "check-failed":
        pts = [fx.point("a", 1, payload_release="b")]
        stack.set_feed(fx.build_feed("a", tmp_path / "bad", pts=pts))
    if outcome == "merge-failed":
        arango = _killing_writer(arango, "put_edges", on_call=1)

    if outcome == "success":
        stack.add("a")
    else:
        with pytest.raises((errors.ReleaseCheckFailed, Killed)):
            stack.add("a", arango=arango)

    assert fx.staging_db("a") not in stack.server.databases
    drops = [i for i, c in enumerate(stack.recorder.calls) if c == ("drop", fx.staging_db("a"))]
    restore = stack.recorder.calls.index(("restore", fx.staging_db("a"), True))
    assert drops[0] < restore < drops[-1]  # dropped before the restore and again after


def test_an_existing_staging_database_is_dropped_before_the_restore(tmp_path):
    stack = fx.Stack(tmp_path)
    stale = stack.server.db(fx.staging_db("a"))  # left by an earlier run that was killed
    stale.db_exists = True
    stale.collections["scratch"] = {"x": {"_key": "x"}}
    stale.collections[fx.ENTITIES] = {"Z": {"_key": "Z", "releases": ["zzz"]}}

    stack.add("a")

    assert "Z" not in stack.live.collections[fx.ENTITIES]
    assert fx.staging_db("a") not in stack.server.databases


# The live writes each scenario must run, every one after the marker is written. The payload
# and lexical indexes run after the marker is deleted (R54): they only affect performance.
_MERGE = {"put_entities", "put_edges", "upsert_points"}
_INDEXES = {"indexes", "lexical"}
_REMOVE = {"delete_points_in_release", "delete_edges", "delete_entities"}
MARKER_SCENARIOS = {
    "empty-install": ("a", _MERGE | {"restore", "graph", "ensure_collection"}),
    "b-after-a": ("b", _MERGE),
    "readd": ("b", _MERGE | _REMOVE),  # no marker before this add: its deletes pin the order
    "unfinished": ("a", _MERGE | _REMOVE),  # the killed add's marker is still there
}


def _state_bytes(stack):
    path = state.state_path(stack.state_dir)
    return path.read_bytes() if path.exists() else None


@pytest.mark.parametrize("scenario", list(MARKER_SCENARIOS))
def test_the_restoring_marker_is_written_before_any_live_write_and_removed_once_recorded(
    tmp_path, monkeypatch, scenario
):
    release, expected = MARKER_SCENARIOS[scenario]
    stack = fx.Stack(tmp_path)
    kw = {}
    if scenario in ("b-after-a", "readd"):
        stack.add("a")
    if scenario == "readd":
        stack.add("b")
        kw["readd"] = True
    if scenario == "unfinished":
        _leave_unfinished(stack, "a", monkeypatch)
    marker = state.restoring_path(stack.state_dir, release)
    state_file = _state_bytes(stack)
    writes, indexes = [], []

    def hook(name):
        if name in _INDEXES:  # the release is recorded and whole: the marker is gone
            assert not marker.exists(), f"{name} ran before the restoring marker was deleted"
            assert release in state.load(stack.state_dir).held
            indexes.append(name)
            return
        assert marker.exists(), f"{name} ran before the restoring marker was written"
        writes.append(name)

    def store_hook(name):
        hook(name)
        # Every store write runs before the state records the release.
        assert _state_bytes(stack) == state_file

    stack.recorder.before_live_write = hook
    stack.add(
        release,
        qdrant=fx.GuardedWriter(stack.qdrant, store_hook),
        arango=fx.GuardedWriter(stack.arango, store_hook),
        **kw,
    )

    assert expected <= set(writes), expected - set(writes)
    assert set(indexes) == _INDEXES
    assert not marker.exists()
    assert release in state.load(stack.state_dir).held


def test_the_restoring_marker_goes_once_the_baseline_is_recorded_and_before_the_diffs(
    tmp_path, monkeypatch
):
    """The marker stays through the baseline merge and the state save that records the release
    at its baseline; it is gone before the payload and lexical indexes (R54) and before the
    first diff is written. A diff that fails after that leaves a release that is whole at its
    cursor, as a nightly diff does.
    """
    stack = fx.Stack(tmp_path)
    stack.set_feed(fx.build_feed("a", tmp_path / "d", diffs=[_a_diff()]))
    marker = state.restoring_path(stack.state_dir, "a")
    events = []
    real_save = state.save

    def recorded():
        st = state.load(stack.state_dir)
        return st.held["a"].cursor if st is not None and "a" in st.held else None

    def save(state_dir, st):
        real_save(state_dir, st)
        events.append(("save", marker.exists(), recorded()))

    def store_write(name):
        events.append(("store", marker.exists(), recorded()))

    def op(name):
        events.append((name, marker.exists(), recorded()))

    monkeypatch.setattr(state, "save", save)
    stack.recorder.before_live_write = op
    stack.add(
        "a",
        qdrant=fx.GuardedWriter(stack.qdrant, store_write),
        arango=fx.GuardedWriter(stack.arango, store_write),
    )

    first_save = next(e for e in events if e[0] == "save")
    assert first_save == ("save", True, "a-base")  # recorded at its baseline, marker still there
    indexes = next(e for e in events if e[0] == "indexes")
    assert indexes == ("indexes", False, "a-base")  # after the marker is deleted
    assert events.index(first_save) < events.index(indexes)
    lexical = [e for e in events if e[0] == "lexical"]
    assert lexical == [("lexical", False, "a-base"), ("lexical", False, "a-d1")]
    baseline = [e for e in events if e[0] == "store" and e[2] is None]
    diff = [e for e in events if e[0] == "store" and e[2] is not None]
    assert baseline and all(e[1] for e in baseline)  # the baseline merge ran under the marker
    assert diff and all(e == ("store", False, "a-base") for e in diff)  # the diff ran after it
    assert events.index(indexes) < events.index(lexical[0]) < events.index(diff[0])
    assert events.index(diff[-1]) < events.index(lexical[1])
    assert not marker.exists() and recorded() == "a-d1"


@pytest.mark.parametrize("fails", ["baseline-asset", "check", "diff"])
def test_a_failed_add_leaves_no_download_behind(tmp_path, fails):
    stack = fx.Stack(tmp_path)
    if fails == "check":  # downloaded and extracted, then refused
        pts = [fx.point("a", 1), fx.point("a", 2, payload_release="b")]
        stack.set_feed(fx.build_feed("a", tmp_path / "bad", pts=pts))
    else:
        stack.set_feed(fx.build_feed("a", tmp_path / "d", diffs=[_a_diff()]))
        gone = "a-d1.jsonl.zst" if fails == "diff" else "feed-a.arango.json.zst"
        del stack.feeds["a"].assets[gone]  # the Qdrant bundle downloads first, then this fails

    with pytest.raises((FileNotFoundError, errors.ReleaseCheckFailed)):
        stack.add("a")

    assert not (stack.work_dir / "add-a").exists()


def test_a_staging_name_equal_to_the_live_database_is_refused(tmp_path, monkeypatch):
    stack = fx.Stack(tmp_path)
    monkeypatch.setattr(
        fx, "ENDPOINTS", dataclasses.replace(fx.ENDPOINTS, database=fx.staging_db("a"))
    )

    with pytest.raises(ValueError, match="staging"):
        stack.add("a")

    assert stack.recorder.calls == []


# --- final review: the engine owns the chunk_text lexical lane (R50) ---


def _a_text_diff():
    """A diff for a: one new point whose text is only in ``_node_content``, as in real bundles."""
    payload = {
        "filename": "new.md",
        "release": "a",
        "_node_content": json.dumps({"text": "a chunk 3"}),
    }
    point = records.in_release(records.point_upsert("a-p3", [0.3, 0.2, 0.3, 0.4], payload), "a")
    return fx.diff_records("a", "a-base", "a-d1", [point])


def _chunk_text(stack):
    return {pid: p["payload"].get("chunk_text") for pid, p in stack.qclient.points.items()}


def test_an_add_fills_chunk_text_for_its_baseline_and_its_diffs(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.set_feed(fx.build_feed("a", tmp_path / "d", diffs=[_a_text_diff()]))

    stack.add("a")

    assert "chunk_text" in stack.qclient.payload_schema
    assert _chunk_text(stack) == {"a-p1": "a chunk 1", "a-p2": "a chunk 2", "a-p3": "a chunk 3"}
    ops = [c[0] for c in stack.recorder.calls if c[0] in ("upsert", "indexes", "lexical")]
    assert ops == ["indexes", "lexical", "lexical"]  # after the upsert, and after the chain


def test_an_add_with_no_diffs_runs_the_lexical_op_once(tmp_path):
    stack = fx.Stack(tmp_path)

    stack.add("a")
    stack.add("b")

    assert stack.recorder.calls.count(("lexical",)) == 2  # once per add
    assert set(_chunk_text(stack)) == {"a-p1", "a-p2", "b-p1", "b-p2"}
    assert None not in _chunk_text(stack).values()


def test_the_real_lexical_op_fills_chunk_text_incrementally_on_the_endpoints(monkeypatch):
    seen = []

    def incremental(url, collection, **kwargs):
        seen.append((url, collection))
        return "ready"

    monkeypatch.setattr(lexical_index, "incremental_chunk_text_index", incremental)
    ops = add_mod.AddOps.real(fx.ENDPOINTS)

    assert ops.ensure_lexical_index() == "ready"
    assert seen == [(fx.ENDPOINTS.qdrant_url, fx.ENDPOINTS.collection)]


# --- final review: the indexes run after the marker is deleted (R54) ---

# What an add or an update says when an index step fails; the steps only affect speed (R68).
INDEX_WARNINGS = {
    "ensure_payload_indexes": (
        "Ensuring the release and filename search indexes failed (LexicalIndexError); searches "
        "still work, perhaps more slowly, and the next update tries again."
    ),
    "ensure_lexical_index": (
        "Filling the keyword search lane failed (LexicalIndexError); keyword search may miss "
        "some text until the next update finishes the fill."
    ),
}


def test_an_index_failure_leaves_the_release_whole_and_the_next_update_heals_it(tmp_path):
    stack = fx.Stack(tmp_path)
    real = stack.recorder.ensure_payload_indexes

    def fails_once():
        stack.recorder.ensure_payload_indexes = real
        raise lexical_index.LexicalIndexError("release index create failed: 503")

    stack.recorder.ensure_payload_indexes = fails_once
    result = stack.add("a", mode="follow-current")  # a warning now, not an error (R68)

    assert result.warnings == [INDEX_WARNINGS["ensure_payload_indexes"]]
    assert state.load(stack.state_dir).held["a"].cursor == "a-base"  # recorded and whole
    assert not state.restoring_path(stack.state_dir, "a").exists()
    assert stores.count_release(stack.qdrant, stack.arango, "a") == stores.ReleaseCounts(2, 3, 2)

    start = len(stack.recorder.calls)
    fetcher = stack.fetcher()
    outcomes, proposals = update_mod.update_releases(
        index_loader=lambda: stack.index,
        client_for=lambda entry: feed_client(fetcher, fx.REPO, entry),
        endpoints=fx.ENDPOINTS,
        qdrant=stack.qdrant,
        arango=stack.arango,
        state_dir=stack.state_dir,
        work_dir=stack.work_dir,
        now=lambda: fx.NOW,
        ops=stack.recorder.ops(),
    )

    assert [(o.release, o.outcome) for o in outcomes] == [("a", "up-to-date")]
    assert stack.recorder.calls[start:] == [("indexes",), ("lexical",)]  # no re-download
    assert not any(url.endswith(".zst") for url in fetcher.requested)


# --- the real ops wiring ---


def test_real_ops_restore_through_the_analyzer_safe_path(tmp_path, monkeypatch):
    calls = []
    for name in (
        "ensure_view_analyzers",
        "restore_arango_dump",
        "drop_database",
        "ensure_named_graph",
        "decompress",
    ):
        monkeypatch.setattr(
            restore_ops, name, lambda *a, _n=name, **k: calls.append((_n, a, k)) or []
        )
    monkeypatch.setattr(stores, "ensure_payload_indexes", lambda ep: calls.append(("idx", ep)))
    monkeypatch.setattr(
        writers.ArangoConsumerWriter,
        "connect",
        classmethod(lambda cls, *a, **k: calls.append(("connect", a, k)) or "writer"),
    )
    ops = add_mod.AddOps.real(fx.ENDPOINTS)
    url, user, pw = fx.ENDPOINTS.arango_url, "root", fx.CANARY

    ops.restore_arango_dump("embeddington_stage_a", "/d", import_data=True)
    ops.restore_arango_dump(fx.LIVE_DB, "/d", import_data=False)
    ops.drop_database("embeddington_stage_a")
    ops.ensure_named_graph()
    ops.ensure_payload_indexes()
    assert ops.staging_writer("embeddington_stage_a") == "writer"

    assert calls == [
        ("ensure_view_analyzers", (url, "embeddington_stage_a", user, pw, "/d"), {}),
        (
            "restore_arango_dump",
            (url, "embeddington_stage_a", user, pw, "/d"),
            {"import_data": True},
        ),
        ("ensure_view_analyzers", (url, fx.LIVE_DB, user, pw, "/d"), {}),
        ("restore_arango_dump", (url, fx.LIVE_DB, user, pw, "/d"), {"import_data": False}),
        ("drop_database", (url, "embeddington_stage_a", user, pw), {}),
        (
            "ensure_named_graph",
            (url, fx.LIVE_DB, user, pw),
            {
                "graph_name": "servicenow_graph_v3",
                "entities": fx.ENTITIES,
                "relationships": fx.RELATIONSHIPS,
            },
        ),
        ("idx", fx.ENDPOINTS),
        (
            "connect",
            (url, "embeddington_stage_a", user, pw),
            {"entities": fx.ENTITIES, "relationships": fx.RELATIONSHIPS},
        ),
    ]


# --- errors ---


def test_release_errors_name_the_release_and_are_embeddington_errors():
    cases = [
        errors.ReleaseNotOffered("a"),
        errors.LastReleaseRefused("a"),
        errors.ReleaseCheckFailed("a", "3 staged entities belong to another release"),
        errors.ReleaseNotHeld("a"),
    ]
    for exc in cases:
        assert isinstance(exc, EmbeddingtonError)
        assert exc.release == "a" and "'a'" in str(exc)
    assert "3 staged entities belong to another release" in str(cases[2])
    assert cases[2].detail == "3 staged entities belong to another release"
    assert isinstance(errors.LegacyInstall(), EmbeddingtonError)
    assert "migrate" in str(errors.LegacyInstall())
    unfinished = errors.UnfinishedAdd("b")
    assert isinstance(unfinished, EmbeddingtonError)
    assert unfinished.release == "b" and "add 'b' again" in str(unfinished)


def test_add_refuses_while_another_change_holds_the_lock(tmp_path):
    stack = fx.Stack(tmp_path)
    before = stack.snapshot()

    with fx.lock_held_by_another_process(stack.state_dir):
        with pytest.raises(errors.InstallBusy):
            stack.add("a")

    assert stack.snapshot() == before  # stores, state file and markers untouched
    assert stack.recorder.calls == []  # no op ran
    assert stack.add("a").release == "a"  # and it runs once the holder is gone


# --- PR 190's final review, carried over: the defaults are published before the fill (R61) ---


@pytest.mark.parametrize("op", list(INDEX_WARNINGS))
def test_an_index_step_that_fails_after_the_save_is_a_warning_and_the_add_finishes(tmp_path, op):
    """The indexes and the lexical fill only affect performance: a store failure in either is a
    warning on the result, and the add still replays its diffs and publishes (R61, R68).
    """
    clean = fx.Stack(tmp_path / "clean")
    clean.set_feed(fx.build_feed("a", tmp_path / "clean-feed", diffs=[_a_diff()]))
    clean.add("a")
    stack = fx.Stack(tmp_path / "broken")
    stack.set_feed(fx.build_feed("a", tmp_path / "broken-feed", diffs=[_a_diff()]))

    def broken():
        raise lexical_index.LexicalIndexError("scroll failed: 503")

    setattr(stack.recorder, op, broken)
    result = stack.add("a")

    assert result.warnings == [INDEX_WARNINGS[op]]  # once, though the fill runs twice
    assert result.diffs_applied == 1 and result.head_sha == "a-d1"
    held = state.load(stack.state_dir).held["a"]
    assert held.cursor == "a-d1"
    assert held.last_update == {"at": fx.NOW, "outcome": "added", "applied": 1}
    assert not state.restoring_path(stack.state_dir, "a").exists()
    assert stack.docs()[1:] == clean.docs()[1:]  # the graph, whole
    assert set(stack.qclient.points) == set(clean.qclient.points)  # and every point
    assert (stack.state_dir / "current_release").read_text() == "a\n"
    assert (stack.state_dir / "newest_release").read_text() == "a\n"
    offered = json.loads((stack.state_dir / "releases" / "offered.json").read_text())
    assert [(o["name"], o["held"]) for o in offered] == [("a", True), ("b", False)]


@pytest.mark.parametrize("op", list(INDEX_WARNINGS))
def test_an_index_step_that_fails_with_another_error_still_raises_out_of_the_add(tmp_path, op):
    """Only a store failure (LexicalIndexError, which wraps every one) is a warning; anything
    else is a fault in the step itself and must not pass as a slow search."""
    stack = fx.Stack(tmp_path)

    def faulty():
        raise TypeError("a fault in the step")

    setattr(stack.recorder, op, faulty)
    with pytest.raises(TypeError, match="a fault in the step"):
        stack.add("a")

    assert "a" in state.load(stack.state_dir).held  # recorded before the index steps ran
