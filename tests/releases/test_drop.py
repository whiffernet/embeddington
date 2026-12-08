"""Tests for dropping a release from an install that holds several, and adding it back.

Every test runs the real Qdrant and Arango writers over the fake clients (``fx.Stack``). A drop
is checked three ways: against what its preview promised, against the journal it wrote first,
and against every other held release's counts, which it must leave exactly as they were.
"""

import copy
import dataclasses
import gc
import io
import json
import stat
import weakref

import pytest
import zstandard

from consumer import writers
from consumer.releases import drop as drop_mod
from consumer.releases import errors, state, stores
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


def _drop(stack, name, *, now=fx.NOW, qdrant=None, arango=None):
    return drop_mod.drop_release(
        name,
        state_dir=stack.state_dir,
        qdrant=qdrant or stack.qdrant,
        arango=arango or stack.arango,
        now=lambda: now,
        index=stack.index,
    )


def _preview(stack, name):
    return drop_mod.preview_drop(
        name, state=state.load(stack.state_dir), qdrant=stack.qdrant, arango=stack.arango
    )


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
    text = str(err.value)
    assert "says so" not in text and fx.CANARY not in text and "http" not in text
    assert _backups(stack) == [f"drop-a-{_stamp(fx.NOW)}.jsonl.zst"]  # the journal is kept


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


def test_drop_journal_keeps_only_the_newest_per_release(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    folder = stack.state_dir.joinpath(*BACKUPS)
    folder.mkdir(parents=True)
    # Another release whose name starts with "a-": its journal is not a's.
    lookalike = f"drop-a-x-{_stamp(fx.NOW)}.jsonl.zst"
    drop_mod.write_journal("a-x", qdrant=stack.qdrant, arango=stack.arango, path=folder / lookalike)

    _drop(stack, "b", now=fx.NOW)
    stack.add("b")
    _drop(stack, "a", now=LATER)
    stack.add("a")
    _drop(stack, "a", now=LATEST)

    assert _backups(stack) == sorted(
        [lookalike, f"drop-b-{_stamp(fx.NOW)}.jsonl.zst", f"drop-a-{_stamp(LATEST)}.jsonl.zst"]
    )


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
    assert _backups(stack) == sorted(
        [f"drop-a-{_stamp(fx.NOW)}.jsonl.zst", f"drop-b-{_stamp(LATER)}.jsonl.zst"]
    )


# --- the journal ---


def test_the_journal_is_a_private_zstd_jsonl_with_a_header_and_every_before_image(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    points, ents, eds = stack.docs()

    result = _drop(stack, "a")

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
    _drop(stack, "a", now=fx.NOW)
    stack.add("a")
    with monkeypatch.context() as m:
        _strip_also(m, "b")
        with pytest.raises(errors.ReleaseCheckFailed):
            _drop(stack, "a", now=LATER)

    assert _backups(stack) == sorted(
        [f"drop-a-{_stamp(fx.NOW)}.jsonl.zst", f"drop-a-{_stamp(LATER)}.jsonl.zst"]
    )


# --- failures part way ---


def test_a_drop_that_fails_part_way_is_put_back_and_the_error_raised(tmp_path):
    stack = _stack(tmp_path, "a", "b")
    before = stack.snapshot()
    stack.live.delete_error_code = 1200  # every Arango delete fails, as on a write conflict

    with pytest.raises(writers.StoreWriteError):
        _drop(stack, "a")

    stack.live.delete_error_code = None
    assert _without_backups(stack.snapshot()) == _without_backups(before)
    assert _backups(stack) == [f"drop-a-{_stamp(fx.NOW)}.jsonl.zst"]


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

    journal = f"drop-a-{_stamp(fx.NOW)}.jsonl.zst"
    assert "put back as they were" not in mismatch.value.detail
    assert f"from the journal {journal} failed too (StoreWriteError)" in mismatch.value.detail
    assert isinstance(mismatch.value.__cause__, writers.StoreWriteError)
    assert any("failed too (StoreWriteError)" in note for note in part_way.value.__notes__)
    for stack in (mismatched, failing):
        assert _backups(stack) == [journal]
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
