"""Tests for updating every release an install holds, each on its own chain.

Every test runs the real Qdrant and Arango writers over the fake clients (``fx.Stack``), reads
feeds through a fake fetcher, and adds releases with the recording ops, so nothing reaches a
network, a container runtime or a real store. The update never asks anything: it returns what
it did per release, and what it proposes, for the caller to queue.
"""

import dataclasses
import functools
import json

import pytest

from consumer import lexical_index
from consumer.releases import add as add_mod
from consumer.releases import chain as chain_mod
from consumer.releases import drop as drop_mod
from consumer.releases import errors, state, stores
from consumer.releases import update as update_mod
from consumer.releases.index import feed_client, human_size, parse_index
from embeddington.errors import ManifestError
from embeddington.format import records
from tests.releases import fixtures as fx
from tests.releases.test_add import INDEX_WARNINGS, _leave_unfinished

LATER = "2026-12-08T03:00:00+00:00"
LABELS = {"a": "Alpha", "b": "Beta", "c": "Gamma"}
SIZES = {"a": 628_090_435, "b": 609_237_634, "c": 1_735_787_224}


# --- helpers ---


def _index(current, *names):
    """An index offering ``names`` in that order (newest first), ``current`` the current one."""
    doc = {"schema_version": "1.0", "current": current, "releases": []}
    for name in names:
        doc["releases"].append(
            {
                "name": name,
                "label": LABELS[name],
                "status": "current" if name == current else "updated",
                "feed_tag": f"feed-{name}",
                "baseline_size_bytes": SIZES[name],
                "disk_estimate_bytes": 4 * SIZES[name],
            }
        )
    return parse_index(doc)


def _stack(tmp_path, **modes):
    """A stack holding each release in ``modes`` (added in the order given) in that mode."""
    stack = fx.Stack(tmp_path)
    for release, mode in modes.items():
        stack.add(release, mode=mode)
    return stack


def _c_feed(tmp_path, diffs=()):
    """Release c's feed: it shares E1, E2 and R1 with a and b, and has E7 and RC of its own."""
    ents = [fx.entity("c", "E1"), fx.entity("c", "E2"), fx.entity("c", "E7")]
    eds = [fx.edge("c", "R1", "E1", "E2"), fx.edge("c", "RC", "E2", "E7")]
    return fx.build_feed("c", tmp_path / "sums-c", entities=ents, edges=eds, diffs=diffs)


def _update(stack, index, *, fetcher=None, loader=None, add_ops=None, ops=None, **how):
    """Run update_releases against ``stack`` with ``index`` as the published index.

    ``add_ops`` are the ops of the add the update starts, ``ops`` the run's own; the recorder's
    when None. ``how`` goes to update_releases as it is (``refill``).
    """
    stack.last_fetcher = fetcher or stack.fetcher()
    return update_mod.update_releases(
        index_loader=loader or (lambda: index),
        client_for=lambda entry: feed_client(stack.last_fetcher, fx.REPO, entry),
        endpoints=fx.ENDPOINTS,
        qdrant=stack.qdrant,
        arango=stack.arango,
        state_dir=stack.state_dir,
        work_dir=stack.work_dir,
        now=lambda: LATER,
        add=functools.partial(add_mod.add_release, ops=add_ops or stack.recorder.ops()),
        ops=ops or stack.recorder.ops(),
        **how,
    )


def _summary(outcomes):
    """(release, outcome, applied, error class name or None) for each outcome, in order."""
    return [
        (o.release, o.outcome, o.applied, type(o.error).__name__ if o.error else None)
        for o in outcomes
    ]


def _kinds(proposals):
    return [(p.kind, p.release) for p in proposals]


def _requested(stack, release):
    """Every URL the last update requested from ``release``'s feed."""
    return [u for u in stack.last_fetcher.requested if f"/download/feed-{release}/" in u]


def _held(stack):
    return state.load(stack.state_dir).held


def _release_points(stack, release):
    return {k: v for k, v in stack.qclient.points.items() if v["payload"]["release"] == release}


def _entries_of(stack, release):
    """Each edge's provenance entries from ``release``, keyed by edge."""
    out = {}
    for key, doc in stack.live.collections[fx.RELATIONSHIPS].items():
        mine = [e for e in doc["provenance"] if e["release"] == release]
        if mine:
            out[key] = mine
    return out


def _tagged(stack, release):
    return {k for k, d in stack.live.collections[fx.ENTITIES].items() if release in d["releases"]}


def _picture_of(stack, release):
    """What ``release`` holds: its points, the entities tagged with it, its edge entries."""
    return (
        _release_points(stack, release),
        _tagged(stack, release),
        _entries_of(stack, release),
        stores.count_release(stack.qdrant, stack.arango, release),
    )


def _with_diffs(stack, tmp_path, release, *diffs):
    stack.set_feed(fx.build_feed(release, tmp_path / f"d-{release}", diffs=list(diffs)))


def _deletes_in_a():
    """a stops publishing shared.md and its R1 entry; b publishes both too."""
    body = [
        records.point_delete_in_release("a", "shared.md"),
        records.edge_delete_in_release("a", "R1"),
    ]
    return fx.diff_records("a", "a-base", "a-d1", body)


def _b_diff():
    """A diff for b: one new point of b's own."""
    point = records.point_upsert(
        "b-p3", [0.3, 0.2, 0.3, 0.5], {"filename": "b-new.md", "release": "b"}
    )
    return fx.diff_records("b", "b-base", "b-d1", [records.in_release(point, "b")])


def _mark(stack, release):
    marker = state.restoring_path(stack.state_dir, release)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"release": release, "started_at": fx.NOW}) + "\n")


def _add_why(name):
    from consumer.releases.index import human_size

    return (
        f"{LABELS[name]} (updated) is available and this install doesn't hold it: "
        f"about {human_size(SIZES[name])} to download."
    )


# --- each held release is updated on its own chain ---


def test_a_delete_in_a_leaves_b_copy_of_the_same_path(tmp_path):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    b_before = _picture_of(stack, "b")
    _with_diffs(stack, tmp_path, "a", _deletes_in_a())

    outcomes, proposals = _update(stack, _index("a", "a", "b"))

    assert _summary(outcomes) == [("a", "updated", 1, None), ("b", "up-to-date", 0, None)]
    assert proposals == []
    # a's copy of shared.md and a's R1 entry are gone ...
    assert "a-p1" not in stack.qclient.points
    assert [e["release"] for e in stack.live.collections[fx.RELATIONSHIPS]["R1"]["provenance"]] == [
        "b"
    ]
    # ... while b's copy of the same path, and b's entry on the same edge, are untouched.
    assert stack.qclient.points["b-p1"]["payload"]["filename"] == "shared.md"
    assert _picture_of(stack, "b") == b_before
    assert stores.count_release(stack.qdrant, stack.arango, "a") == stores.ReleaseCounts(1, 3, 1)
    assert _held(stack)["a"].cursor == "a-d1"
    assert _held(stack)["a"].last_update == {"at": LATER, "outcome": "updated", "applied": 1}
    assert _held(stack)["b"].last_update == {"at": LATER, "outcome": "up-to-date", "applied": 0}


