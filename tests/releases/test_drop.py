"""Tests for dropping a release from an install that holds several, and adding it back.

Every test runs the real Qdrant and Arango writers over the fake clients (``fx.Stack``). A drop
is checked three ways: against what its preview promised, against the journal it wrote first,
and against every other held release's counts, which it must leave exactly as they were.
"""

import copy
import dataclasses
import functools
import gc
import io
import json
import stat
import weakref

import pytest
import zstandard

from consumer import writers
from consumer.releases import add as add_mod
from consumer.releases import drop as drop_mod
from consumer.releases import errors, state, stores
from consumer.releases import update as update_mod
from consumer.releases.index import feed_client, parse_index
from embeddington import release_ops
from embeddington.format import records
from tests.conftest import FakeArango
from tests.releases import fixtures as fx

LATER = "2026-12-08T09:30:00+00:00"
LATEST = "2026-12-09T10:45:00+00:00"
BACKUPS = ("releases", "backups")


# --- helpers ---


def _stack(tmp_path, *releases):
    stack = fx.Stack(tmp_path)
    for release in releases:
        stack.add(release)
    return stack


def _three(tmp_path):
    """a, b and c offered. X and Y are tagged only by a; b's edge RX touches X; b and c both
    assert the edge RY to Y. c holds E1, E2 and R1 like the others.

    After a is dropped, X and Y are bare (``releases == []``), each kept by an edge it does not
    own. Dropping b then deletes RX, so X is left with nothing and goes; RY keeps c's entry, so
    Y stays.
    """
    stack = fx.Stack(tmp_path)
    doc = copy.deepcopy(fx.INDEX_DOC)
    doc["releases"].append(
        {
            "name": "c",
            "label": "Gamma",
            "status": "updated",
            "feed_tag": "feed-c",
            "baseline_size_bytes": 1000,
            "disk_estimate_bytes": 4000,
        }
    )
    stack.index = parse_index(doc)
    sums = tmp_path / "sums3"
    ents_a, eds_a = fx.graph("a")
    stack.set_feed(
        fx.build_feed(
            "a", sums, entities=[*ents_a, fx.entity("a", "X"), fx.entity("a", "Y")], edges=eds_a
        )
    )
    ents_b, eds_b = fx.graph("b")
    extra_b = [fx.edge("b", "RX", "E2", "X"), fx.edge("b", "RY", "E2", "Y")]
    stack.set_feed(fx.build_feed("b", sums, entities=ents_b, edges=[*eds_b, *extra_b]))
    stack.set_feed(
        fx.build_feed(
            "c",
            sums,
            entities=[fx.entity("c", "E1"), fx.entity("c", "E2")],
            edges=[fx.edge("c", "R1", "E1", "E2"), fx.edge("c", "RY", "E2", "Y")],
        )
    )
    return stack


def _bare_x(tmp_path):
    """The three-release shape with a, b and c added and then a dropped: X and Y are bare."""
    stack = _three(tmp_path)
    for release in ("a", "b", "c"):
        stack.add(release)
    _drop(stack, "a")
    return stack


def _drop(stack, name, *, now=fx.NOW, qdrant=None, arango=None, index=None):
    return drop_mod.drop_release(
        name,
        state_dir=stack.state_dir,
        qdrant=qdrant or stack.qdrant,
        arango=arango or stack.arango,
        now=lambda: now,
        index=index or stack.index,
    )


def _preview(stack, name, *, index=None):
    return drop_mod.preview_drop(
        name,
        state=state.load(stack.state_dir),
        qdrant=stack.qdrant,
        arango=stack.arango,
        index=index or stack.index,
    )


def _retired(stack, name):
    """``stack``'s index without ``name``: the release is no longer offered (R43)."""
    doc = copy.deepcopy(fx.INDEX_DOC)
    doc["releases"] = [r for r in doc["releases"] if r["name"] != name]
    doc["current"] = doc["releases"][0]["name"]
    doc["releases"][0]["status"] = "current"
    return parse_index(doc)


def _readd(stack, name, *, index=None):
    entry = stack.index.get(name)
    stack.last_fetcher = stack.fetcher()
    return drop_mod.readd_release(
        entry,
        client=feed_client(stack.last_fetcher, fx.REPO, entry),
        endpoints=fx.ENDPOINTS,
        qdrant=stack.qdrant,
        arango=stack.arango,
        state_dir=stack.state_dir,
        work_dir=stack.work_dir,
        mode="pinned",
        now=lambda: fx.NOW,
        index=index or stack.index,
        ops=stack.recorder.ops(),
    )


def _promised(result):
    """What a preview promises and a drop reports, leaving out where the journal went."""
    out = dataclasses.asdict(result)
    out.pop("journal")
    return out


def _backups(stack):
    folder = stack.state_dir.joinpath(*BACKUPS)
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def _without_backups(snapshot):
    """A Stack snapshot minus the drop journals, and nothing else."""
    *stores_part, files = snapshot
    prefix = "/".join(BACKUPS) + "/"
    return (*stores_part, {k: v for k, v in files.items() if not k.startswith(prefix)})


def _strip_also(monkeypatch, other):
    """A faulty trim that also strips ``other``'s entries from every edge it trims."""
    real = release_ops.trim_edge_provenance

    def faulty(stored, release):
        trimmed = real(stored, release)
        return None if trimmed is None else real(trimmed, other)

    monkeypatch.setattr(release_ops, "trim_edge_provenance", faulty)


def _strip_also_in_removal(monkeypatch, other):
    """The faulty trim of ``_strip_also``, active only while the drop removes data.

    The preview and the journal then see the true trim rule, as they would if the fault were
    in the removal alone.
    """
    real_remove = stores.remove_release_data

    def remove(release, *, qdrant, arango):
        with pytest.MonkeyPatch.context() as m:
            _strip_also(m, other)
            return real_remove(release, qdrant=qdrant, arango=arango)

    monkeypatch.setattr(stores, "remove_release_data", remove)


def _journal(path):
    with open(path, "rb") as fh, zstandard.ZstdDecompressor().stream_reader(fh) as raw:
        return [
            json.loads(line) for line in io.TextIOWrapper(raw, encoding="utf-8") if line.strip()
        ]


def _by_kind(lines, kind):
    return {
        (d["id"] if kind == "point" else d["_key"]): d
        for d in (line["doc"] for line in lines if line["kind"] == kind)
    }


def _stamp(now):
    return now.replace(":", "-")


def _kept(release, now, n=""):
    """The name a journal is kept under once its drop was rolled back."""
    return f"drop-{release}-{_stamp(now)}{n}-rolled-back.jsonl.zst"


def _rolled_back(release, now):
    """What a drop says when it put the stores back and checked them."""
    kept = _kept(release, now)
    return f"rolled back to how they were before the drop, and its journal is kept as {kept}"