def test_an_edge_upsert_in_a_keeps_b_provenance(tmp_path):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    b_before = _picture_of(stack, "b")
    doc = {"predicate": "USES", "provenance": [fx.prov("a", "new.md", 0.3)]}
    upsert = records.edge_upsert("R1", fx.eid("E1"), fx.eid("E2"), "USES", doc)
    _with_diffs(
        stack,
        tmp_path,
        "a",
        fx.diff_records("a", "a-base", "a-d1", [records.in_release(upsert, "a")]),
    )

    outcomes, _ = _update(stack, _index("a", "a", "b"))

    assert _summary(outcomes)[0] == ("a", "updated", 1, None)
    r1 = stack.live.collections[fx.RELATIONSHIPS]["R1"]["provenance"]
    assert [e for e in r1 if e["release"] == "a"] == [fx.prov("a", "new.md", 0.3)]
    assert [e for e in r1 if e["release"] == "b"] == [fx.prov("b")]
    assert _picture_of(stack, "b") == b_before


def test_one_release_missing_asset_does_not_block_the_other(tmp_path):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    second = fx.diff_records("a", "a-d1", "a-d2", [records.edge_delete_in_release("a", "RA")])
    _with_diffs(stack, tmp_path, "a", _deletes_in_a(), second)
    del stack.feeds["a"].assets["a-d2.jsonl.zst"]  # published in the manifest, never uploaded
    _with_diffs(stack, tmp_path, "b", _b_diff())

    outcomes, proposals = _update(stack, _index("a", "a", "b"))

    # a is handled first, fails on its second diff, and b still gets its update.
    assert _summary(outcomes) == [
        ("a", "failed", 1, "FileNotFoundError"),
        ("b", "updated", 1, None),
    ]
    assert proposals == []
    held = _held(stack)
    assert held["a"].cursor == "a-d1"  # the first diff fully applied, the second never started
    assert "RA" in stack.live.collections[fx.RELATIONSHIPS]
    assert held["a"].last_update == {
        "at": LATER,
        "outcome": "failed",
        "applied": 1,
        "error_code": "FileNotFoundError",
        "message": str(outcomes[0].error),
    }
    assert "a-d2.jsonl.zst" in held["a"].last_update["message"]
    assert held["b"].cursor == "b-d1" and "b-p3" in stack.qclient.points
    assert held["b"].last_update == {"at": LATER, "outcome": "updated", "applied": 1}
    assert fx.CANARY not in state.state_path(stack.state_dir).read_text()
    assert not any(stack.work_dir.rglob("*.zst"))  # no download is left behind


# --- follow-current, pinned and the default ---


def test_new_current_is_added_and_the_old_one_is_proposed_for_drop_not_dropped(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    stack.set_feed(_c_feed(tmp_path))
    a_before = _picture_of(stack, "a")

    outcomes, proposals = _update(stack, _index("c", "c", "a", "b"))

    assert _summary(outcomes) == [
        ("a", "up-to-date", 0, None),
        ("b", "up-to-date", 0, None),
        ("c", "added", 0, None),
    ]
    assert proposals == [
        update_mod.Proposal("release-drop", "a", "Alpha is no longer the current release")
    ]
    held = _held(stack)
    assert sorted(held) == ["a", "b", "c"]
    assert held["c"].mode == "follow-current" and held["c"].cursor == "c-base"
    assert held["c"].last_update == {"at": LATER, "outcome": "added", "applied": 0}
    assert _picture_of(stack, "a") == a_before  # proposed, never dropped
    assert stores.count_release(stack.qdrant, stack.arango, "c") == stores.ReleaseCounts(2, 3, 2)
    offered = json.loads((stack.state_dir / "releases" / "offered.json").read_text())
    assert [(o["name"], o["held"]) for o in offered] == [("c", True), ("a", True), ("b", True)]
    assert (stack.state_dir / "newest_release").read_text() == "c\n"


def test_pinned_release_survives_a_change_of_current(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    stack.set_feed(_c_feed(tmp_path))
    b_before = _picture_of(stack, "b")

    for _ in range(2):  # the run that adds c, and the next one, which finds c held
        _, proposals = _update(stack, _index("c", "c", "a", "b"))

        assert "b" not in [p.release for p in proposals]
        assert _kinds(proposals) == [("release-drop", "a")]
        assert _held(stack)["b"].mode == "pinned"
        assert _picture_of(stack, "b") == b_before


def test_a_named_default_survives_an_update(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    st = state.load(stack.state_dir)
    st.default_release = "b"
    state.save(stack.state_dir, st)
    state.publish_search_defaults(stack.state_dir, st, stack.index)
    stack.set_feed(_c_feed(tmp_path))

    outcomes, _ = _update(stack, _index("c", "c", "a", "b"))

    assert ("c", "added", 0, None) in _summary(outcomes)
    assert state.load(stack.state_dir).default_release == "b"
    assert (stack.state_dir / "current_release").read_text() == "b\n"
    assert (stack.state_dir / "newest_release").read_text() == "c\n"


def test_a_release_no_longer_offered_is_kept_and_reported(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="follow-current")
    before = stack.docs()

    outcomes, proposals = _update(stack, _index("a", "a"))  # b is retired upstream

    assert _summary(outcomes) == [("a", "up-to-date", 0, None), ("b", "not-offered", 0, None)]
    assert proposals == []  # never a drop, nor anything else
    held = _held(stack)
    assert sorted(held) == ["a", "b"]
    assert held["b"].cursor == "b-base"
    assert held["b"].last_update == {"at": LATER, "outcome": "not-offered", "applied": 0}
    assert stack.docs() == before
    assert _requested(stack, "b") == []  # its feed is not even asked for
    offered = json.loads((stack.state_dir / "releases" / "offered.json").read_text())
    assert [o["name"] for o in offered] == ["a"]


def test_a_new_baseline_on_a_held_release_proposes_readd_and_applies_nothing(tmp_path):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    _with_diffs(stack, tmp_path, "a", _deletes_in_a())
    manifest = stack.feeds["a"].manifest
    manifest["baselines"][-1]["head_sha"] = "a-rebased"  # a refreshed baseline ...
    manifest["diffs"][0]["prev_sha"] = "a-rebased"  # ... with a diff after it
    before, calls = stack.docs(), list(stack.recorder.calls)

    outcomes, proposals = _update(stack, _index("a", "a", "b"))

    assert _summary(outcomes) == [("a", "needs-readd", 0, None), ("b", "up-to-date", 0, None)]
    assert proposals == [
        update_mod.Proposal(
            "release-readd",
            "a",
            "Alpha has a new baseline that this install's updates cannot reach: adding it "
            "again replaces its data, about 628 MB to download.",
        )
    ]
    assert stack.docs() == before
    assert _held(stack)["a"].cursor == "a-base"
    assert _held(stack)["a"].last_update == {"at": LATER, "outcome": "needs-readd", "applied": 0}
    assert [u.rsplit("/", 1)[1] for u in _requested(stack, "a")] == ["manifest.json"]
    assert stack.recorder.calls == [*calls, ("indexes",), ("lexical",)]  # no re-add started


def test_a_held_release_with_a_restoring_marker_proposes_readd_and_applies_nothing(tmp_path):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    _with_diffs(stack, tmp_path, "a", _deletes_in_a())
    _with_diffs(stack, tmp_path, "b", _b_diff())
    _mark(stack, "a")  # a re-add of a was killed part way
    a_before = _picture_of(stack, "a")

    outcomes, proposals = _update(stack, _index("a", "a", "b"))

    assert _summary(outcomes) == [("a", "needs-readd", 0, None), ("b", "updated", 1, None)]
    assert proposals == [
        update_mod.Proposal(
            "release-readd",
            "a",
            "Alpha's last add did not finish: adding it again replaces its data, about 628 MB "
            "to download.",
        )
    ]
    assert _picture_of(stack, "a") == a_before  # the diff was not walked onto it
    assert _held(stack)["a"].cursor == "a-base"
    assert _held(stack)["a"].last_update == {
        "at": LATER,
        "outcome": "needs-readd",
        "applied": 0,
        "incomplete": True,
        "message": "the last add or re-add of a did not finish; its data is incomplete until "
        "it is added again",
    }
    assert outcomes[0].incomplete is True and outcomes[1].incomplete is False
    assert _requested(stack, "a") == []  # nothing fetched for it, no surprise download
    assert state.restoring_path(stack.state_dir, "a").exists()  # left for the re-add


def test_a_new_current_on_an_install_that_follows_no_current_is_proposed_not_added(tmp_path):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    stack.set_feed(_c_feed(tmp_path))
    before = stack.docs()

    outcomes, proposals = _update(stack, _index("c", "c", "a", "b"))

    assert _summary(outcomes) == [("a", "up-to-date", 0, None), ("b", "up-to-date", 0, None)]
    assert proposals == [
        update_mod.Proposal(
            "release-add",
            "c",
            "Gamma (current) is available and this install doesn't hold it: about 1.7 GB to "
            "download.",
        )
    ]
    assert sorted(_held(stack)) == ["a", "b"]
    assert _requested(stack, "c") == []  # no download the user did not opt into
    assert stack.docs() == before
    offered = json.loads((stack.state_dir / "releases" / "offered.json").read_text())
    assert [(o["name"], o["held"]) for o in offered] == [("c", False), ("a", True), ("b", True)]


def test_every_offered_release_not_held_is_proposed_once_per_run(tmp_path):
    stack = _stack(tmp_path, a="follow-current")

    _, proposals = _update(stack, _index("a", "a"))
    assert proposals == []

    for _ in range(2):  # b and c are newly listed, older releases; each run proposes each once
        _, proposals = _update(stack, _index("a", "a", "b", "c"))
        assert proposals == [
            update_mod.Proposal("release-add", "b", _add_why("b")),
            update_mod.Proposal("release-add", "c", _add_why("c")),
        ]
    assert sorted(_held(stack)) == ["a"]


def test_the_new_current_is_added_once_and_never_also_proposed(tmp_path):
    stack = _stack(tmp_path, a="follow-current")
    stack.set_feed(_c_feed(tmp_path))

    outcomes, proposals = _update(stack, _index("c", "c", "a", "b"))

    assert _summary(outcomes)[-1] == ("c", "added", 0, None)
    assert _kinds(proposals) == [("release-drop", "a"), ("release-add", "b")]


@pytest.mark.parametrize("missing", ["manifest", "diff"])
def test_a_failed_add_of_the_new_current_proposes_no_drop(tmp_path, missing):
    stack = _stack(tmp_path, a="follow-current")
    if missing == "diff":  # the add records c, then its diff cannot be downloaded
        c_diff = fx.diff_records("c", "c-base", "c-d1", [records.edge_delete_in_release("c", "RC")])
        stack.set_feed(_c_feed(tmp_path, diffs=[c_diff]))
        del stack.feeds["c"].assets["c-d1.jsonl.zst"]
    # with missing == "manifest", c's feed is not published at all

    outcomes, proposals = _update(stack, _index("c", "c", "a"))

    assert _summary(outcomes) == [
        ("a", "up-to-date", 0, None),
        ("c", "failed", 0, "FileNotFoundError"),
    ]
    assert proposals == []  # no drop of a while c is missing, and c is not proposed twice
    held = _held(stack)
    assert held["a"].mode == "follow-current"
    assert not [p for p in stack.work_dir.rglob("*") if p.is_file()]  # no download left behind
    if missing == "diff":  # c is recorded, so its failure is recorded too
        assert held["c"].last_update["outcome"] == "failed"
        assert held["c"].last_update["error_code"] == "FileNotFoundError"
    else:
        assert sorted(held) == ["a"]


def test_a_state_holding_no_release_proposes_every_offered_one_and_publishes_nothing(tmp_path):
    stack = fx.Stack(tmp_path)
    state.save(stack.state_dir, state.ReleaseState())  # e.g. a migrate whose first add failed
    before = stack.snapshot()

    outcomes, proposals = _update(stack, _index("a", "a", "b"))

    assert outcomes == []
    assert _kinds(proposals) == [("release-add", "a"), ("release-add", "b")]
    assert stack.snapshot() == before  # no default to publish while nothing is held
    assert stack.recorder.calls == []  # and no index to ensure


# --- final review: the indexes heal on every update, and so does the lexical lane (R50, R54, R61)


def _text_diff(release, prev, head, n):
    """A diff for ``release``: one new point whose text is only in ``_node_content``."""
    payload = {
        "filename": f"{release}-{n}.md",
        "release": release,
        "_node_content": json.dumps({"text": f"{release} chunk {n}"}),
    }
    point = records.point_upsert(f"{release}-p{n}", [0.1 * n, 0.2, 0.3, 0.4], payload)
    return fx.diff_records(release, prev, head, [records.in_release(point, release)])


def test_an_update_ensures_the_payload_indexes_and_fills_chunk_text_on_every_run(tmp_path):
    stack = _stack(tmp_path, a="pinned", b="pinned")

    start = len(stack.recorder.calls)
    outcomes, _ = _update(stack, _index("a", "a", "b"))
    assert _summary(outcomes) == [("a", "up-to-date", 0, None), ("b", "up-to-date", 0, None)]
    assert stack.recorder.calls[start:] == [("indexes",), ("lexical",)]  # nothing to fill (R61)

    _with_diffs(stack, tmp_path, "a", _text_diff("a", "a-base", "a-d1", 3))
    start = len(stack.recorder.calls)
    outcomes, _ = _update(stack, _index("a", "a", "b"))

    assert _summary(outcomes)[0] == ("a", "updated", 1, None)
    assert stack.recorder.calls[start:] == [("indexes",), ("lexical",)]  # once, at the end
    assert stack.qclient.points["a-p3"]["payload"]["chunk_text"] == "a chunk 3"
    assert "chunk_text" in stack.qclient.payload_schema


def test_an_update_that_adds_the_new_current_fills_chunk_text_for_it(tmp_path):
    stack = _stack(tmp_path, a="follow-current")
    stack.set_feed(_c_feed(tmp_path))

    _update(stack, _index("c", "c", "a"))

    c_points = _release_points(stack, "c")
    assert c_points and all(p["payload"].get("chunk_text") for p in c_points.values())


def test_a_diff_that_fails_part_way_still_fills_chunk_text_for_what_it_applied(tmp_path):
    stack = _stack(tmp_path, a="pinned")
    first = _text_diff("a", "a-base", "a-d1", 3)
    second = _text_diff("a", "a-d1", "a-d2", 4)
    _with_diffs(stack, tmp_path, "a", first, second)
    del stack.feeds["a"].assets["a-d2.jsonl.zst"]

    start = len(stack.recorder.calls)
    outcomes, _ = _update(stack, _index("a", "a"))

    assert _summary(outcomes) == [("a", "failed", 1, "FileNotFoundError")]
    assert stack.recorder.calls[start:] == [("indexes",), ("lexical",)]
    assert stack.qclient.points["a-p3"]["payload"]["chunk_text"] == "a chunk 3"


# --- review fixes: complete before a drop, both choices, the named default, incomplete data ---


class Killed(RuntimeError):
    """Stands in for the process dying part way through a diff."""


def _c_with_a_diff(tmp_path):
    c_diff = fx.diff_records("c", "c-base", "c-d1", [records.edge_delete_in_release("c", "RC")])
    return _c_feed(tmp_path, diffs=[c_diff])


def test_a_diff_failure_in_the_new_currents_add_resumes_next_run_and_only_then_drops(tmp_path):
    stack = _stack(tmp_path, a="follow-current")
    stack.set_feed(_c_with_a_diff(tmp_path))
    diff = stack.feeds["c"].assets.pop("c-d1.jsonl.zst")  # not uploaded yet tonight

    outcomes, proposals = _update(stack, _index("c", "c", "a"))

    assert _summary(outcomes) == [
        ("a", "up-to-date", 0, None),
        ("c", "failed", 0, "FileNotFoundError"),
    ]
    assert proposals == []  # c is not complete, so a is not offered for drop yet
    held = _held(stack)
    assert held["c"].cursor == "c-base"  # c is whole at its baseline ...
    assert not state.restoring_path(stack.state_dir, "c").exists()  # ... and not an unfinished add

    stack.feeds["c"].assets["c-d1.jsonl.zst"] = diff  # the next night the diff is there
    outcomes, proposals = _update(stack, _index("c", "c", "a"))

    assert _summary(outcomes) == [("c", "updated", 1, None), ("a", "up-to-date", 0, None)]
    assert _held(stack)["c"].cursor == "c-d1"
    assert "RC" not in stack.live.collections[fx.RELATIONSHIPS]
    # The chain resumed from the cursor: only the manifest and the one diff were fetched.
    assert [u.rsplit("/", 1)[1] for u in _requested(stack, "c")] == [
        "manifest.json",
        "c-d1.jsonl.zst",
    ]
    assert proposals == [
        update_mod.Proposal("release-drop", "a", "Alpha is no longer the current release")
    ]


def test_an_add_killed_during_its_chain_leaves_the_release_held_and_the_next_update_resumes(
    tmp_path, monkeypatch
):
    stack = fx.Stack(tmp_path)
    second = fx.diff_records("a", "a-d1", "a-d2", [records.edge_delete_in_release("a", "RA")])
    stack.set_feed(fx.build_feed("a", tmp_path / "d", diffs=[_deletes_in_a(), second]))
    real = chain_mod.apply_release_diff
    calls = []

    def dies_on_the_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise Killed("killed in a diff")
        return real(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(chain_mod, "apply_release_diff", dies_on_the_second)
        with pytest.raises(Killed):
            stack.add("a", mode="follow-current")

    held = _held(stack)
    assert held["a"].cursor == "a-d1"  # the baseline and the first diff are in
    assert "RA" in stack.live.collections[fx.RELATIONSHIPS]  # the second diff is not
    assert not state.restoring_path(stack.state_dir, "a").exists()
    assert not (stack.work_dir / "add-a").exists()  # its downloads went with it

    outcomes, proposals = _update(stack, _index("a", "a"))

    assert _summary(outcomes) == [("a", "updated", 1, None)]
    assert proposals == []
    assert _held(stack)["a"].cursor == "a-d2"
    assert "RA" not in stack.live.collections[fx.RELATIONSHIPS]


@pytest.mark.parametrize("left", ["marker", "not-held"])
def test_no_drop_unless_the_current_is_held_without_a_marker_whatever_the_add_reports(
    tmp_path, left
):
    """The update checks the current release itself, not only what the add says it did."""
    stack = _stack(tmp_path, a="follow-current")

    def add(entry, **kwargs):
        if left == "marker":  # recorded, but its add's marker is still there
            st = state.load(stack.state_dir)
            st.held["c"] = state.HeldRelease("c", "follow-current", cursor="c-base")
            state.save(stack.state_dir, st)
            _mark(stack, "c")
        return add_mod.AddResult("c", "feed-c", "c-base", stores.ReleaseCounts(2, 3, 2), 0, False)

    outcomes, proposals = update_mod.update_releases(
        index_loader=lambda: _index("c", "c", "a"),
        client_for=lambda entry: None,
        endpoints=fx.ENDPOINTS,
        qdrant=stack.qdrant,
        arango=stack.arango,
        state_dir=stack.state_dir,
        work_dir=stack.work_dir,
        now=lambda: LATER,
        add=add,
        ops=stack.recorder.ops(),
    )

    assert _summary(outcomes)[-1] == ("c", "added", 0, None)
    assert [p for p in proposals if p.kind == "release-drop"] == []


def test_a_follow_current_release_with_a_new_baseline_gets_the_drop_then_the_readd(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    stack.set_feed(_c_feed(tmp_path))
    _update(stack, _index("c", "c", "a", "b"))  # c is added and complete
    _with_diffs(stack, tmp_path, "a", _deletes_in_a())
    manifest = stack.feeds["a"].manifest
    manifest["baselines"][-1]["head_sha"] = "a-rebased"
    manifest["diffs"][0]["prev_sha"] = "a-rebased"

    outcomes, proposals = _update(stack, _index("c", "c", "a", "b"))

    assert ("a", "needs-readd", 0, None) in _summary(outcomes)
    assert proposals == [  # the two choices for a, the drop first
        update_mod.Proposal("release-drop", "a", "Alpha is no longer the current release"),
        update_mod.Proposal(
            "release-readd",
            "a",
            "Alpha has a new baseline that this install's updates cannot reach: adding it "
            "again replaces its data, about 628 MB to download. It is no longer the current "
            "release, so dropping it is the other choice.",
        ),
    ]


def test_a_named_default_is_never_proposed_for_drop(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="follow-current")
    st = state.load(stack.state_dir)
    st.default_release = "a"
    state.save(stack.state_dir, st)
    stack.set_feed(_c_feed(tmp_path))

    outcomes, proposals = _update(stack, _index("c", "c", "a", "b"))

    assert ("c", "added", 0, None) in _summary(outcomes)
    assert proposals == [
        update_mod.Proposal("release-drop", "b", "Beta is no longer the current release")
    ]
    assert (stack.state_dir / "current_release").read_text() == "a\n"


def test_a_retired_release_whose_add_did_not_finish_is_reported_incomplete_and_never_raises(
    tmp_path,
):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    _mark(stack, "b")  # a re-add of b was killed part way, and then b was retired upstream
    b_before = _picture_of(stack, "b")
    incomplete = {
        "at": LATER,
        "outcome": "not-offered",
        "applied": 0,
        "incomplete": True,
        "message": "the last add or re-add of b did not finish and this release is no longer "
        "offered; its data is incomplete",
    }

    outcomes, proposals = _update(stack, _index("a", "a"))

    assert _summary(outcomes) == [("a", "up-to-date", 0, None), ("b", "not-offered", 0, None)]
    assert outcomes[1].incomplete is True and outcomes[0].incomplete is False
    assert proposals == []  # the index cannot serve a re-add, and nothing is dropped
    assert _held(stack)["b"].last_update == incomplete
    assert state.restoring_path(stack.state_dir, "b").exists()
    assert _picture_of(stack, "b") == b_before

    _with_diffs(stack, tmp_path, "a", _deletes_in_a())  # a later run is not held up by b
    outcomes, proposals = _update(stack, _index("a", "a"))
    assert _summary(outcomes) == [("a", "updated", 1, None), ("b", "not-offered", 0, None)]
    assert _held(stack)["b"].last_update == incomplete

    outcomes, proposals = _update(stack, _index("a", "a", "b"))  # offered again: re-add it
    assert _summary(outcomes)[1] == ("b", "needs-readd", 0, None)
    assert _kinds(proposals) == [("release-readd", "b")]


def test_a_retired_release_whose_drop_did_not_finish_says_so(tmp_path):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    marker = state.restoring_path(stack.state_dir, "b")
    marker.write_text(json.dumps({"op": "drop", "release": "b", "started_at": fx.NOW}) + "\n")

    outcomes, proposals = _update(stack, _index("a", "a"))

    assert outcomes[1].incomplete is True and proposals == []
    assert _held(stack)["b"].last_update["message"] == (
        "the last drop of b did not finish and this release is no longer offered; its data is "
        "incomplete until it is dropped again"
    )


# --- what the update refuses, and what it never writes ---


def test_update_on_a_legacy_install_is_refused_and_writes_nothing(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.live.db_exists = True
    stack.live.collections[fx.ENTITIES] = {"E1": {"_key": "E1", "name": "E1"}}
    stack.live.collections[fx.RELATIONSHIPS] = {}
    stack.qclient.exists = True
    stack.qclient.points["legacy"] = {"vector": [0.0] * 4, "payload": {"filename": "x.md"}}
    before = stack.snapshot()
    loaded = []

    with pytest.raises(errors.LegacyInstall):
        _update(stack, stack.index, loader=lambda: loaded.append(1) or stack.index)

    assert stack.snapshot() == before
    assert loaded == []


def test_update_names_an_unfinished_first_add_instead_of_a_legacy_install(tmp_path, monkeypatch):
    stack = fx.Stack(tmp_path)
    _leave_unfinished(stack, "a", monkeypatch)  # a's data in both stores, its marker, no state
    assert state.load(stack.state_dir) is None
    before = stack.snapshot()

    with pytest.raises(errors.UnfinishedAdd) as err:
        _update(stack, stack.index)

    assert err.value.release == "a"
    assert stack.snapshot() == before


def test_update_on_an_empty_install_without_state_does_nothing(tmp_path):
    stack = fx.Stack(tmp_path)
    before = stack.snapshot()
    loaded = []

    result = _update(stack, stack.index, loader=lambda: loaded.append(1) or stack.index)

    assert result == ([], [])
    assert stack.snapshot() == before
    assert loaded == []


def test_an_index_failure_propagates_and_writes_nothing(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    before = stack.snapshot()

    def broken():
        raise ManifestError("release index must list its releases")

    with pytest.raises(ManifestError, match="must list"):
        _update(stack, stack.index, loader=broken)

    assert stack.snapshot() == before  # no last_update, no published default


def test_an_update_reports_a_new_current_it_has_no_disk_for(tmp_path):
    stack = _stack(tmp_path, a="follow-current")
    stack.set_feed(_c_feed(tmp_path))
    stack.recorder.free = 1
    before, start = stack.docs(), len(stack.recorder.calls)

    outcomes, proposals = _update(stack, _index("c", "c", "a"))

    assert _summary(outcomes)[-1] == ("c", "failed", 0, "NotEnoughDisk")
    assert "it needs about" in str(outcomes[-1].error)
    assert "c" not in _held(stack)  # nothing of c was written: no marker, no state
    assert not state.restoring_path(stack.state_dir, "c").exists()
    assert stack.docs() == before
    assert stack.recorder.calls[start:] == [("indexes",), ("lexical",)]  # nothing downloaded
    assert [p.kind for p in proposals if p.release == "a"] == []  # c is not whole: no drop


def test_a_state_file_that_vanishes_during_an_update_is_a_state_error(tmp_path, monkeypatch):
    stack = _stack(tmp_path, a="pinned")
    real_record = update_mod._record

    def record_then_vanish(state_dir, outcome, now):
        real_record(state_dir, outcome, now)
        state.state_path(state_dir).unlink()

    monkeypatch.setattr(update_mod, "_record", record_then_vanish)

    with pytest.raises(errors.ReleaseStateError, match="disappeared"):
        _update(stack, _index("a", "a"))


def test_the_real_update_wires_the_index_ops_to_its_endpoints(tmp_path, monkeypatch):
    stack = _stack(tmp_path, a="pinned")
    seen = []
    monkeypatch.setattr(
        stores, "ensure_payload_indexes", lambda endpoints: seen.append(("indexes", endpoints))
    )
    monkeypatch.setattr(
        stores, "ensure_lexical_index", lambda endpoints: seen.append(("lexical", endpoints))
    )
    _with_diffs(stack, tmp_path, "a", _text_diff("a", "a-base", "a-d1", 3))
    fetcher = stack.fetcher()

    update_mod.update_releases(
        index_loader=lambda: _index("a", "a"),
        client_for=lambda entry: feed_client(fetcher, fx.REPO, entry),
        endpoints=fx.ENDPOINTS,
        qdrant=stack.qdrant,
        arango=stack.arango,
        state_dir=stack.state_dir,
        work_dir=stack.work_dir,
        now=lambda: LATER,
    )

    assert seen == [("indexes", fx.ENDPOINTS), ("lexical", fx.ENDPOINTS)]


def test_update_refuses_while_another_change_holds_the_lock(tmp_path):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    _with_diffs(stack, tmp_path, "a", _deletes_in_a())
    before = stack.snapshot()

    with fx.lock_held_by_another_process(stack.state_dir):
        with pytest.raises(errors.InstallBusy):
            _update(stack, _index("a", "a", "b"))

    assert stack.snapshot() == before
    outcomes, _ = _update(stack, _index("a", "a", "b"))  # and it runs once the holder is gone
    assert _summary(outcomes)[0] == ("a", "updated", 1, None)


# --- PR 190's final review, carried over: the lexical lane every run (R61), index failures are
# warnings (R62), and partial data of a release not held (R63) ---

WARNINGS = INDEX_WARNINGS  # an update says what an add says


def _broken_index_op():
    raise lexical_index.LexicalIndexError("release index create failed: 503")


def test_an_update_that_changes_nothing_finishes_a_fill_an_earlier_run_left_unfinished(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.recorder.ensure_lexical_index = _broken_index_op
    added = stack.add("a")  # a is held and whole; its fill failed
    assert added.warnings == [WARNINGS["ensure_lexical_index"]]
    del stack.recorder.ensure_lexical_index  # Qdrant answers again
    assert not any("chunk_text" in p["payload"] for p in stack.qclient.points.values())

    start = len(stack.recorder.calls)
    outcomes, _ = _update(stack, _index("a", "a"))

    assert _summary(outcomes) == [("a", "up-to-date", 0, None)]
    assert stack.recorder.calls[start:] == [("indexes",), ("lexical",)]
    assert _chunk_texts(stack) == {"a-p1": "a chunk 1", "a-p2": "a chunk 2"}
    assert "chunk_text" in stack.qclient.payload_schema


def _chunk_texts(stack):
    return {pid: p["payload"].get("chunk_text") for pid, p in stack.qclient.points.items()}


@pytest.mark.parametrize("op", list(WARNINGS))
def test_an_index_op_that_fails_is_a_warning_and_every_diff_and_proposal_still_lands(tmp_path, op):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    _with_diffs(stack, tmp_path, "a", _deletes_in_a())
    _with_diffs(stack, tmp_path, "b", _b_diff())
    setattr(stack.recorder, op, _broken_index_op)

    run = _update(stack, _index("a", "a", "b", "c"))

    outcomes, proposals = run
    assert _summary(outcomes) == [("a", "updated", 1, None), ("b", "updated", 1, None)]
    assert {name: held.cursor for name, held in _held(stack).items()} == {"a": "a-d1", "b": "b-d1"}
    assert proposals == [update_mod.Proposal("release-add", "c", _add_why("c"))]
    assert run.outcomes == outcomes and run.proposals == proposals
    assert run.warnings == [WARNINGS[op]]
    assert all(h.last_update["outcome"] == "updated" for h in _held(stack).values())
    assert (stack.state_dir / "current_release").read_text() == "a\n"


@pytest.mark.parametrize("op", list(WARNINGS))
def test_an_index_op_that_fails_with_something_other_than_an_index_error_still_raises(tmp_path, op):
    """Only an index failure (LexicalIndexError, which wraps every store error) is a warning;
    anything else is a fault in the step itself and must not pass as a slow search."""
    stack = _stack(tmp_path, a="pinned")

    def faulty():
        raise TypeError("a fault in the step")

    setattr(stack.recorder, op, faulty)
    with pytest.raises(TypeError, match="a fault in the step"):
        _update(stack, _index("a", "a"))


def test_an_update_whose_index_ops_succeed_has_no_warnings(tmp_path):
    stack = _stack(tmp_path, a="pinned")

    run = _update(stack, _index("a", "a"))

    assert run.warnings == []
    assert run == ([update_mod.ReleaseOutcome("a", "up-to-date")], [])


def test_a_release_not_held_whose_change_did_not_finish_is_proposed_with_a_note(
    tmp_path, monkeypatch
):
    stack = _stack(tmp_path, a="pinned")
    _leave_unfinished(stack, "b", monkeypatch)  # an add of b was killed: part of b is stored
    assert "b" not in _held(stack) and state.restoring_path(stack.state_dir, "b").exists()

    _, proposals = _update(stack, _index("a", "a", "b", "c"))

    assert proposals == [
        update_mod.Proposal(
            "release-add",
            "b",
            "Beta (updated) is available and this install doesn't hold it, but a change to it "
            "that did not finish may have left some of its data in the stores; adding it clears "
            "that first: about 609 MB to download.",
        ),
        update_mod.Proposal("release-add", "c", _add_why("c")),  # no marker: the usual words
    ]


# --- task 8b fix round: a drop marker is not partial data (R67); index warnings on add (R68) ---


def test_a_drop_whose_publish_failed_after_its_save_gets_the_plain_add_proposal(
    tmp_path, monkeypatch
):
    """A drop saves the state only after its checks found the release gone from both stores, so
    the marker such a drop leaves (here its publish failed) never means data is left (R67).
    """
    stack = _stack(tmp_path, a="pinned", b="pinned")
    index = _index("a", "a", "b", "c")

    def unwritable(*args, **kwargs):
        raise OSError("the state folder is read-only")

    with monkeypatch.context() as m:
        m.setattr(state, "publish_search_defaults", unwritable)
        with pytest.raises(OSError, match="read-only"):
            drop_mod.drop_release(
                "b",
                state_dir=stack.state_dir,
                qdrant=stack.qdrant,
                arango=stack.arango,
                now=lambda: LATER,
                index=index,
            )
    assert "b" not in _held(stack)  # saved without b
    assert state.restoring_op(stack.state_dir, "b") == "drop"  # and its marker stayed
    assert stores.count_release(stack.qdrant, stack.arango, "b") == stores.ReleaseCounts(0, 0, 0)
    assert state.partial_releases_not_held(stack.state_dir, state.load(stack.state_dir)) == []

    _, proposals = _update(stack, index)

    assert proposals == [
        update_mod.Proposal("release-add", "b", _add_why("b")),  # the usual words: nothing left
        update_mod.Proposal("release-add", "c", _add_why("c")),
    ]


@pytest.mark.parametrize("op", list(WARNINGS))
def test_a_new_currents_index_failure_is_a_warning_and_the_old_current_is_still_proposed_for_drop(
    tmp_path, op
):
    """The new current release is held, whole and published once its baseline is saved; an
    index step that then fails only affects speed, so it is "added" and the drop is offered.
    """
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    stack.set_feed(_c_feed(tmp_path))
    add_ops = dataclasses.replace(stack.recorder.ops(), **{op: _broken_index_op})

    run = _update(stack, _index("c", "c", "a", "b"), add_ops=add_ops)  # only the add's op fails

    assert _summary(run.outcomes) == [
        ("a", "up-to-date", 0, None),
        ("b", "up-to-date", 0, None),
        ("c", "added", 0, None),
    ]
    assert run.proposals == [
        update_mod.Proposal("release-drop", "a", "Alpha is no longer the current release")
    ]
    assert run.warnings == [WARNINGS[op]]  # the add's warning, carried onto the run
    held = _held(stack)
    assert held["c"].last_update == {"at": LATER, "outcome": "added", "applied": 0}
    assert stores.count_release(stack.qdrant, stack.arango, "c") == stores.ReleaseCounts(2, 3, 2)
    assert (stack.state_dir / "newest_release").read_text() == "c\n"


# --- a release whose data is gone from the stores (#266) ---


def _lose_points(stack, *releases):
    for release in releases:
        for key in _release_points(stack, release):
            del stack.qclient.points[key]


def _lose_the_collection(stack):
    stack.qclient.points.clear()
    stack.qclient.exists = False


def _lose_the_graph(stack):
    for docs in stack.live.collections.values():
        docs.clear()


def _lose_the_database(stack):
    stack.live.collections.clear()
    stack.live.db_exists = False


def _baselines(stack):
    """The releases whose baseline the last update downloaded, in order."""
    names = [u.rsplit("/", 1)[1] for u in stack.last_fetcher.requested]
    return list(dict.fromkeys(n.split(".")[0][5:] for n in names if n.startswith("feed-")))


def test_an_emptied_release_is_filled_again_and_the_other_one_left_alone(tmp_path):
    """The issue's trap: two are held and one is gone, so neither store's total is zero."""
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    whole, b_before = stack.tagging(), _picture_of(stack, "b")
    _lose_points(stack, "a")
    assert stack.qdrant.point_count() and stack.arango.entity_count()

    outcomes, proposals = _update(stack, _index("a", "a", "b"), refill=True)

    assert _summary(outcomes) == [("a", "refilled", 0, None), ("b", "up-to-date", 0, None)]
    assert proposals == []
    assert stack.tagging() == whole and _picture_of(stack, "b") == b_before
    assert _baselines(stack) == ["a"]
    held = _held(stack)
    assert held["a"].mode == "follow-current" and held["a"].cursor == "a-base"
    assert held["a"].last_update == {"at": LATER, "outcome": "refilled", "applied": 0}
    assert not state.restoring_path(stack.state_dir, "a").exists()


@pytest.mark.parametrize(
    "lose", [_lose_the_collection, _lose_the_graph, _lose_the_database], ids=lambda f: f.__name__
)
def test_a_store_that_lost_everything_is_filled_with_every_release_once(tmp_path, lose):
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    whole = stack.tagging()
    lose(stack)

    run = _update(stack, _index("a", "a", "b"), refill=True)

    assert _summary(run.outcomes) == [("a", "refilled", 0, None), ("b", "refilled", 0, None)]
    assert stack.tagging() == whole and run.proposals == [] and run.warnings == []

    again = _update(stack, _index("a", "a", "b"), refill=True)
    assert _summary(again.outcomes) == [("a", "up-to-date", 0, None), ("b", "up-to-date", 0, None)]
    assert _baselines(stack) == []


def test_filling_a_lost_collection_leaves_no_warning_of_the_index_it_had_not_got(tmp_path):
    """The run's own index step comes first and fails with no collection; the add's doesn't."""
    stack = _stack(tmp_path, a="pinned")
    _lose_the_collection(stack)
    real = stack.recorder.ensure_payload_indexes

    def ensure():
        if not stack.qclient.exists:
            raise lexical_index.LexicalIndexError("collection not found")
        return real()

    ops = dataclasses.replace(stack.recorder.ops(), ensure_payload_indexes=ensure)
    run = _update(stack, _index("a", "a"), refill=True, add_ops=ops, ops=ops)

    assert _summary(run.outcomes) == [("a", "refilled", 0, None)] and run.warnings == []


def test_an_emptied_release_that_is_behind_is_filled_not_diffed(tmp_path):
    """A diff on nothing would leave a few records, and the release would no longer look empty."""
    stack = _stack(tmp_path, a="pinned", b="pinned")
    _with_diffs(stack, tmp_path, "b", _b_diff())
    _lose_points(stack, "b")

    outcomes, _ = _update(stack, _index("a", "a", "b"), refill=True)

    assert _summary(outcomes)[1] == ("b", "refilled", 1, None)
    assert set(_release_points(stack, "b")) == {"b-p1", "b-p2", "b-p3"}
    assert _baselines(stack) == ["b"]
    assert _held(stack)["b"].cursor == "b-d1"


def test_an_unattended_update_says_what_is_gone_and_downloads_nothing_of_it(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    _with_diffs(stack, tmp_path, "a", _deletes_in_a())
    _lose_points(stack, "a")
    before = stack.docs()

    for _night in range(2):
        outcomes, proposals = _update(stack, _index("a", "a", "b"))

        assert _summary(outcomes) == [
            ("a", "failed", 0, "ReleaseEmptied"),
            ("b", "up-to-date", 0, None),
        ]
        assert outcomes[0].emptied and not outcomes[1].emptied
        assert _kinds(proposals) == [("release-readd", "a")]
        assert "gone from the stores" in proposals[0].why
        assert human_size(SIZES["a"]) in proposals[0].why
        assert stack.docs() == before and _requested(stack, "a") == []
    held = _held(stack)["a"]
    assert held.cursor == "a-base"
    assert (held.last_update["outcome"], held.last_update["repeats"]) == ("failed", 2)
    assert held.last_update["error_code"] == "ReleaseEmptied"


def _starting(stack, monkeypatch, which):
    """Make one store answer nothing, as while it starts."""
    if which == "arango":
        stack.live.server_error = (503, "service unavailable", 503)
        return

    def refuse(*_a, **_k):
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(stack.qclient, "collection_exists", refuse)


@pytest.mark.parametrize("which", ["qdrant", "arango"])
def test_a_store_that_is_still_starting_is_never_taken_for_empty(tmp_path, monkeypatch, which):
    """Also when the other store answers and holds nothing: nobody knows what is missing."""
    stack = _stack(tmp_path, a="pinned", b="pinned")
    if which == "arango":
        _lose_points(stack, "a")
    else:
        _lose_the_graph(stack)
    before = stack.snapshot()[:-1]
    _starting(stack, monkeypatch, which)

    outcomes, proposals = _update(stack, _index("a", "a", "b"), refill=True)

    assert _summary(outcomes) == [("a", "up-to-date", 0, None), ("b", "up-to-date", 0, None)]
    assert proposals == [] and _baselines(stack) == []
    assert stack.snapshot()[:-1] == before
    assert not state.restoring_path(stack.state_dir, "a").exists()


def test_no_diff_is_applied_to_a_release_nobody_could_ask_about(tmp_path, monkeypatch):
    stack = _stack(tmp_path, a="pinned")
    _with_diffs(stack, tmp_path, "a", _deletes_in_a())
    _starting(stack, monkeypatch, "qdrant")

    outcomes, proposals = _update(stack, _index("a", "a"), refill=True)

    assert _summary(outcomes) == [("a", "failed", 0, "ConnectionRefusedError")]
    assert not outcomes[0].emptied and proposals == []
    assert not [u for u in _requested(stack, "a") if u.endswith(".zst")]


@pytest.mark.parametrize("why", ["disk", "download"])
def test_a_fill_that_fails_leaves_things_as_they_were_and_the_next_run_tries_again(tmp_path, why):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    whole = stack.tagging()
    _lose_points(stack, "a")
    before = stack.docs()
    assets = dict(stack.feeds["a"].assets)
    if why == "disk":
        stack.recorder.free = 1
    else:
        stack.feeds["a"].assets.clear()

    outcomes, proposals = _update(stack, _index("a", "a", "b"), refill=True)

    error = {"disk": "NotEnoughDisk", "download": "FileNotFoundError"}[why]
    assert _summary(outcomes) == [("a", "failed", 0, error), ("b", "up-to-date", 0, None)]
    assert outcomes[0].emptied and proposals == [] and stack.docs() == before
    assert not state.restoring_path(stack.state_dir, "a").exists()
    assert _held(stack)["a"].last_update["error_code"] == error

    stack.recorder.free = 10**15
    stack.feeds["a"].assets.update(assets)
    outcomes, _ = _update(stack, _index("a", "a", "b"), refill=True)
    assert _summary(outcomes)[0] == ("a", "refilled", 0, None) and stack.tagging() == whole


def test_a_fill_whose_last_update_fails_brought_the_data_back(tmp_path):
    """The baseline is in: only the diff is missing, and the next run goes on from there."""
    stack = _stack(tmp_path, a="pinned")
    _with_diffs(stack, tmp_path, "a", _deletes_in_a())
    asset = stack.feeds["a"].assets.pop("a-d1.jsonl.zst")
    _lose_points(stack, "a")

    outcomes, _ = _update(stack, _index("a", "a"), refill=True)

    assert _summary(outcomes) == [("a", "failed", 0, "FileNotFoundError")]
    assert not outcomes[0].emptied
    stack.feeds["a"].assets["a-d1.jsonl.zst"] = asset
    outcomes, _ = _update(stack, _index("a", "a"), refill=True)
    assert _summary(outcomes) == [("a", "updated", 1, None)] and _baselines(stack) == []


def test_a_fill_that_stops_while_it_writes_is_tried_again_by_the_next_run_that_may(tmp_path):
    stack = _stack(tmp_path, a="pinned")
    whole = stack.tagging()
    _lose_points(stack, "a")

    def stop(method):
        if method == "upsert_points":
            raise ConnectionResetError("the store went away")

    good, stack.qdrant = stack.qdrant, fx.GuardedWriter(stack.qdrant, stop)
    outcomes, _ = _update(stack, _index("a", "a"), refill=True)
    assert _summary(outcomes) == [("a", "failed", 0, "ConnectionResetError")]
    assert outcomes[0].incomplete and not outcomes[0].emptied  # some of it may be there now
    assert state.restoring_path(stack.state_dir, "a").exists()
    outcomes, _ = _update(stack, _index("a", "a"), refill=True)
    last = _held(stack)["a"].last_update
    assert last["incomplete"] is True and last["error_code"] == "ConnectionResetError"
    assert last["repeats"] == 2 and last["message"] == "the store went away"

    stack.qdrant = good
    outcomes, proposals = _update(stack, _index("a", "a"))
    assert _summary(outcomes) == [("a", "needs-readd", 0, None)] and outcomes[0].incomplete
    assert _kinds(proposals) == [("release-readd", "a")] and _baselines(stack) == []
    outcomes, proposals = _update(stack, _index("a", "a"), refill=True)
    assert _summary(outcomes) == [("a", "refilled", 0, None)] and proposals == []
    assert stack.tagging() == whole
    assert not state.restoring_path(stack.state_dir, "a").exists()


@pytest.mark.parametrize("refill", [True, False])
@pytest.mark.parametrize("only", [True, False])
def test_an_emptied_release_nobody_offers_any_more_cant_be_filled(tmp_path, refill, only):
    stack = _stack(tmp_path, b="pinned") if only else _stack(tmp_path, a="pinned", b="pinned")
    _lose_points(stack, "b")

    outcomes, proposals = _update(stack, _index("a", "a"), refill=refill)

    gone = outcomes[-1]
    assert _summary([gone]) == [("b", "failed", 0, "ReleaseEmptied")]
    assert (gone.error.offered, gone.error.only, gone.emptied) == (False, only, True)
    assert _kinds(proposals) == ([("release-add", "a")] if only else [])
    assert sorted(_held(stack)) == (["b"] if only else ["a", "b"])


def test_an_emptied_retired_release_is_not_the_only_one_once_the_new_current_is_added(tmp_path):
    stack = _stack(tmp_path, b="follow-current")
    _lose_points(stack, "b")

    outcomes, _ = _update(stack, _index("a", "a"))

    assert _summary(outcomes) == [("b", "failed", 0, "ReleaseEmptied"), ("a", "added", 0, None)]
    assert not outcomes[0].error.only


def _mark_drop(stack, release):
    _mark(stack, release)
    path = state.restoring_path(stack.state_dir, release)
    path.write_text(json.dumps({**json.loads(path.read_text()), "op": "drop"}))


@pytest.mark.parametrize("left", ["nothing", "a part", "all of it"])
def test_a_release_whose_add_didnt_finish_is_added_again_whatever_is_left_of_it(tmp_path, left):
    """An add's marker says that the data is incomplete, also when a person's re-add left it."""
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    whole, b_before = stack.tagging(), _picture_of(stack, "b")
    if left == "nothing":
        _lose_points(stack, "a")
    elif left == "a part":
        del stack.qclient.points["a-p2"]
    _mark(stack, "a")

    outcomes, proposals = _update(stack, _index("a", "a", "b"), refill=True)

    assert _summary(outcomes) == [("a", "refilled", 0, None), ("b", "up-to-date", 0, None)]
    assert proposals == [] and _baselines(stack) == ["a"]
    assert stack.tagging() == whole and _picture_of(stack, "b") == b_before
    assert _held(stack)["a"].mode == "follow-current"


@pytest.mark.parametrize("gone", [True, False])
def test_a_drop_that_didnt_finish_stays_a_question(tmp_path, gone):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    if gone:
        _lose_points(stack, "a")
    _mark_drop(stack, "a")
    before = stack.docs()

    outcomes, proposals = _update(stack, _index("a", "a", "b"), refill=True)

    assert _summary(outcomes)[0] == ("a", "needs-readd", 0, None) and outcomes[0].incomplete
    assert _kinds(proposals) == [("release-readd", "a")] and _baselines(stack) == []
    assert stack.docs() == before


def test_an_unfinished_add_nobody_offers_any_more_isnt_filled(tmp_path):
    stack = _stack(tmp_path, a="pinned", b="pinned")
    _mark(stack, "b")
    outcomes, proposals = _update(stack, _index("a", "a"), refill=True)
    assert _summary(outcomes)[1] == ("b", "not-offered", 0, None) and outcomes[1].incomplete
    assert proposals == []


@pytest.mark.parametrize("which", ["qdrant", "arango"])
def test_an_unfinished_add_isnt_downloaded_while_a_store_is_starting(tmp_path, monkeypatch, which):
    """The download would be for nothing: the store couldn't take it."""
    stack = _stack(tmp_path, a="pinned", b="pinned")
    _mark(stack, "a")
    _starting(stack, monkeypatch, which)

    outcomes, _ = _update(stack, _index("a", "a", "b"), refill=True)

    assert outcomes[0].outcome == "failed" and outcomes[0].incomplete and outcomes[0].error
    assert _requested(stack, "a") == []
    assert state.restoring_path(stack.state_dir, "a").exists()


def test_an_index_step_that_fails_in_a_fill_is_a_warning_of_the_run(tmp_path):
    """The release is whole all the same, so nothing else would say it."""
    stack = _stack(tmp_path, a="pinned", b="pinned")
    _lose_points(stack, "a", "b")

    def fail():
        raise lexical_index.LexicalIndexError("no index today")

    broken = dataclasses.replace(stack.recorder.ops(), ensure_payload_indexes=fail)
    run = _update(stack, _index("a", "a", "b"), refill=True, add_ops=broken)

    assert [o.outcome for o in run.outcomes] == ["refilled", "refilled"]
    assert [str(w) for w in run.warnings] == [
        add_mod.PAYLOAD_INDEX_WARNING.format(error="LexicalIndexError")
    ]


def test_a_filled_current_release_is_whole_so_the_older_one_is_proposed_for_drop(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="follow-current")
    _lose_points(stack, "a")

    _, proposals = _update(stack, _index("a", "a", "b"), refill=True)

    assert _kinds(proposals) == [("release-drop", "b")]


def test_filling_an_install_whose_data_is_all_gone_asks_for_a_first_adds_room_on_a_mac(
    tmp_path, monkeypatch
):
    """The virtual disk has to grow again; with one release still there it has the room."""
    monkeypatch.setattr(add_mod, "_on_mac", lambda: True)
    stack = _stack(tmp_path, a="pinned", b="pinned")
    a, b = stack.index.get("a"), stack.index.get("b")
    stack.recorder.free = add_mod.disk_needed(b, first=False)
    _lose_points(stack, "b")
    outcomes, _ = _update(stack, stack.index, refill=True)
    assert _summary(outcomes)[-1] == ("b", "refilled", 0, None)

    _lose_the_collection(stack)
    _lose_the_database(stack)
    stack.recorder.free = add_mod.disk_needed(a, first=True) - 1
    outcomes, _ = _update(stack, stack.index, refill=True)
    assert _summary(outcomes)[0] == ("a", "failed", 0, "NotEnoughDisk")
    assert outcomes[0].error.needed == add_mod.disk_needed(a, first=True)