def _what_changed(before, after):
    """What a drop really did to the stores, counted from two ``Stack.docs()`` pictures."""
    (p0, e0, d0), (p1, e1, d1) = before, after
    return {
        "points": len(set(p0) - set(p1)),
        "edges_trimmed": sum(1 for k in d1 if k in d0 and d1[k] != d0[k]),
        "edges_deleted": len(set(d0) - set(d1)),
        "entities_untagged": sum(1 for k in e1 if k in e0 and e1[k] != e0[k]),
        "entities_deleted": len(set(e0) - set(e1)),
    }


# --- the plan's tests ---


def test_drop_a_leaves_every_b_count_and_no_entity_lists_a(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    b_before = stores.count_release(stack.qdrant, stack.arango, "b")
    _, ents_before, eds_before = stack.docs()

    result = _drop(stack, "a")

    assert stores.count_release(stack.qdrant, stack.arango, "b") == b_before
    assert b_before == stores.ReleaseCounts(points=2, entities=3, edges=2)
    assert stores.count_release(stack.qdrant, stack.arango, "a") == stores.ReleaseCounts(0, 0, 0)
    points, ents, eds = stack.docs()
    assert set(points) == {"b-p1", "b-p2"}
    assert all("a" not in d["releases"] for d in ents.values())
    assert all(e["release"] != "a" for d in eds.values() for e in d["provenance"])
    b_entries = [e for e in eds_before["R1"]["provenance"] if e["release"] == "b"]
    assert eds["R1"]["provenance"] == b_entries  # b's entries on the shared edge, untouched
    assert eds["RB"] == eds_before["RB"] and ents["E4"] == ents_before["E4"]
    assert result.others == {"b": b_before}
    held = state.load(stack.state_dir)
    assert sorted(held.held) == ["b"]
    assert (stack.state_dir / "current_release").read_text() == "b\n"
    offered = json.loads((stack.state_dir / "releases" / "offered.json").read_text())
    assert {e["name"]: e["held"] for e in offered} == {"a": False, "b": True}


def test_drop_keeps_an_entity_only_an_edge_still_touches(tmp_path):
    stack = _three(tmp_path)
    stack.add("a")
    stack.add("b")

    _drop(stack, "a")

    ents = stack.live.collections[fx.ENTITIES]
    assert ents["X"]["releases"] == []  # kept by b's edge RX (the stage 1 rule)
    assert ents["Y"]["releases"] == []
    assert "E3" not in ents  # only a's own edge RA touched it


_EXPECTED = {
    "two": (
        "a",
        drop_mod.DropPreview(
            release="a",
            points=2,
            edges_trimmed=1,
            edges_deleted=1,
            entities_untagged=2,
            entities_deleted=1,
            others={"b": stores.ReleaseCounts(2, 3, 2)},
            offered=True,
            default_reset=False,
        ),
    ),
    "orphan": (
        "b",
        drop_mod.DropPreview(
            release="b",
            points=2,
            edges_trimmed=2,  # R1 and RY keep c's entries
            edges_deleted=2,  # RB and RX were b's alone
            entities_untagged=2,  # E1 and E2 keep c
            entities_deleted=2,  # E4, and X: bare since a went, and RX was its last edge
            others={"c": stores.ReleaseCounts(2, 2, 2)},
            offered=True,
            default_reset=False,
        ),
    ),
}


@pytest.mark.parametrize("case", sorted(_EXPECTED))
def test_preview_counts_equal_what_the_drop_did(tmp_path, case):
    name, expected = _EXPECTED[case]
    stack = _stack(tmp_path, "a", "b") if case == "two" else _bare_x(tmp_path)
    before = stack.docs()

    preview = _preview(stack, name)
    result = _drop(stack, name, now=LATER)

    assert preview == expected
    assert _promised(result) == _promised(preview)
    done = _what_changed(before, stack.docs())
    assert done == {k: v for k, v in _promised(preview).items() if k in done}


def test_dropping_the_last_release_is_refused(tmp_path):
    stack = _stack(tmp_path, "a")
    before = stack.snapshot()

    with pytest.raises(errors.LastReleaseRefused):
        _preview(stack, "a")
    with pytest.raises(errors.LastReleaseRefused):
        _drop(stack, "a")

    assert stack.snapshot() == before
    assert _backups(stack) == []  # refused before the journal


def test_a_failed_post_drop_check_restores_every_document(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")
    before = stack.snapshot()
    _strip_also(monkeypatch, "b")  # the shared edge R1 loses b's entry too

    with pytest.raises(errors.ReleaseCheckFailed) as err:
        _drop(stack, "a")

    assert _without_backups(stack.snapshot()) == _without_backups(before)
    assert _without_backups(before) == before  # only the journal is left out
    assert err.value.release == "a"
    assert "'b'" in err.value.detail and "edges 2 to 1" in err.value.detail
    assert _rolled_back("a", fx.NOW) in err.value.detail
    text = str(err.value)
    assert "says so" not in text and fx.CANARY not in text and "http" not in text
    assert str(stack.state_dir) not in text  # the journal's file name only
    assert _backups(stack) == [_kept("a", fx.NOW)]  # the journal is kept, marked


def test_drop_then_readd_returns_every_count(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    counts = {r: stores.count_release(stack.qdrant, stack.arango, r) for r in ("a", "b")}
    tagging = stack.tagging()
    _drop(stack, "a")

    result = _readd(stack, "a")

    assert result.counts == counts["a"] == stores.ReleaseCounts(2, 3, 2)
    assert {r: stores.count_release(stack.qdrant, stack.arango, r) for r in ("a", "b")} == counts
    assert stack.tagging() == tagging
    assert sorted(state.load(stack.state_dir).held) == ["a", "b"]


def test_a_verified_drop_of_an_offered_release_deletes_its_journals(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    folder = stack.state_dir.joinpath(*BACKUPS)
    folder.mkdir(parents=True)
    # Another release whose name starts with "a-": its journal is not a's.
    lookalike = f"drop-a-x-{_stamp(fx.NOW)}.jsonl.zst"
    drop_mod.write_journal("a-x", qdrant=stack.qdrant, arango=stack.arango, path=folder / lookalike)
    older = f"drop-a-{_stamp(fx.NOW)}.jsonl.zst"  # an a journal kept from before R43
    drop_mod.write_journal("a", qdrant=stack.qdrant, arango=stack.arango, path=folder / older)

    first = _drop(stack, "b", now=fx.NOW)
    stack.add("b")
    second = _drop(stack, "a", now=LATER)

    assert first.journal is None and second.journal is None  # its job is done (R43)
    assert _backups(stack) == [lookalike]


def test_a_verified_drop_of_a_release_no_longer_offered_keeps_its_journal(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    folder = stack.state_dir.joinpath(*BACKUPS)
    folder.mkdir(parents=True)
    older = f"drop-a-{_stamp(fx.NOW)}.jsonl.zst"
    drop_mod.write_journal("a", qdrant=stack.qdrant, arango=stack.arango, path=folder / older)
    retired = _retired(stack, "a")

    preview = _preview(stack, "a", index=retired)
    result = _drop(stack, "a", now=LATER, index=retired)

    assert preview.offered is False and result.offered is False
    own = f"drop-a-{_stamp(LATER)}.jsonl.zst"
    assert result.journal == folder / own and result.journal.exists()  # the only copy left
    assert _backups(stack) == [older, own]  # and an older one may be the only full copy (R58)


def test_the_preview_says_whether_the_release_is_still_offered(tmp_path):
    stack = _stack(tmp_path, "a", "b")

    assert _preview(stack, "a").offered is True
    assert _preview(stack, "a", index=_retired(stack, "a")).offered is False
    assert _preview(stack, "b", index=_retired(stack, "a")).offered is True


# --- orphans (R11): predicted, journaled, put back ---


def test_dropping_the_edge_that_kept_a_bare_entity_deletes_it(tmp_path):
    stack = _bare_x(tmp_path)

    preview = _preview(stack, "b")
    _drop(stack, "b", now=LATER)

    ents = stack.live.collections[fx.ENTITIES]
    assert "X" not in ents  # RX, its last edge, was b's alone
    assert ents["Y"]["releases"] == []  # RY keeps c's entry
    assert preview.entities_deleted == 2


def test_the_journal_holds_the_bare_entities_a_drop_can_delete(tmp_path):
    stack = _bare_x(tmp_path)
    ents = stack.live.collections[fx.ENTITIES]
    x_before, y_before = copy.deepcopy(ents["X"]), copy.deepcopy(ents["Y"])

    path = drop_mod.write_journal(
        "b", qdrant=stack.qdrant, arango=stack.arango, path=tmp_path / "j.jsonl.zst"
    )

    journaled = _by_kind(_journal(path), "entity")
    assert journaled["X"] == x_before  # the orphan the drop deletes
    assert journaled["Y"] == y_before  # bare at an end of an edge with a b entry
    assert set(journaled) == {"E1", "E2", "E4", "X", "Y"}


@pytest.mark.parametrize(
    "fault", [_strip_also, _strip_also_in_removal], ids=["everywhere", "removal"]
)
def test_a_failed_drop_puts_back_the_bare_entities_it_deleted(tmp_path, monkeypatch, fault):
    stack = _bare_x(tmp_path)
    before = stack.snapshot()
    # R1 and RY lose c's entries too, so RY goes and Y, bare, is deleted with X. With the fault
    # in the removal alone, the journal expected RY to keep c's entry and Y to stay.
    fault(monkeypatch, "c")

    with pytest.raises(errors.ReleaseCheckFailed):
        _drop(stack, "b", now=LATER)

    assert _without_backups(stack.snapshot()) == _without_backups(before)
    ents = stack.live.collections[fx.ENTITIES]
    assert ents["X"]["releases"] == [] and ents["Y"]["releases"] == []
    assert _backups(stack) == [_kept("b", LATER)]  # a's verified drop deleted its own


# --- the journal ---


def test_the_journal_is_a_private_zstd_jsonl_with_a_header_and_every_before_image(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    points, ents, eds = stack.docs()

    result = _drop(stack, "a", index=_retired(stack, "a"))  # a retired release keeps it

    path = result.journal
    assert path == stack.state_dir.joinpath(*BACKUPS, f"drop-a-{_stamp(fx.NOW)}.jsonl.zst")
    assert ":" not in path.name
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    lines = _journal(path)
    assert lines[0] == {"kind": "header", "release": "a", "schema": 1, "created": fx.NOW}
    assert {line["kind"] for line in lines[1:]} == {"point", "edge", "entity"}
    assert all(set(line) == {"kind", "doc"} for line in lines[1:])
    journaled = _by_kind(lines, "point")
    assert set(journaled) == {"a-p1", "a-p2"}
    for pid, doc in journaled.items():
        assert (doc["vector"], doc["payload"]) == (points[pid]["vector"], points[pid]["payload"])
    assert _by_kind(lines, "edge") == {k: eds[k] for k in ("R1", "RA")}  # full documents
    assert _by_kind(lines, "entity") == {k: ents[k] for k in ("E1", "E2", "E3")}


def test_write_journal_streams_the_points_page_by_page(tmp_path):
    class _Page(list):
        """A page a weak reference can watch."""

    refs = []

    class _ScrollOnly:
        def scroll_points_in_release(self, release, batch=256):
            for i in range(4):
                gc.collect()
                # The writer may still hold the page it is on, never an earlier one.
                held = [n for n, ref in enumerate(refs[:-1]) if ref() is not None]
                assert not held, f"pages {held} are still held while page {i} is read"
                page = _Page([{"id": f"p{i}", "vector": [0.1 * i], "payload": {"release": "a"}}])
                refs.append(weakref.ref(page))
                yield page
                del page

    path = drop_mod.write_journal(
        "a", qdrant=_ScrollOnly(), arango=FakeArango(), path=tmp_path / "j.jsonl.zst"
    )

    assert set(_by_kind(_journal(path), "point")) == {"p0", "p1", "p2", "p3"}


def test_a_journal_that_cannot_be_written_stops_the_drop_before_any_change(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    before = stack.snapshot()

    class _Broken:
        def __getattr__(self, name):
            return getattr(stack.qdrant, name)

        def scroll_points_in_release(self, release, batch=256):
            yield from stack.qdrant.scroll_points_in_release(release, batch=1)
            raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        _drop(stack, "a", qdrant=_Broken())

    assert stack.snapshot() == before
    assert _backups(stack) == []  # no part-written journal is left


def test_a_rolled_back_drop_keeps_every_journal(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")
    _drop(stack, "a", now=fx.NOW, index=_retired(stack, "a"))  # its journal is kept
    stack.add("a")
    with monkeypatch.context() as m:
        _strip_also(m, "b")
        with pytest.raises(errors.ReleaseCheckFailed):
            _drop(stack, "a", now=LATER)  # offered: only a verified drop deletes journals

    assert _backups(stack) == sorted([f"drop-a-{_stamp(fx.NOW)}.jsonl.zst", _kept("a", LATER)])


# --- failures part way ---


def test_a_drop_that_fails_part_way_is_put_back_and_the_error_raised(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    before = stack.snapshot()
    stack.live.delete_error_code = 1200  # every Arango delete fails, as on a write conflict

    with pytest.raises(writers.StoreWriteError) as err:
        _drop(stack, "a")

    stack.live.delete_error_code = None
    assert _without_backups(stack.snapshot()) == _without_backups(before)
    assert _backups(stack) == [_kept("a", fx.NOW)]
    assert any(_rolled_back("a", fx.NOW) in note for note in err.value.__notes__)


def test_a_drop_whose_state_cannot_be_saved_is_put_back(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")
    before = stack.snapshot()

    def no_room(state_dir, value):
        raise OSError("no space left")

    monkeypatch.setattr(state, "save", no_room)
    with pytest.raises(OSError, match="no space left"):
        _drop(stack, "a")

    assert _without_backups(stack.snapshot()) == _without_backups(before)


def test_a_rollback_that_fails_too_says_so_and_keeps_the_journal(tmp_path, monkeypatch):
    def broken(path, qdrant, arango):
        raise writers.StoreWriteError("put back failed: Arango error code 1200")

    monkeypatch.setattr(drop_mod, "_restore", broken)
    mismatched = _stack(tmp_path / "mismatch", "a", "b")
    with monkeypatch.context() as m:
        _strip_also(m, "b")
        with pytest.raises(errors.ReleaseCheckFailed) as mismatch:
            _drop(mismatched, "a")
    failing = _stack(tmp_path / "part-way", "a", "b")
    failing.live.delete_error_code = 1200
    with pytest.raises(writers.StoreWriteError) as part_way:
        _drop(failing, "a")

    failed = (
        "putting the stores back from the journal failed (StoreWriteError), so the restore is "
        f"INCOMPLETE; the journal is kept as {_kept('a', fx.NOW)}"
    )
    assert "rolled back to how they were" not in mismatch.value.detail
    assert failed in mismatch.value.detail
    assert isinstance(mismatch.value.__cause__, writers.StoreWriteError)
    assert any(failed in note for note in part_way.value.__notes__)
    for stack in (mismatched, failing):
        assert _backups(stack) == [_kept("a", fx.NOW)]
        assert sorted(state.load(stack.state_dir).held) == ["a", "b"]


def test_the_rollback_puts_entities_back_then_edges_then_points(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")
    calls = []
    qdrant = fx.GuardedWriter(stack.qdrant, calls.append)
    arango = fx.GuardedWriter(stack.arango, calls.append)
    _strip_also(monkeypatch, "b")

    with pytest.raises(errors.ReleaseCheckFailed):
        _drop(stack, "a", qdrant=qdrant, arango=arango)

    last_delete = max(i for i, c in enumerate(calls) if c.startswith("delete"))
    rollback = calls[last_delete + 1 :]
    runs = [c for i, c in enumerate(rollback) if i == 0 or rollback[i - 1] != c]
    assert runs == ["put_entities", "put_edges", "upsert_points"]


def test_the_preview_writes_nothing(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    before = stack.snapshot()

    def refuse(name):
        raise AssertionError(f"the preview wrote with {name}")

    preview = drop_mod.preview_drop(
        "a",
        state=state.load(stack.state_dir),
        qdrant=fx.GuardedWriter(stack.qdrant, refuse),
        arango=fx.GuardedWriter(stack.arango, refuse),
        index=stack.index,
    )

    assert preview.points == 2
    assert stack.snapshot() == before


def test_dropping_a_release_the_install_does_not_hold_is_refused(tmp_path):
    fresh = fx.Stack(tmp_path / "fresh")  # no state at all
    with pytest.raises(errors.ReleaseNotHeld):
        _drop(fresh, "a")
    stack = _stack(tmp_path / "one", "a")
    before = stack.snapshot()
    with pytest.raises(errors.ReleaseNotHeld):
        _preview(stack, "b")
    with pytest.raises(errors.ReleaseNotHeld):
        _drop(stack, "b")
    assert stack.snapshot() == before


# --- the lock (R15) ---


def test_drop_refuses_while_another_change_holds_the_lock(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    before = stack.snapshot()

    with fx.lock_held_by_another_process(stack.state_dir):
        with pytest.raises(errors.InstallBusy):
            _drop(stack, "a")

    assert stack.snapshot() == before
    assert _drop(stack, "a").release == "a"  # and it runs once the holder is gone


# --- the default and the restoring marker (R19) ---


def test_dropping_the_default_release_resets_the_default_to_current(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    held = state.load(stack.state_dir)
    held.default_release = "a"
    state.save(stack.state_dir, held)

    preview = _preview(stack, "a")
    result = _drop(stack, "a")

    assert preview.default_reset is True and result.default_reset is True
    assert state.load(stack.state_dir).default_release == "current"
    assert (stack.state_dir / "current_release").read_text() == "b\n"


def test_dropping_another_release_keeps_a_named_default(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    held = state.load(stack.state_dir)
    held.default_release = "b"
    state.save(stack.state_dir, held)

    result = _drop(stack, "a")

    assert result.default_reset is False
    assert state.load(stack.state_dir).default_release == "b"


def test_a_verified_drop_removes_the_releases_restoring_marker(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")
    marker = state.restoring_path(stack.state_dir, "a")
    marker.write_text('{"release": "a"}\n', encoding="utf-8")
    with monkeypatch.context() as m:
        _strip_also(m, "b")
        with pytest.raises(errors.ReleaseCheckFailed):
            _drop(stack, "a")
    assert marker.exists()  # a rolled-back drop leaves it

    _drop(stack, "a", now=LATER)

    assert not marker.exists()


# --- re-add (R14) ---


def test_readd_passes_the_index_through(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    _drop(stack, "a")
    doc = copy.deepcopy(fx.INDEX_DOC)
    doc["current"] = "b"
    doc["releases"][0]["status"], doc["releases"][1]["status"] = "updated", "current"

    _readd(stack, "a", index=parse_index(doc))

    assert (stack.state_dir / "newest_release").read_text() == "b\n"


def test_readd_starts_from_the_newest_baseline_never_the_held_cursor(tmp_path):
    stack = _stack(tmp_path, "a", "b")  # a's cursor is its baseline's head
    payload = {"filename": "a-new.md", "release": "a", "text": "a chunk 3"}
    point = records.in_release(records.point_upsert("a-p3", [0.3, 0.2, 0.3, 0.4], payload), "a")
    stack.set_feed(
        fx.build_feed("a", tmp_path / "d", diffs=[fx.diff_records("a", "a-base", "a-d1", [point])])
    )
    stack.recorder.calls.clear()

    result = _readd(stack, "a")

    assert ("download", "feed-a", "feed-a.qdrant.jsonl.zst") in stack.recorder.calls
    assert (result.baseline_tag, result.head_sha, result.diffs_applied) == ("feed-a", "a-d1", 1)
    assert result.readd is True
    assert result.counts == stores.ReleaseCounts(points=3, entities=3, edges=2)


# --- fix round 1: every journaled document is checked after the drop and its rollback (R22) ---


def _alter_b_entries(monkeypatch):
    """A faulty trim that also rewrites b's entries on every edge it trims, changing no count."""
    real = release_ops.trim_edge_provenance

    def faulty(stored, release):
        trimmed = real(stored, release)
        if trimmed is not None:
            for entry in trimmed["provenance"]:
                if entry.get("release") == "b":
                    entry["confidence"] = 0.1
        return trimmed

    monkeypatch.setattr(release_ops, "trim_edge_provenance", faulty)


def _remove_then(monkeypatch, after):
    """Run the real removal, then ``after(qdrant, arango, removed)``; return what it returns."""
    real_remove = stores.remove_release_data

    def remove(release, *, qdrant, arango):
        removed = real_remove(release, qdrant=qdrant, arango=arango)
        return after(qdrant, arango, removed)

    monkeypatch.setattr(stores, "remove_release_data", remove)


@pytest.mark.parametrize("batch", [drop_mod.ARANGO_BATCH, 1], ids=["batched", "one-at-a-time"])
def test_a_drop_that_alters_another_releases_entry_and_no_count_rolls_back(
    tmp_path, monkeypatch, batch
):
    stack = _stack(tmp_path, "a", "b")
    before = stack.snapshot()
    monkeypatch.setattr(drop_mod, "ARANGO_BATCH", batch)
    _alter_b_entries(monkeypatch)  # R1 keeps b's entry, with another confidence

    with pytest.raises(errors.ReleaseCheckFailed) as err:
        _drop(stack, "a")

    assert _without_backups(stack.snapshot()) == _without_backups(before)
    assert "1 edge lost or changed another release's entries" in err.value.detail
    assert "rolled back to how they were" in err.value.detail
    assert "counts" not in err.value.detail  # no count moved


def test_a_drop_that_moves_another_releases_tag_and_no_count_rolls_back(tmp_path, monkeypatch):
    stack = _three(tmp_path)
    stack.add("a")
    stack.add("b")
    before = stack.snapshot()
    real = release_ops.drop_release_from_entity

    def faulty(entity, release, has_edges):  # b's tag moves from E1 to X: b still tags 3
        out = real(entity, release, has_edges)
        if out is not None and out["_key"] in ("E1", "X"):
            out["releases"] = [] if out["_key"] == "E1" else ["b"]
        return out

    monkeypatch.setattr(release_ops, "drop_release_from_entity", faulty)

    with pytest.raises(errors.ReleaseCheckFailed) as err:
        _drop(stack, "a")

    assert _without_backups(stack.snapshot()) == _without_backups(before)
    assert "2 entities lost or gained another release's tag" in err.value.detail
    assert "counts" not in err.value.detail


@pytest.mark.parametrize("counted", [False, True], ids=["uncounted", "counted"])
def test_a_drop_that_deletes_a_bare_entity_an_edge_still_holds_rolls_back(
    tmp_path, monkeypatch, counted
):
    stack = _bare_x(tmp_path)  # Y is bare, held by RY, which keeps c's entry when b goes
    before = stack.snapshot()

    def orphan_y_too(qdrant, arango, removed):  # an orphan pass that missed RY
        gone = arango.delete_entities(["Y"])
        extra = gone if counted else 0
        return dataclasses.replace(removed, entities_deleted=removed.entities_deleted + extra)

    _remove_then(monkeypatch, orphan_y_too)

    with pytest.raises(errors.ReleaseCheckFailed) as err:
        _drop(stack, "b", now=LATER)

    assert _without_backups(stack.snapshot()) == _without_backups(before)
    assert "1 bare entity that an edge still holds was deleted" in err.value.detail
    assert ("entities_deleted 3, previewed 2" in err.value.detail) is counted


def test_a_removal_fault_the_journal_cannot_undo_is_an_incomplete_restore(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")

    def lose_a_b_point(qdrant, arango, removed):  # b's points are not in a's journal
        qdrant.delete_point("b-p1")
        return removed

    _remove_then(monkeypatch, lose_a_b_point)

    with pytest.raises(errors.ReleaseCheckFailed) as err:
        _drop(stack, "a")

    detail = err.value.detail
    assert "the drop changed the counts of 'b' (points 2 to 1)" in detail
    assert "the restore is INCOMPLETE (the counts of 'b' are still off (points 2 to 1))" in detail
    assert f"the journal is kept as {_kept('a', fx.NOW)}" in detail
    assert "rolled back to how they were" not in detail
    assert str(stack.state_dir) not in str(err.value)
    assert stores.count_release(stack.qdrant, stack.arango, "a") == stores.ReleaseCounts(2, 3, 2)
    assert sorted(state.load(stack.state_dir).held) == ["a", "b"]
    assert _backups(stack) == [_kept("a", fx.NOW)]


def test_a_removal_that_raises_after_a_fault_the_journal_cannot_undo_says_so(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")

    def remove(release, *, qdrant, arango):
        qdrant.delete_point("b-p1")
        raise writers.StoreWriteError("delete from relationships_v3 failed: Arango error code 1200")

    monkeypatch.setattr(stores, "remove_release_data", remove)

    with pytest.raises(writers.StoreWriteError) as err:
        _drop(stack, "a")

    (note,) = err.value.__notes__
    assert "the restore is INCOMPLETE (the counts of 'b' are still off (points 2 to 1))" in note
    assert f"the journal is kept as {_kept('a', fx.NOW)}" in note


def test_a_retry_with_the_same_stamp_never_overwrites_a_kept_journal(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")
    _strip_also(monkeypatch, "b")
    with pytest.raises(errors.ReleaseCheckFailed):
        _drop(stack, "a")
    first = stack.state_dir.joinpath(*BACKUPS, _kept("a", fx.NOW))
    kept = first.read_bytes()
    payload = {"filename": "a-9.md", "release": "a", "text": "a chunk 9"}
    stack.qdrant.upsert_points([("a-p9", [0.9, 0.2, 0.3, 0.4], payload)])  # a changes

    with pytest.raises(errors.ReleaseCheckFailed) as err:
        _drop(stack, "a")  # the same now()

    assert first.read_bytes() == kept
    assert set(_by_kind(_journal(first), "point")) == {"a-p1", "a-p2"}
    assert _backups(stack) == sorted([_kept("a", fx.NOW), _kept("a", fx.NOW, "-2")])
    assert _kept("a", fx.NOW, "-2") in err.value.detail


def test_a_journal_never_overwrites_an_earlier_one_with_the_same_stamp(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")
    _drop(stack, "a", index=_retired(stack, "a"))  # a retired release's journal is kept
    first = stack.state_dir.joinpath(*BACKUPS, f"drop-a-{_stamp(fx.NOW)}.jsonl.zst")
    kept = first.read_bytes()
    stack.add("a")
    payload = {"filename": "a-9.md", "release": "a", "text": "a chunk 9"}
    stack.qdrant.upsert_points([("a-p9", [0.9, 0.2, 0.3, 0.4], payload)])  # a's journal differs
    _strip_also(monkeypatch, "b")

    with pytest.raises(errors.ReleaseCheckFailed):
        _drop(stack, "a")  # the same now(), so the same stamp

    assert first.read_bytes() == kept
    assert set(_by_kind(_journal(first), "point")) == {"a-p1", "a-p2"}
    assert _backups(stack) == sorted([first.name, _kept("a", fx.NOW, "-2")])


def test_a_later_verified_drop_never_prunes_a_kept_journal(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")
    with monkeypatch.context() as m:
        _strip_also(m, "b")
        with pytest.raises(errors.ReleaseCheckFailed):
            _drop(stack, "a", now=fx.NOW)

    _drop(stack, "a", now=LATER)

    assert _backups(stack) == [_kept("a", fx.NOW)]  # its own journal went, the kept one stays


def test_write_journal_never_replaces_a_file(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    path = stack.state_dir.joinpath(*BACKUPS, "drop-a-taken.jsonl.zst")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"an earlier journal")

    with pytest.raises(FileExistsError) as err:
        drop_mod.write_journal("a", qdrant=stack.qdrant, arango=stack.arango, path=path)

    assert path.read_bytes() == b"an earlier journal"
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]  # no part file left
    assert str(stack.state_dir) not in str(err.value)


def test_a_disk_that_fills_while_the_journal_is_written_stops_the_drop_cleanly(
    tmp_path, monkeypatch
):
    """Minor 2: ENOSPC part way through the journal is DiskFull (its own card, not EMB-99):
    the half-written part file is removed, and nothing else was changed."""
    import errno

    stack = _stack(tmp_path, "a", "b")
    before = stack.snapshot()

    def fills_the_disk(sink, *args, **kwargs):
        sink.write(b"x" * 4096)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(drop_mod, "_journal_docs", fills_the_disk)

    with pytest.raises(errors.DiskFull) as raised:
        _drop(stack, "a")

    folder = stack.state_dir.joinpath(*BACKUPS)
    assert raised.value.folder == folder and "journal" in raised.value.what
    assert isinstance(raised.value.__cause__, OSError)
    assert list(folder.iterdir()) == []  # no .part file, no journal
    assert stack.snapshot() == before
    assert not state.restoring_path(stack.state_dir, "a").exists()


def test_any_other_journal_write_failure_is_raised_as_it_was(tmp_path, monkeypatch):
    """Only a full disk becomes DiskFull; a permission error, say, is still what it was."""
    stack = _stack(tmp_path, "a", "b")

    def refused(*_a, **_k):
        raise PermissionError("read-only folder")

    monkeypatch.setattr(drop_mod, "_journal_docs", refused)
    with pytest.raises(PermissionError):
        _drop(stack, "a")


def _restore_then(monkeypatch, after):
    """Run the real restore, then ``after(qdrant, arango)``: a restore that falls short."""
    real_restore = drop_mod._restore

    def restore(path, qdrant, arango):
        real_restore(path, qdrant, arango)
        after(qdrant, arango)

    monkeypatch.setattr(drop_mod, "_restore", restore)


def _alter_r1_for_b(qdrant, arango):
    (r1,) = arango.get_edges(["R1"]).values()
    for entry in r1["provenance"]:
        if entry["release"] == "b":
            entry["confidence"] = 0.1
    arango.put_edges([r1])


@pytest.mark.parametrize(
    ("short", "says"),
    [
        (lambda q, a: q.delete_point("a-p1"), "the counts of 'a' are still off (points 2 to 1)"),
        (_alter_r1_for_b, "1 edge is not as the journal has it"),
    ],
    ids=["own-point", "edge"],
)
def test_a_restore_that_does_not_come_back_whole_is_incomplete(tmp_path, monkeypatch, short, says):
    stack = _stack(tmp_path, "a", "b")
    _strip_also(monkeypatch, "b")
    _restore_then(monkeypatch, short)

    with pytest.raises(errors.ReleaseCheckFailed) as err:
        _drop(stack, "a")

    assert f"the restore is INCOMPLETE ({says}); the journal is kept as" in err.value.detail
    assert "rolled back to how they were" not in err.value.detail
    assert _backups(stack) == [_kept("a", fx.NOW)]


def test_a_restore_that_cannot_be_checked_says_so(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")
    before = stack.snapshot()
    _strip_also(monkeypatch, "b")

    def unreadable(*args):
        raise writers.StoreWriteError("read failed: Arango error code 1200")

    monkeypatch.setattr(drop_mod, "_restore_problems", unreadable)

    with pytest.raises(errors.ReleaseCheckFailed) as err:
        _drop(stack, "a")

    assert (
        "the stores were put back from the journal, but checking them failed (StoreWriteError), "
        f"so the restore may be INCOMPLETE; the journal is kept as {_kept('a', fx.NOW)}"
    ) in err.value.detail
    assert isinstance(err.value.__cause__, writers.StoreWriteError)
    # The stores are back, but no check says so: the drop's marker stays (R48).
    *stores_after, files = _without_backups(stack.snapshot())
    marker = files.pop("releases/a.restoring")
    assert json.loads(marker)["op"] == "drop"
    assert (*stores_after, files) == _without_backups(before)


def test_the_document_check_reads_every_batch_of_the_journal(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")
    before = stack.snapshot()
    order = [e["_key"] for batch in stack.arango.iter_entities_tagged("a") for e in batch]
    ents = stack.live.collections[fx.ENTITIES]
    late = [key for key in order if "b" in ents[key]["releases"]][-1]
    assert order.index(late) > 0  # the journal lists it after the first batch of one
    monkeypatch.setattr(drop_mod, "ARANGO_BATCH", 1)
    real = release_ops.drop_release_from_entity

    def faulty(entity, release, has_edges):  # tags it with a release no one holds
        out = real(entity, release, has_edges)
        if out is not None and out["_key"] == late:
            out["releases"] = [*out["releases"], "z"]
        return out

    monkeypatch.setattr(release_ops, "drop_release_from_entity", faulty)

    with pytest.raises(errors.ReleaseCheckFailed) as err:
        _drop(stack, "a")

    assert "1 entity lost or gained another release's tag" in err.value.detail
    assert "counts" not in err.value.detail
    assert _without_backups(stack.snapshot()) == _without_backups(before)


# --- final review: a drop killed part way leaves a signal (R48) ---


class Killed(BaseException):
    """Stands in for the process being killed: nothing in the engine handles it."""


def _killed_in_the_removal(monkeypatch, stack, *, at="put_entities", name="a", index=None):
    """Kill a drop of ``name`` part way through its removal, as SIGKILL or the OOM killer would.

    The removal deletes the release's points and walks its edges, then dies at the first ``at``
    write. A real kill also skips the rollback, so ``_roll_back`` dies too: nothing after the
    kill runs.
    """

    def dead(*args, **kwargs):
        raise Killed("the process is gone")

    def hook(write):
        if write == at:
            raise Killed(f"killed in {write}")

    with monkeypatch.context() as m:
        m.setattr(drop_mod, "_roll_back", dead)
        with pytest.raises(Killed):
            _drop(stack, name, index=index, arango=fx.GuardedWriter(stack.arango, hook))


def _update_all(stack):
    """Run the nightly update over ``stack`` with its own index, adds through the recorder."""
    stack.last_fetcher = stack.fetcher()
    return update_mod.update_releases(
        index_loader=lambda: stack.index,
        client_for=lambda entry: feed_client(stack.last_fetcher, fx.REPO, entry),
        endpoints=fx.ENDPOINTS,
        qdrant=stack.qdrant,
        arango=stack.arango,
        state_dir=stack.state_dir,
        work_dir=stack.work_dir,
        now=lambda: LATER,
        add=functools.partial(add_mod.add_release, ops=stack.recorder.ops()),
        ops=stack.recorder.ops(),
    )


def test_the_drop_marker_is_there_when_the_removal_starts(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")
    marker = state.restoring_path(stack.state_dir, "a")
    seen = []
    real_remove = stores.remove_release_data

    def spy(release, *, qdrant, arango):
        seen.append(json.loads(marker.read_text()) if marker.exists() else None)
        return real_remove(release, qdrant=qdrant, arango=arango)

    monkeypatch.setattr(stores, "remove_release_data", spy)

    _drop(stack, "a")

    (written,) = seen
    assert written is not None, "the removal started with no restoring marker"
    assert written["op"] == "drop" and written["release"] == "a"
    assert not marker.exists()  # a verified drop removes it


def test_a_drop_killed_in_the_removal_leaves_its_marker_and_the_update_applies_nothing(
    tmp_path, monkeypatch
):
    stack = _stack(tmp_path, "a", "b")
    payload = {"filename": "a-new.md", "release": "a", "text": "a chunk 3"}
    point = records.in_release(records.point_upsert("a-p3", [0.3, 0.2, 0.3, 0.4], payload), "a")
    diff = fx.diff_records("a", "a-base", "a-d1", [point])

    _killed_in_the_removal(monkeypatch, stack)

    marker = state.restoring_path(stack.state_dir, "a")
    assert json.loads(marker.read_text())["op"] == "drop"
    assert sorted(state.load(stack.state_dir).held) == ["a", "b"]  # the state was never saved
    partial = stores.count_release(stack.qdrant, stack.arango, "a")
    assert partial.points == 0 and partial.entities == 3  # half removed

    stack.set_feed(fx.build_feed("a", tmp_path / "d", diffs=[diff]))
    before = stack.docs()
    outcomes, proposals = _update_all(stack)

    by_release = {o.release: o for o in outcomes}
    assert (by_release["a"].outcome, by_release["a"].incomplete) == ("needs-readd", True)
    assert by_release["a"].applied == 0
    assert "a-p3" not in stack.qclient.points and stack.docs() == before  # no diff walked on
    assert [p.kind for p in proposals if p.release == "a"] == ["release-readd"]
    record = state.load(stack.state_dir).held["a"].last_update
    assert record["incomplete"] is True
    assert record["message"] == (
        "the last drop of a did not finish; its data is incomplete until it is dropped or "
        "added again"
    )
    assert "drop did not finish" in next(p.why for p in proposals if p.release == "a")


@pytest.mark.parametrize("at", ["put_edges", "put_entities", "delete_entities"])
def test_running_a_killed_drop_again_finishes_it_like_a_clean_drop(tmp_path, monkeypatch, at):
    clean = _stack(tmp_path / "clean", "a", "b")
    _drop(clean, "a")
    stack = _stack(tmp_path / "killed", "a", "b")
    _killed_in_the_removal(monkeypatch, stack, at=at)
    assert state.restoring_path(stack.state_dir, "a").exists()

    result = _drop(stack, "a", now=LATER)

    assert result.release == "a"
    assert stack.docs() == clean.docs()
    assert stores.count_release(stack.qdrant, stack.arango, "a") == stores.ReleaseCounts(0, 0, 0)
    assert sorted(state.load(stack.state_dir).held) == ["b"]
    assert not state.restoring_path(stack.state_dir, "a").exists()


def test_a_readd_after_a_killed_drop_finishes_it(tmp_path, monkeypatch):
    clean = _stack(tmp_path / "clean", "a", "b")
    stack = _stack(tmp_path / "killed", "a", "b")
    _killed_in_the_removal(monkeypatch, stack)

    result = _readd(stack, "a")

    assert result.readd is True
    assert stack.tagging() == clean.tagging()
    assert not state.restoring_path(stack.state_dir, "a").exists()


def test_a_verified_drop_leaves_no_marker(tmp_path):
    stack = _stack(tmp_path, "a", "b")

    _drop(stack, "a")

    assert not state.restoring_path(stack.state_dir, "a").exists()
    assert state.restoring_releases(stack.state_dir) == []


@pytest.mark.parametrize("fails", ["check", "part-way"])
def test_a_rollback_that_checks_out_leaves_no_new_marker(tmp_path, monkeypatch, fails):
    stack = _stack(tmp_path, "a", "b")
    if fails == "check":
        _strip_also(monkeypatch, "b")
    else:
        stack.live.delete_error_code = 1200

    with pytest.raises((errors.ReleaseCheckFailed, writers.StoreWriteError)) as err:
        _drop(stack, "a")

    text = err.value.detail if fails == "check" else " ".join(err.value.__notes__)
    assert _rolled_back("a", fx.NOW) in text
    assert not state.restoring_path(stack.state_dir, "a").exists()


@pytest.mark.parametrize("fails", ["check", "part-way"])
def test_an_incomplete_rollback_leaves_the_drop_marker(tmp_path, monkeypatch, fails):
    stack = _stack(tmp_path, "a", "b")

    def broken(path, qdrant, arango):
        raise writers.StoreWriteError("put back failed: Arango error code 1200")

    monkeypatch.setattr(drop_mod, "_restore", broken)
    if fails == "check":
        _strip_also(monkeypatch, "b")
    else:
        stack.live.delete_error_code = 1200

    with pytest.raises((errors.ReleaseCheckFailed, writers.StoreWriteError)):
        _drop(stack, "a")

    marker = state.restoring_path(stack.state_dir, "a")
    assert json.loads(marker.read_text())["op"] == "drop"


def test_a_rolled_back_drop_of_an_incomplete_release_leaves_the_drops_marker(tmp_path, monkeypatch):
    """The stores are as before, so it is incomplete still; the last thing asked was to drop it."""
    stack = _stack(tmp_path, "a", "b")
    marker = state.restoring_path(stack.state_dir, "a")
    marker.write_text('{"release": "a", "started_at": "then"}\n', encoding="utf-8")
    _strip_also(monkeypatch, "b")

    with pytest.raises(errors.ReleaseCheckFailed):
        _drop(stack, "a")

    assert json.loads(marker.read_text())["op"] == "drop"


# --- final review: R itself is gone after the removal (F8) ---


def test_a_removal_that_leaves_one_of_the_releases_points_rolls_back(tmp_path, monkeypatch):
    stack = _stack(tmp_path, "a", "b")
    before = stack.snapshot()
    left = copy.deepcopy(stack.qclient.points["a-p1"])

    def leave_a_point(qdrant, arango, removed):
        qdrant.upsert_points([("a-p1", left["vector"], left["payload"])])
        return removed

    _remove_then(monkeypatch, leave_a_point)

    with pytest.raises(errors.ReleaseCheckFailed) as err:
        _drop(stack, "a")

    assert "the removal left 'a' in the stores (points 1)" in err.value.detail
    assert _rolled_back("a", fx.NOW) in err.value.detail
    assert _without_backups(stack.snapshot()) == _without_backups(before)
    assert sorted(state.load(stack.state_dir).held) == ["a", "b"]


# --- final review: a killed journal write is cleaned up at the next drop (F9) ---


def test_a_drop_deletes_journal_part_files_a_killed_drop_left(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    folder = stack.state_dir.joinpath(*BACKUPS)
    folder.mkdir(parents=True)
    stale = [folder / "drop-a-then.jsonl.zst.part", folder / "drop-b-then.jsonl.zst.part"]
    for path in stale:
        path.write_bytes(b"half a journal")
    other = folder / "migrate-then.part"  # a migrate's unfinished backup is not a journal
    other.mkdir()
    (other / "backup.json").write_text("{}")
    kept = folder / "notes.txt"
    kept.write_text("mine")

    _drop(stack, "a")

    assert not any(path.exists() for path in stale)
    assert (other / "backup.json").read_text() == "{}" and kept.read_text() == "mine"


def test_part_files_are_cleaned_up_even_when_the_drop_is_then_refused(tmp_path):
    stack = _stack(tmp_path, "a")
    folder = stack.state_dir.joinpath(*BACKUPS)
    folder.mkdir(parents=True)
    (folder / "drop-a-then.jsonl.zst.part").write_bytes(b"half a journal")

    with pytest.raises(errors.LastReleaseRefused):
        _drop(stack, "a")

    assert _backups(stack) == []


# --- PR 190's final review, carried over: a killed drop run again (R58, R59) ---


def test_running_a_killed_drop_of_a_retired_release_again_keeps_the_killed_runs_journal(
    tmp_path, monkeypatch
):
    """The killed run's journal is whole (it is written before the removal starts); the re-run
    journals only what the killed run left. Nothing can download a retired release again, so
    the killed run's journal is the only full copy and must survive the re-run.
    """
    stack = _stack(tmp_path, "a", "b")
    retired = _retired(stack, "a")
    folder = stack.state_dir.joinpath(*BACKUPS)
    _killed_in_the_removal(monkeypatch, stack, index=retired)
    first = folder / f"drop-a-{_stamp(fx.NOW)}.jsonl.zst"
    whole = _journal(first)
    assert len(_by_kind(whole, "point")) == 2 and len(_by_kind(whole, "edge")) == 2

    result = _drop(stack, "a", now=LATER, index=retired)

    own = folder / f"drop-a-{_stamp(LATER)}.jsonl.zst"
    assert result.journal == own and own.exists()
    assert first.exists() and _journal(first) == whole  # the only full copy of a, kept
    assert _backups(stack) == [first.name, own.name]


def _edgeless(stack, key):
    """Whether no edge in the live graph touches entity ``key``."""
    handle = fx.eid(key)
    edges = stack.live.collections[fx.RELATIONSHIPS].values()
    return all(handle not in (d["_from"], d["_to"]) for d in edges)


@pytest.mark.parametrize("at", ["put_entities", "delete_entities"])
def test_running_a_killed_drop_again_sweeps_the_bare_entity_it_left_with_no_edge(
    tmp_path, monkeypatch, at
):
    """Dropping b deletes RX, the last edge of the bare X. Killed after the edge pass and before
    the orphan pass reached X, the drop leaves X bare with no edge; the re-run deletes it.
    """
    clean = _bare_x(tmp_path / "clean")
    _drop(clean, "b", now=LATER)
    stack = _bare_x(tmp_path / "killed")
    _killed_in_the_removal(monkeypatch, stack, at=at, name="b")
    ents = stack.live.collections[fx.ENTITIES]
    assert ents["X"]["releases"] == [] and _edgeless(stack, "X")  # what nothing swept before
    preview = _preview(stack, "b")

    result = _drop(stack, "b", now=LATEST)

    assert "X" not in ents
    assert ents["Y"]["releases"] == [] and not _edgeless(stack, "Y")  # c's RY still holds Y
    assert _promised(result) == _promised(preview)  # the preview counted X too
    assert stack.docs() == clean.docs()
    assert not state.restoring_path(stack.state_dir, "b").exists()


def test_the_journal_holds_a_bare_entity_with_no_edge_and_a_rollback_puts_it_back(
    tmp_path, monkeypatch
):
    stack = _bare_x(tmp_path)
    _killed_in_the_removal(monkeypatch, stack, at="put_entities", name="b")
    x_before = copy.deepcopy(stack.live.collections[fx.ENTITIES]["X"])

    path = drop_mod.write_journal(
        "b", qdrant=stack.qdrant, arango=stack.arango, path=tmp_path / "j.jsonl.zst"
    )
    assert _by_kind(_journal(path), "entity")["X"] == x_before  # the sweep can delete it

    before = stack.snapshot()

    def miscounted(qdrant, arango, removed):  # the real removal ran, the sweep included
        assert "X" not in stack.live.collections[fx.ENTITIES]
        return dataclasses.replace(removed, points=removed.points + 1)

    _remove_then(monkeypatch, miscounted)  # so the re-run fails its checks and rolls back
    with pytest.raises(errors.ReleaseCheckFailed, match="rolled back to how they were"):
        _drop(stack, "b", now=LATEST)

    assert stack.live.collections[fx.ENTITIES]["X"] == x_before
    assert _without_backups(stack.snapshot()) == _without_backups(before)


# --- task 8b fix round: one sweep selection for the preview, the removal and the journal ---


def _sweep_pages_then(monkeypatch, change):
    """Replace ``stores.sweep_pages`` by ``change(real_pages, arango, release)``."""
    real = getattr(stores, "sweep_pages", None)

    def pages(arango, release):
        return change(real, arango, release)

    monkeypatch.setattr(stores, "sweep_pages", pages, raising=False)


def test_one_sweep_selection_drives_both_the_preview_and_the_removal(tmp_path, monkeypatch):
    """The preview must promise exactly what the removal does (R22b), so the sweep's choice is
    made once: a selection that keeps X is kept by both, and the drop still verifies.
    """
    stack = _bare_x(tmp_path)
    _killed_in_the_removal(monkeypatch, stack, at="put_entities", name="b")

    def keeps_x(real, arango, release):
        for page, keys in real(arango, release):
            yield page, [key for key in keys if key != "X"]

    _sweep_pages_then(monkeypatch, keeps_x)
    preview = _preview(stack, "b")

    result = _drop(stack, "b", now=LATEST)

    ents = stack.live.collections[fx.ENTITIES]
    assert ents["X"]["releases"] == [] and _edgeless(stack, "X")  # the one selection kept it
    assert _promised(result) == _promised(preview)


def test_whatever_the_sweep_selection_picks_is_journaled_and_a_rollback_puts_it_back(
    tmp_path, monkeypatch
):
    """The journal keeps every page the selection reads, so even a faulty selection (here one
    that also picks Z, an entity a still holds) is undone in full once the checks catch it.
    """
    stack = _stack(tmp_path, "a", "b")
    z = {k: v for k, v in fx.entity("a", "Z").items() if k not in ("_key", "_id", "_rev")}
    stack.arango.put_entity("Z", z)
    z_before = copy.deepcopy(stack.live.collections[fx.ENTITIES]["Z"])
    before = stack.snapshot()

    def also_z(real, arango, release):
        yield [arango.get_entities(["Z"])["Z"]], ["Z"]
        yield from real(arango, release)

    _sweep_pages_then(monkeypatch, also_z)
    with pytest.raises(errors.ReleaseCheckFailed, match="rolled back to how they were"):
        _drop(stack, "b")

    assert stack.live.collections[fx.ENTITIES]["Z"] == z_before
    assert _without_backups(stack.snapshot()) == _without_backups(before)
