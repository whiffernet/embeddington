"""``run_import`` picks one of three paths (issue 179): releases, single-release, fresh install.

An install with a release state updates its releases and never the single-release updater; one
with the single-release cursor (or one to adopt, or populated stores) takes today's path; a
fresh one adds the chosen releases, the current one following. Every store and feed is a fake
(``fx.Stack``), every state directory is a ``tmp_path``, and nothing reaches a network.
"""

import copy
import dataclasses
import io
import json
import os
import time
import urllib.error
from datetime import datetime, timedelta

import pytest
from rich.console import Console

from consumer import cursor_store, lexical_index
from consumer.releases import errors as rel_errors
from consumer.releases import state as state_mod
from consumer.releases import update as update_mod
from consumer.releases.drop import backups_dir
from consumer.releases.index import parse_index
from installer import import_step, release_import, waiting
from installer.errors import SetupError
from tests.installer.closable_pipe import PipeConsole
from tests.installer.engine.test_release_changes import sized_stack, wiring
from tests.installer.passing_time import PassingTime
from tests.releases import fixtures as fx

UPDATED = {"mode": "diffs", "applied": 2, "cursor": "c0ffee", "baseline": None}
UPDATED["adopted_from"] = None


def console():
    return Console(file=io.StringIO(), force_terminal=False, width=200)


def _never(*_a, **_k):
    raise AssertionError("this path must not run")


class Counts:
    """Legacy-wiring stores that only answer the counts ``run_import`` asks for."""

    def __init__(self, points=0, entities=0, error=None):
        self.points, self.entities, self.error = points, entities, error

    def point_count(self):
        if self.error:
            raise self.error
        return self.points

    def entity_count(self):
        if self.error:
            raise self.error
        return self.entities


def _repo(root):
    """A clone with the two env files ``run_import`` records facts in."""
    repo = root / "repo"
    (repo / "consumer").mkdir(parents=True)
    (repo / "mcp").mkdir()
    (repo / "consumer" / ".env").write_text(f"ARANGO_ROOT_PASSWORD={fx.CANARY}\n")
    return repo


def _run(root, state_dir, **kw):
    """``run_import`` with every path's dependencies faked; a path not wired must not run."""
    kw.setdefault("update_fn", _never)
    kw.setdefault("wiring_fn", _never)
    kw.setdefault("release_wiring_fn", _never)
    kw.setdefault("now", lambda: fx.NOW)
    return import_step.run_import(
        kw.pop("console", None) or console(),
        kw.pop("repo_root", None) or _repo(root),
        fx.CANARY,
        env={"EMBEDDINGTON_HOME": str(state_dir)},
        home=root,
        cwd=kw.pop("cwd", root),
        **kw,
    )


def _legacy_wiring(qdrant, arango):
    return lambda *_a: ("rc", qdrant, arango, "importer")


def _snapshot(folder):
    """Every file under ``folder`` with its bytes and mtime: what "nothing written" compares."""
    if not folder.exists():
        return {}
    return {
        str(p.relative_to(folder)): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


# --- path 1: an install with a release state ---


def test_an_install_with_a_release_state_updates_its_releases_not_the_single_release_feed(
    tmp_path,
):
    stack = sized_stack(tmp_path, "a")

    result = _run(tmp_path, stack.state_dir, release_wiring_fn=lambda: wiring(stack))

    assert result["mode"] == "releases" and result["cursor"] is None
    rows = result["releases"]["outcomes"]
    assert [(r["release"], r["outcome"], r["mode"]) for r in rows] == [
        ("a", "up-to-date", "follow-current")
    ]
    assert [(p["kind"], p["release"]) for p in result["releases"]["proposals"]] == [
        ("release-add", "b")
    ]


def test_a_migrated_install_with_its_old_cursor_still_updates_only_its_releases(tmp_path):
    """R25/R39: once a release state exists, the single-release cursor beside it is ignored."""
    stack = sized_stack(tmp_path, "a")
    current = state_mod.load(stack.state_dir)
    current.migrated_at = fx.NOW
    state_mod.save(stack.state_dir, current)
    cursor_store.write_cursor(stack.state_dir / ".cursor", "legacyhead")

    result = _run(
        tmp_path,
        stack.state_dir,
        release_wiring_fn=lambda: wiring(stack),
        wiring_fn=_never,
        update_fn=_never,
    )

    assert result["mode"] == "releases"
    assert [r["release"] for r in result["releases"]["outcomes"]] == ["a"]


def test_force_baseline_on_a_release_install_is_refused_with_the_per_release_recovery(tmp_path):
    """R86: the flag re-restores a single-release install; here it says so and does nothing."""
    stack = sized_stack(tmp_path, "a")
    before = _snapshot(stack.state_dir)

    with pytest.raises(SetupError) as info:
        _run(
            tmp_path,
            stack.state_dir,
            release_wiring_fn=lambda: wiring(stack),
            force_baseline=True,
        )

    card = info.value
    assert card.code == "EMB-97"
    assert "--force-baseline" in card.friendly and "single-release" in card.friendly
    assert "embeddington releases drop <name>" in card.fix
    assert "embeddington releases add <name>" in card.fix
    assert _snapshot(stack.state_dir) == before


def test_a_feed_index_that_cannot_be_read_is_a_feed_card_and_nothing_is_written(tmp_path):
    """R21: the index is read before anything else, so a failure writes nothing."""
    stack = sized_stack(tmp_path, "a")
    before = _snapshot(stack.state_dir)
    repo = _repo(tmp_path)
    mcp_env = (repo / "mcp" / ".env").exists()

    def unreachable():
        raise urllib.error.URLError("no route to host")

    with pytest.raises(SetupError) as info:
        _run(tmp_path, stack.state_dir, repo_root=repo, release_wiring_fn=unreachable)

    assert info.value.code == "EMB-41"
    assert _snapshot(stack.state_dir) == before
    assert (repo / "mcp" / ".env").exists() == mcp_env


def test_a_release_failing_the_same_way_again_says_how_many_runs_in_a_row(tmp_path):
    """R34: the second identical failure carries ``repeats`` 2, and its card."""
    stack = sized_stack(tmp_path, "a")
    del stack.feeds["a"]  # its feed is gone: every update of it fails the same way

    first = _run(tmp_path / "1", stack.state_dir, release_wiring_fn=lambda: wiring(stack))
    second = _run(tmp_path / "2", stack.state_dir, release_wiring_fn=lambda: wiring(stack))

    (row1,) = first["releases"]["outcomes"]
    (row2,) = second["releases"]["outcomes"]
    assert (row1["outcome"], row1["repeats"]) == ("failed", 1)
    assert (row2["outcome"], row2["repeats"]) == ("failed", 2)
    assert isinstance(row2["card"], SetupError) and row2["card"].code == "EMB-41"


def test_holding_releases_tells_the_mcp_no_release_is_legacy(tmp_path):
    stack = sized_stack(tmp_path, "a")
    repo = _repo(tmp_path)

    _run(tmp_path, stack.state_dir, repo_root=repo, release_wiring_fn=lambda: wiring(stack))

    assert "EMBEDDINGTON_LEGACY_RELEASES=\n" in (repo / "mcp" / ".env").read_text()


# --- path 2: the single-release install ---


def test_the_single_release_cursor_takes_todays_path_then_the_payload_indexes(tmp_path):
    state_dir = tmp_path / "state"
    cursor_store.write_cursor(state_dir / ".cursor", "c0ffee")
    indexed = []

    result = _run(
        tmp_path,
        state_dir,
        wiring_fn=_legacy_wiring(Counts(5, 5), Counts(5, 5)),
        update_fn=lambda *_a, **_k: dict(UPDATED),
        index_fn=lambda: indexed.append("both"),
    )

    assert {k: result[k] for k in UPDATED} == UPDATED
    assert indexed == ["both"]


def test_an_up_to_date_single_release_run_still_ensures_the_payload_indexes(tmp_path):
    """R82: every legacy run ensures both indexes; a current install gets them too."""
    state_dir = tmp_path / "state"
    cursor_store.write_cursor(state_dir / ".cursor", "c0ffee")
    indexed = []

    _run(
        tmp_path,
        state_dir,
        wiring_fn=_legacy_wiring(Counts(5, 5), Counts(5, 5)),
        update_fn=lambda *_a, **_k: {**UPDATED, "mode": "up_to_date", "applied": 0},
        index_fn=lambda: indexed.append("both"),
    )

    assert indexed == ["both"]


def test_the_production_payload_index_step_puts_both_indexes_on_the_local_store(monkeypatch):
    seen = []
    monkeypatch.setattr(lexical_index, "ensure_release_index", lambda *a: seen.append(("r", *a)))
    monkeypatch.setattr(lexical_index, "ensure_filename_index", lambda *a: seen.append(("f", *a)))

    import_step._ensure_payload_indexes()

    where = (import_step.QDRANT_URL, import_step.COLLECTION)
    assert seen == [("r", *where), ("f", *where)]


@pytest.mark.parametrize("broken", ["release", "filename"])
def test_each_payload_index_is_ensured_even_when_the_other_fails(monkeypatch, broken):
    """R82: one index failing doesn't skip the other; the step still says it failed."""
    seen = []

    def ensure(name):
        def put(*_a):
            seen.append(name)
            if name == broken:
                raise lexical_index.LexicalIndexError(f"{name} index create failed")

        return put

    monkeypatch.setattr(lexical_index, "ensure_release_index", ensure("release"))
    monkeypatch.setattr(lexical_index, "ensure_filename_index", ensure("filename"))

    with pytest.raises(lexical_index.LexicalIndexError, match=broken):
        import_step._ensure_payload_indexes()

    assert seen == ["release", "filename"]


def test_a_failed_payload_index_step_is_a_warning_not_a_failed_update(tmp_path):
    state_dir = tmp_path / "state"
    cursor_store.write_cursor(state_dir / ".cursor", "c0ffee")
    out = console()

    def broken():
        raise lexical_index.LexicalIndexError("release index create failed")

    result = _run(
        tmp_path,
        state_dir,
        console=out,
        wiring_fn=_legacy_wiring(Counts(5, 5), Counts(5, 5)),
        update_fn=lambda *_a, **_k: dict(UPDATED),
        index_fn=broken,
    )

    assert result["mode"] == "diffs"
    assert "search indexes failed" in out.file.getvalue()


def test_a_legacy_cursor_to_adopt_takes_todays_path_even_on_empty_stores(tmp_path):
    work = tmp_path / "work"
    cursor_store.write_cursor(work / "data" / ".cursor", "c0ffee")
    seen = {}

    def update_fn(*_a, legacy_cursors=(), **_k):
        seen["legacy"] = list(legacy_cursors)
        return dict(UPDATED)

    _run(
        tmp_path,
        tmp_path / "state",
        cwd=work,
        wiring_fn=_legacy_wiring(Counts(), Counts()),
        update_fn=update_fn,
    )

    assert work / "data" / ".cursor" in seen["legacy"]


@pytest.mark.parametrize(
    "stores",
    [Counts(5, 5), Counts(5, 0), Counts(error=OSError("stores not ready"))],
    ids=["populated", "interrupted-legacy-restore", "unreadable"],
)
def test_stores_with_data_and_no_cursor_take_todays_path_where_its_guard_decides(tmp_path, stores):
    result = _run(
        tmp_path,
        tmp_path / "state",
        wiring_fn=_legacy_wiring(stores, stores),
        update_fn=lambda *_a, **_k: dict(UPDATED),
    )

    assert result["mode"] == "diffs"


# --- path 3: a fresh install ---


def _fresh(root):
    """Empty stores and the sized index: what a fresh install's wiring sees."""
    stack = sized_stack(root)
    return stack, _legacy_wiring(stack.qdrant, stack.arango)


def test_a_fresh_install_adds_every_offered_release_the_current_one_following(tmp_path):
    stack, legacy = _fresh(tmp_path)
    repo = _repo(tmp_path)

    result = _run(
        tmp_path,
        stack.state_dir,
        repo_root=repo,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
    )

    held = state_mod.load(stack.state_dir).held
    assert {name: h.mode for name, h in held.items()} == {
        "a": "follow-current",
        "b": "pinned",
    }
    assert [(r["release"], r["outcome"]) for r in result["releases"]["outcomes"]] == [
        ("a", "added"),
        ("b", "added"),
    ]
    assert result["releases"]["chosen"] == ["a", "b"]
    assert "EMBEDDINGTON_KG_SCHEMA=v3" in (repo / "consumer" / ".env").read_text()
    assert "EMBEDDINGTON_LEGACY_RELEASES=\n" in (repo / "mcp" / ".env").read_text()


def _slow_restores(stack, time, seconds):
    """Every restore of ``stack``'s adds takes ``seconds`` of ``time``."""
    restore = stack.recorder.restore_arango_dump

    def slowly(*args, **kwargs):
        time.passes(seconds)
        restore(*args, **kwargs)

    stack.recorder.restore_arango_dump = slowly


def test_each_slow_add_of_a_fresh_install_speaks_from_zero_with_its_own_estimate(
    tmp_path, monkeypatch
):
    """#253: two adds in one run, each past twice its estimate (about 5 minutes)."""
    stack, legacy = _fresh(tmp_path)
    time, con = PassingTime().patch(monkeypatch), console()
    _slow_restores(stack, time, 700)

    _run(
        tmp_path,
        stack.state_dir,
        console=con,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
    )

    lines = con.file.getvalue().splitlines()
    [second] = [i for i, line in enumerate(lines) if line.startswith("Adding ") and "(b)" in line]
    for one in (lines[:second], lines[second:]):
        said = [line for line in one if line.startswith("Still ")]
        assert said[0] == "Still restoring and checking the graph: 30s so far."
        assert one.count(waiting.SLOWER) == 1
    assert not any(t.is_alive() for t in time.threads)


def test_a_pipe_closed_in_one_add_of_a_fresh_install_stops_it_before_the_next(
    tmp_path, monkeypatch
):
    """The next add's "Adding" line ends the run; the release waits for the next one."""
    stack, legacy = _fresh(tmp_path)
    time, con = PassingTime().patch(monkeypatch), PipeConsole()
    con.closes_during(stack.recorder, "ensure_lexical_index", time)
    asked = []

    def noted():
        w = wiring(stack)
        return dataclasses.replace(
            w, client_for=lambda entry: asked.append(entry.name) or w.client_for(entry)
        )

    with pytest.raises(SystemExit):
        _run(tmp_path, stack.state_dir, console=con, wiring_fn=legacy, release_wiring_fn=noted)

    assert asked == ["a"]
    assert sorted(state_mod.load(stack.state_dir).held) == ["a"]
    assert _still_to_add(stack.state_dir) == ["b"]


def test_a_pipe_closed_in_an_updates_own_add_stops_it_before_the_ones_still_to_add(
    tmp_path, monkeypatch
):
    from installer import pending_adds

    stack = _also_offering_c(sized_stack(tmp_path, "b"))
    pending_adds.write(stack.state_dir, ["c"])
    time, con = PassingTime().patch(monkeypatch), PipeConsole()
    con.closes_during(stack.recorder, "ensure_lexical_index", time)
    asked = []

    def noted():
        w = wiring(stack)
        return dataclasses.replace(
            w, client_for=lambda entry: asked.append(entry.name) or w.client_for(entry)
        )

    with pytest.raises(SystemExit):
        _run(tmp_path, stack.state_dir, console=con, release_wiring_fn=noted)

    assert "a" in asked and "c" not in asked
    assert sorted(state_mod.load(stack.state_dir).held) == ["a", "b"]
    assert _still_to_add(stack.state_dir) == ["c"]


def test_after_an_updates_own_add_its_phase_is_over(tmp_path, monkeypatch):
    stack = sized_stack(tmp_path, "b")
    time, con = PassingTime().patch(monkeypatch), console()
    current_is_complete = update_mod._current_is_complete

    def slowly(*args):
        time.passes(90)
        return current_is_complete(*args)

    monkeypatch.setattr(update_mod, "_current_is_complete", slowly)
    before = time.now
    _run(tmp_path, stack.state_dir, console=con, release_wiring_fn=lambda: wiring(stack))
    assert time.now - before == 90 and "Still " not in con.file.getvalue()


def test_after_each_add_of_a_fresh_install_its_phase_is_over(tmp_path, monkeypatch):
    stack, legacy = _fresh(tmp_path)
    time, con = PassingTime().patch(monkeypatch), console()
    monkeypatch.setattr(import_step, "_persist_kg_schema", lambda *_a: time.passes(90))
    before = time.now
    _run(
        tmp_path,
        stack.state_dir,
        console=con,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
    )
    assert time.now - before >= 180 and "Still " not in con.file.getvalue()


def test_a_slow_add_of_an_update_speaks_and_compares_with_no_estimate(tmp_path, monkeypatch):
    """The update adds the release its install follows without having named an estimate."""
    stack = sized_stack(tmp_path, "b")
    current = state_mod.load(stack.state_dir)
    assert current.held["b"].mode == "follow-current"  # so the current one, a, is added
    time, con = PassingTime().patch(monkeypatch), console()
    _slow_restores(stack, time, 700)

    result = _run(tmp_path, stack.state_dir, console=con, release_wiring_fn=lambda: wiring(stack))

    assert ("a", "added") in [(r["release"], r["outcome"]) for r in result["releases"]["outcomes"]]
    said = con.file.getvalue()
    assert "Still restoring and checking the graph: 11m 30s so far." in said
    assert waiting.SLOWER not in said
    assert not any(t.is_alive() for t in time.threads)


def test_a_fresh_install_answered_with_one_release_holds_exactly_that_one(tmp_path):
    stack, legacy = _fresh(tmp_path)

    _run(
        tmp_path,
        stack.state_dir,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
        releases="b",
        choose_releases=_never,  # the answer wins over the picker
    )

    assert {n: h.mode for n, h in state_mod.load(stack.state_dir).held.items()} == {"b": "pinned"}


def test_a_fresh_install_asks_the_picker_with_the_index_before_anything_is_added(tmp_path):
    stack, legacy = _fresh(tmp_path)
    asked = []

    def choose(index):
        asked.append((index.names(), state_mod.load(stack.state_dir)))
        return ["a"]

    _run(
        tmp_path,
        stack.state_dir,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
        choose_releases=choose,
    )

    assert asked == [(["a", "b"], None)]
    assert list(state_mod.load(stack.state_dir).held) == ["a"]


def test_a_fresh_install_keeps_the_releases_that_worked_and_carries_the_others_card(tmp_path):
    stack, legacy = _fresh(tmp_path)
    del stack.feeds["b"]

    result = _run(
        tmp_path, stack.state_dir, wiring_fn=legacy, release_wiring_fn=lambda: wiring(stack)
    )

    rows = {r["release"]: r for r in result["releases"]["outcomes"]}
    assert rows["a"]["outcome"] == "added" and rows["a"]["card"] is None
    assert rows["b"]["outcome"] == "failed" and rows["b"]["card"].code == "EMB-41"
    assert list(state_mod.load(stack.state_dir).held) == ["a"]


def test_a_fresh_install_that_added_nothing_fails_with_the_card(tmp_path):
    stack, legacy = _fresh(tmp_path)
    del stack.feeds["a"]

    with pytest.raises(SetupError) as info:
        _run(
            tmp_path,
            stack.state_dir,
            wiring_fn=legacy,
            release_wiring_fn=lambda: wiring(stack),
            releases="a",
        )

    assert info.value.code == "EMB-41"


def test_a_fresh_install_whose_index_cannot_be_read_writes_nothing(tmp_path):
    stack, legacy = _fresh(tmp_path)

    def unreachable():
        raise urllib.error.URLError("no route to host")

    with pytest.raises(SetupError) as info:
        _run(tmp_path, stack.state_dir, wiring_fn=legacy, release_wiring_fn=unreachable)

    assert info.value.code == "EMB-41"
    assert _snapshot(stack.state_dir) == {}


def test_a_fresh_install_left_part_way_finishes_that_release_first(tmp_path):
    """Stores holding only an unfinished add (its marker beside them) are still a fresh install."""
    stack, legacy = _fresh(tmp_path)
    marker = state_mod.restoring_path(stack.state_dir, "b")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"op": "add", "release": "b"}))
    stack.qclient.exists = True
    stack.qclient.points = {"b-p1": {"vector": [0.1, 0.2, 0.3, 0.5], "payload": {"release": "b"}}}

    result = _run(
        tmp_path, stack.state_dir, wiring_fn=legacy, release_wiring_fn=lambda: wiring(stack)
    )

    assert result["releases"]["chosen"] == ["b", "a"]
    assert set(state_mod.load(stack.state_dir).held) == {"a", "b"}


def _half_added(stack, name):
    """Stores holding only part of ``name``'s add, its marker beside them."""
    marker = state_mod.restoring_path(stack.state_dir, name)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"op": "add", "release": name}))
    stack.qclient.exists = True
    stack.qclient.points = {"p1": {"vector": [0.1, 0.2, 0.3, 0.5], "payload": {"release": name}}}


@pytest.mark.parametrize("choice", [{"releases": "a"}, {"choose_releases": lambda _i: ["a"]}])
def test_a_resumed_fresh_install_finishes_the_half_added_release_first_and_says_why(
    tmp_path, choice
):
    """R85: b was half added and this run chose only a; b is finished first, and said."""
    stack, legacy = _fresh(tmp_path)
    _half_added(stack, "b")

    result = _run(
        tmp_path,
        stack.state_dir,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
        **choice,
    )

    assert result["releases"]["chosen"] == ["b", "a"]
    assert set(state_mod.load(stack.state_dir).held) == {"a", "b"}
    assert result["releases"]["warnings"] == [
        "b was half added by an earlier run; finished it first; drop it with "
        "`embeddington releases drop b` if you don't want it."
    ]


def test_a_resumed_fresh_install_that_chose_the_half_added_release_says_nothing_more(tmp_path):
    stack, legacy = _fresh(tmp_path)
    _half_added(stack, "b")

    result = _run(
        tmp_path,
        stack.state_dir,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
        releases="b",
    )

    assert result["releases"]["chosen"] == ["b"]
    [note] = result["releases"]["warnings"]
    assert note.startswith("Left out: a,") and "half added" not in note


# --- pruning the migrate backups ---


def _old_backup(state_dir, name, days):
    folder = backups_dir(state_dir) / name
    folder.mkdir(parents=True)
    created = datetime.fromisoformat(fx.NOW) - timedelta(days=days)
    (folder / "backup.json").write_text(json.dumps({"created": created.isoformat()}))
    stamp = time.mktime(created.timetuple())
    os.utime(folder, (stamp, stamp))
    return folder


def test_an_update_prunes_the_migrate_backups_no_one_needs_any_more(tmp_path):
    stack = sized_stack(tmp_path, "a")
    orphan = _old_backup(stack.state_dir, "migrate-20261101T000000Z", days=30)
    recent = _old_backup(stack.state_dir, "migrate-20261205T000000Z", days=2)

    result = _run(tmp_path, stack.state_dir, release_wiring_fn=lambda: wiring(stack))

    assert not orphan.exists() and recent.exists()
    assert any(orphan.name in line for line in result["releases"]["pruned"])


def test_a_single_release_update_prunes_the_backup_an_undo_kept(tmp_path):
    state_dir = tmp_path / "state"
    cursor_store.write_cursor(state_dir / ".cursor", "c0ffee")
    kept = _old_backup(state_dir, "migrate-20261101T000000Z", days=30)
    out = console()

    _run(
        tmp_path,
        state_dir,
        console=out,
        wiring_fn=_legacy_wiring(Counts(5, 5), Counts(5, 5)),
        update_fn=lambda *_a, **_k: dict(UPDATED),
        release_wiring_fn=_never,  # given, so releases are wired; this path never calls it
    )

    assert not kept.exists()
    assert kept.name in out.file.getvalue()


def test_injected_single_release_wiring_alone_is_exactly_todays_path(tmp_path):
    """Without release wiring, nothing is routed or pruned: callers from before releases."""
    state_dir = tmp_path / "state"
    kept = _old_backup(state_dir, "migrate-20261101T000000Z", days=30)
    state_mod.state_path(state_dir).parent.mkdir(parents=True, exist_ok=True)

    result = import_step.run_import(
        console(),
        _repo(tmp_path),
        fx.CANARY,
        env={"EMBEDDINGTON_HOME": str(state_dir)},
        home=tmp_path,
        cwd=tmp_path,
        wiring_fn=_legacy_wiring(Counts(), Counts()),
        update_fn=lambda *_a, **_k: dict(UPDATED),
    )

    assert result == UPDATED
    assert kept.exists()


# --- the single-release feed's retirement date ---


def test_the_single_release_path_reports_the_feeds_retirement_date(tmp_path):
    state_dir = tmp_path / "state"
    cursor_store.write_cursor(state_dir / ".cursor", "c0ffee")
    (state_dir / "legacy_retires_on").write_text("2027-03-01\n")

    result = _run(
        tmp_path,
        state_dir,
        wiring_fn=_legacy_wiring(Counts(5, 5), Counts(5, 5)),
        update_fn=lambda *_a, **_k: dict(UPDATED),
    )

    assert result["retires_on"] == "2027-03-01"


def test_legacy_retires_on_is_none_where_there_is_no_single_release_install(tmp_path):
    env = {"EMBEDDINGTON_HOME": str(tmp_path / "state")}
    assert import_step.legacy_retires_on(env, tmp_path) is None


def test_a_feed_that_names_no_date_gets_the_built_in_one(tmp_path):
    """Issue 208: the live manifest has no ``retires_on``, so nothing told these installs."""
    state_dir = tmp_path / "state"
    cursor_store.write_cursor(state_dir / ".cursor", "c0ffee")
    env = {"EMBEDDINGTON_HOME": str(state_dir)}
    assert import_step.legacy_retires_on(env, tmp_path) == "2027-03-10"

    (state_dir / "legacy_retires_on").write_text("\n")  # a blank file names no date either
    assert import_step.legacy_retires_on(env, tmp_path) == "2027-03-10"


def test_a_saved_date_that_is_not_text_gets_the_built_in_one(tmp_path):
    """As the MCP server reads it, and never a crash in ``embeddington check``."""
    state_dir = tmp_path / "state"
    cursor_store.write_cursor(state_dir / ".cursor", "c0ffee")
    (state_dir / "legacy_retires_on").write_bytes(b"\xff\xfe")
    env = {"EMBEDDINGTON_HOME": str(state_dir)}
    assert import_step.legacy_retires_on(env, tmp_path) == "2027-03-10"


def test_the_feeds_own_date_wins_over_the_built_in_one(tmp_path):
    state_dir = tmp_path / "state"
    cursor_store.write_cursor(state_dir / ".cursor", "c0ffee")
    (state_dir / "legacy_retires_on").write_text("2027-06-30\n")
    env = {"EMBEDDINGTON_HOME": str(state_dir)}
    assert import_step.legacy_retires_on(env, tmp_path) == "2027-06-30"


def test_a_single_release_update_reports_the_built_in_date(tmp_path):
    state_dir = tmp_path / "state"
    cursor_store.write_cursor(state_dir / ".cursor", "c0ffee")

    result = _run(
        tmp_path,
        state_dir,
        wiring_fn=_legacy_wiring(Counts(5, 5), Counts(5, 5)),
        update_fn=lambda *_a, **_k: dict(UPDATED),
    )

    assert result["retires_on"] == "2027-03-10"


def test_a_fresh_install_answered_all_holds_every_release_without_the_picker(tmp_path):
    """The plan's default answer is "all"."""
    stack, legacy = _fresh(tmp_path)

    _run(
        tmp_path,
        stack.state_dir,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
        releases="all",
        choose_releases=_never,
    )

    held = state_mod.load(stack.state_dir).held
    assert {n: h.mode for n, h in held.items()} == {"a": "follow-current", "b": "pinned"}


# --- R84: the releases a fresh install chose survive an interruption ---


def interrupted(w, name):
    """``w`` (a release wiring), where fetching ``name`` is interrupted (Ctrl-C, a timeout)."""

    def client_for(entry):
        if entry.name == name:
            raise KeyboardInterrupt
        return w.client_for(entry)

    return dataclasses.replace(w, client_for=client_for)


def _still_to_add(state_dir):
    from installer import pending_adds

    return pending_adds.read(state_dir)


def _killed_on(tmp_path, stack, legacy, name, **kw):
    with pytest.raises(KeyboardInterrupt):
        _run(
            tmp_path / "killed",
            stack.state_dir,
            wiring_fn=legacy,
            release_wiring_fn=lambda: interrupted(wiring(stack), name),
            **kw,
        )


def test_a_fresh_install_records_the_releases_still_to_add_as_it_goes(tmp_path):
    stack, legacy = _fresh(tmp_path)

    _killed_on(tmp_path, stack, legacy, "b")

    assert list(state_mod.load(stack.state_dir).held) == ["a"]
    assert _still_to_add(stack.state_dir) == ["b"]


def test_a_fresh_install_killed_on_its_first_add_has_recorded_every_choice(tmp_path):
    stack, legacy = _fresh(tmp_path)

    _killed_on(tmp_path, stack, legacy, "a")

    assert _still_to_add(stack.state_dir) == ["a", "b"]


def test_the_run_after_an_interrupted_fresh_install_adds_the_rest_without_a_proposal(tmp_path):
    stack, legacy = _fresh(tmp_path)
    _killed_on(tmp_path, stack, legacy, "b")

    result = _run(tmp_path / "next", stack.state_dir, release_wiring_fn=lambda: wiring(stack))

    rows = {r["release"]: r for r in result["releases"]["outcomes"]}
    assert (rows["b"]["outcome"], rows["b"]["mode"]) == ("added", "pinned")
    assert [p for p in result["releases"]["proposals"] if p["release"] == "b"] == []
    assert set(state_mod.load(stack.state_dir).held) == {"a", "b"}
    assert _still_to_add(stack.state_dir) == []


def test_an_install_stopped_before_anything_was_held_adds_the_recorded_choice(tmp_path):
    stack, legacy = _fresh(tmp_path)
    _killed_on(tmp_path, stack, legacy, "b", releases="b")

    result = _run(
        tmp_path / "next",
        stack.state_dir,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
        choose_releases=_never,  # the recorded choice stands: nobody is asked again
    )

    assert result["releases"]["chosen"] == ["b"]
    assert list(state_mod.load(stack.state_dir).held) == ["b"]
    assert _still_to_add(stack.state_dir) == []


def test_a_release_still_to_add_that_fails_again_stays_recorded_and_unproposed(tmp_path):
    stack, legacy = _fresh(tmp_path)
    _killed_on(tmp_path, stack, legacy, "b")
    del stack.feeds["b"]

    result = _run(tmp_path / "next", stack.state_dir, release_wiring_fn=lambda: wiring(stack))

    rows = {r["release"]: r for r in result["releases"]["outcomes"]}
    assert rows["b"]["outcome"] == "failed"
    assert rows["b"]["card"].fix_command == "embeddington releases add b"
    assert [p for p in result["releases"]["proposals"] if p["release"] == "b"] == []
    assert _still_to_add(stack.state_dir) == ["b"]


def test_a_release_still_to_add_that_the_feed_stopped_offering_is_forgotten_and_said(tmp_path):
    from installer import pending_adds

    stack = sized_stack(tmp_path, "a")
    pending_adds.write(stack.state_dir, ["zz"])

    result = _run(tmp_path, stack.state_dir, release_wiring_fn=lambda: wiring(stack))

    assert any(
        w.startswith("zz was chosen when this install was set up, but the feed no longer offers")
        for w in result["releases"]["warnings"]
    )
    assert _still_to_add(stack.state_dir) == []


@pytest.mark.parametrize(
    "stop",
    [rel_errors.InstallBusy(), rel_errors.MigrateUnfinished()],
    ids=["busy", "migrate-unfinished"],
)
def test_an_update_whose_still_to_add_adds_cant_start_keeps_the_updates_result(tmp_path, stop):
    """NB4: the update itself went through; a change that holds the install (or an unfinished
    migrate) stops only the adds of the releases still to add, which wait for the next run.
    The update's outcomes, proposals and notes are still returned."""
    stack = sized_stack(tmp_path, "a")
    from installer import pending_adds

    pending_adds.write(stack.state_dir, ["b"])
    w = wiring(stack)

    def blocked(entry):  # b's add is the first to meet it; a's update goes through
        if entry.name == "b":
            raise stop
        return w.client_for(entry)

    result = _run(
        tmp_path,
        stack.state_dir,
        release_wiring_fn=lambda: dataclasses.replace(w, client_for=blocked),
    )

    rows = {r["release"]: r for r in result["releases"]["outcomes"]}
    assert set(rows) == {"a"} and rows["a"]["outcome"] in ("up-to-date", "updated")
    (note,) = [w for w in result["releases"]["warnings"] if "still to add" in w]
    assert "b" in note and "next run" in note
    assert [p for p in result["releases"]["proposals"] if p["release"] == "b"] == []
    assert _still_to_add(stack.state_dir) == ["b"]


def test_a_record_of_the_releases_still_to_add_that_cant_be_written_is_a_note(
    tmp_path, monkeypatch
):
    from installer import pending_adds

    def unwritable(*_a):
        raise PermissionError("read-only state folder")

    monkeypatch.setattr(pending_adds, "write", unwritable)
    stack, legacy = _fresh(tmp_path)

    result = _run(
        tmp_path, stack.state_dir, wiring_fn=legacy, release_wiring_fn=lambda: wiring(stack)
    )

    assert set(state_mod.load(stack.state_dir).held) == {"a", "b"}
    assert (
        result["releases"]["warnings"].count(
            "The releases still to add couldn't be recorded (PermissionError); if this run stops "
            "part way, the next one won't know them."
        )
        == 1
    )


# --- R88: a failed add's card, by the card's own flag, never by its words ---


@pytest.mark.parametrize(
    "exc, fix_command, words",
    [
        (
            urllib.error.URLError("no route to host"),
            "embeddington releases add b",
            "The command to run again is embeddington releases add b. ",
        ),
        (
            lexical_index.LexicalIndexError("filename index create failed"),
            "embeddington bundle",
            "The command to run again is embeddington releases add b. ",
        ),
        (
            RuntimeError("nobody expected this"),
            "embeddington bundle",
            " Then add it with: embeddington releases add b",
        ),
    ],
    ids=["download", "stores", "unexpected"],
)
def test_a_failed_adds_card_says_how_to_add_it_and_keeps_a_report_first(
    tmp_path, monkeypatch, exc, fix_command, words
):
    from consumer.releases import add as add_mod

    real = add_mod.add_release

    def add(entry, **kw):
        if entry.name == "b":
            raise exc
        return real(entry, **kw)

    monkeypatch.setattr(add_mod, "add_release", add)
    stack, legacy = _fresh(tmp_path)

    result = _run(
        tmp_path, stack.state_dir, wiring_fn=legacy, release_wiring_fn=lambda: wiring(stack)
    )

    card = {r["release"]: r for r in result["releases"]["outcomes"]}["b"]["card"]
    assert card.friendly.startswith("b wasn't added: ")
    assert words in card.fix
    assert card.fix_command == fix_command


def test_every_card_that_says_run_the_same_command_again_carries_the_rerun_flag():
    """R88: the flag, not the words, decides; this keeps the two in step for every card."""
    from installer.engine import release_cards

    rules = {rule.build: rule for rule in release_cards._RULES}
    assert len(rules) > 20  # every card's builder, not a vacuous few
    for build, rule in rules.items():
        card = build(rule.code, _AnyError("x"), None)
        assert card.rerun == ("same command again" in card.fix), build.__name__


class _AnyError(Exception):
    """Stands in for any error a card reads: sizes are numbers, every other field is "x"."""

    needed, free = 10, 1

    def __getattr__(self, name):
        return "x"


def test_a_cards_rerun_flag_survives_the_note_a_change_adds():
    from installer.engine import release_cards

    exc = urllib.error.URLError("no route to host")
    exc.add_note("Everything was put back.")
    card = release_cards.release_error(exc)
    assert card.rerun and card.friendly.endswith("Everything was put back.")


def test_the_retirement_files_name_is_written_once_in_consumer():
    """R90: consumer names the file it writes; the installer imports that name."""
    from pathlib import Path

    from consumer import updater

    root = Path(import_step.__file__).resolve().parent.parent
    sources = [*(root / "consumer").rglob("*.py"), *(root / "installer").rglob("*.py")]
    named = [p.relative_to(root) for p in sources if '"legacy_retires_on"' in p.read_text()]
    assert named == [Path("consumer/updater.py")]
    assert updater.RETIRES_ON_FILE == "legacy_retires_on"


@pytest.mark.parametrize("held", [True, False])
def test_a_failed_legacy_releases_write_says_the_claude_tools_need_no_restart(
    tmp_path, monkeypatch, capsys, held
):
    """The MCP re-reads mcp/.env on its next call, so the fix needs no restart."""

    def refuse(*_a, **_k):
        raise OSError("read-only file system")

    monkeypatch.setattr(import_step.env_file, "set_key", refuse)
    monkeypatch.setattr(import_step.env_file, "remove_key", refuse)
    import_step.persist_legacy_releases(tmp_path, held)
    err = capsys.readouterr().err
    assert "could not update EMBEDDINGTON_LEGACY_RELEASES" in err
    assert "read-only file system" in err
    assert "the Claude tools pick it up on their next search, with no restart" in err
    assert "Restart" not in err


def test_bookkeeping_in_an_mcp_env_that_is_not_text_is_a_warning(tmp_path, capsys):
    """Both writes promise never to be fatal: the data is already in."""
    (tmp_path / "mcp").mkdir()
    env = tmp_path / "mcp" / ".env"
    env.write_bytes(b"# caf\xe9\n")
    import_step.persist_legacy_releases(tmp_path, True)
    import_step._persist_kg_schema(tmp_path, "v3")
    said = capsys.readouterr().err
    assert "EMBEDDINGTON_LEGACY_RELEASES" in said and "EMBEDDINGTON_KG_SCHEMA" in said
    assert env.read_bytes() == b"# caf\xe9\n"


# --- only a held install or an unfinished migrate means "waiting" (issue 210) ---


def test_an_error_that_is_not_a_wait_fails_the_adds_and_keeps_the_updates_result(
    tmp_path, monkeypatch
):
    from consumer.releases import update as update_mod
    from installer import pending_adds

    stack = sized_stack(tmp_path, "a")
    pending_adds.write(stack.state_dir, ["a", "b"])  # a landed, but the record wasn't updated
    real_update, real_load = update_mod.update_releases, state_mod.load

    def then_unreadable(**kw):
        """The update goes through; the next read of the release state doesn't."""
        run = real_update(**kw)
        reads = iter([rel_errors.ReleaseStateError("releases/state.json is damaged")])

        def load(state_dir):
            for failure in reads:
                raise failure
            return real_load(state_dir)

        monkeypatch.setattr(release_import.release_state, "load", load)
        return run

    monkeypatch.setattr(update_mod, "update_releases", then_unreadable)
    result = _run(tmp_path, stack.state_dir, release_wiring_fn=lambda: wiring(stack))

    rows = {r["release"]: r for r in result["releases"]["outcomes"]}
    assert rows["a"]["outcome"] in ("up-to-date", "updated")
    assert rows["b"]["outcome"] == "failed" and rows["b"]["card"].code == "EMB-92"
    assert "b wasn't added" in rows["b"]["card"].friendly
    assert not [w for w in result["releases"]["warnings"] if "next run" in w]
    assert [p for p in result["releases"]["proposals"] if p["release"] == "b"] == []
    assert "b" in _still_to_add(stack.state_dir)


def _also_offering_c(stack):
    """``stack`` whose index offers a third release, c (enough to try it, not to add it)."""
    doc = copy.deepcopy(fx.INDEX_DOC)
    doc["releases"].append({**doc["releases"][1], "name": "c", "label": "C"})
    stack.index = parse_index(doc)
    return stack


def test_releases_added_before_the_install_was_busy_keep_their_rows(tmp_path):
    from installer import pending_adds

    stack = _also_offering_c(sized_stack(tmp_path, "a"))
    pending_adds.write(stack.state_dir, ["zz", "b", "c"])
    w = wiring(stack)

    def blocked(entry):
        if entry.name == "c":
            raise rel_errors.InstallBusy()
        return w.client_for(entry)

    result = _run(
        tmp_path,
        stack.state_dir,
        release_wiring_fn=lambda: dataclasses.replace(w, client_for=blocked),
    )

    rows = {r["release"]: r for r in result["releases"]["outcomes"]}
    assert set(rows) == {"a", "b"} and rows["b"]["outcome"] == "added"
    (note,) = [w for w in result["releases"]["warnings"] if "still to add" in w]
    assert "(c)" in note
    assert any(w.startswith("zz was chosen") for w in result["releases"]["warnings"])
    assert not [p for p in result["releases"]["proposals"] if p["release"] in ("b", "c")]
    assert _still_to_add(stack.state_dir) == ["c"]


def test_a_release_that_failed_before_the_install_was_busy_is_not_also_waiting(tmp_path):
    from installer import pending_adds

    stack = _also_offering_c(sized_stack(tmp_path, "a"))
    pending_adds.write(stack.state_dir, ["b", "c"])
    w = wiring(stack)

    def blocked(entry):
        if entry.name == "b":
            raise urllib.error.URLError("no route to host")
        if entry.name == "c":
            raise rel_errors.InstallBusy()
        return w.client_for(entry)

    result = _run(
        tmp_path,
        stack.state_dir,
        release_wiring_fn=lambda: dataclasses.replace(w, client_for=blocked),
    )
    rows = {r["release"]: r for r in result["releases"]["outcomes"]}
    assert rows["b"]["outcome"] == "failed"
    (note,) = [w for w in result["releases"]["warnings"] if "still to add" in w]
    assert "(c)" in note


def test_a_fresh_install_that_finds_the_install_busy_still_stops_with_its_card(tmp_path):
    stack, legacy = _fresh(tmp_path)
    w = wiring(stack)

    def blocked(entry):
        if entry.name == "b":
            raise rel_errors.InstallBusy()
        return w.client_for(entry)

    with pytest.raises(SetupError) as exc:
        _run(
            tmp_path,
            stack.state_dir,
            wiring_fn=legacy,
            release_wiring_fn=lambda: dataclasses.replace(w, client_for=blocked),
        )
    assert exc.value.code == "EMB-94"


# --- a release whose data is gone from the stores (#266) ---


def _emptied_stack(tmp_path, *gone):
    stack = sized_stack(tmp_path, "a", "b")
    points = stack.qclient.points
    for key in [k for k, p in points.items() if p["payload"]["release"] in gone]:
        del points[key]
    return stack


def _rows(result):
    return [(r["release"], r["outcome"], r["emptied"]) for r in result["releases"]["outcomes"]]


def test_an_import_fills_an_emptied_release_only_when_it_may(tmp_path):
    stack = _emptied_stack(tmp_path, "a")
    empty = stack.docs()

    said = console()
    result = _run(tmp_path, stack.state_dir, release_wiring_fn=lambda: wiring(stack), console=said)
    assert _rows(result) == [("a", "failed", True), ("b", "up-to-date", False)]
    assert [(p["kind"], p["release"]) for p in result["releases"]["proposals"]] == [
        ("release-readd", "a")
    ]
    card = result["releases"]["outcomes"][0]["card"]
    assert card.code == "EMB-44" and card.friendly.startswith("The data of a is gone")
    assert card.fix_command == "embeddington update" and "in a terminal" in card.fix
    assert stack.docs() == empty and "Downloading" not in said.file.getvalue()

    said, repo = console(), tmp_path / "repo"
    result = _run(
        tmp_path,
        stack.state_dir,
        release_wiring_fn=lambda: wiring(stack),
        console=said,
        repo_root=repo,
        refill=True,
    )
    assert _rows(result) == [("a", "refilled", False), ("b", "up-to-date", False)]
    text = " ".join(said.file.getvalue().split())
    assert "The data of a is gone from your stores. Downloading it again: " in text
    assert "GB" in text or "MB" in text


@pytest.mark.parametrize("why", ["disk", "download"])
def test_the_card_of_a_fill_that_failed_names_the_release_and_what_was_wrong(tmp_path, why):
    stack = _emptied_stack(tmp_path, "a")
    if why == "disk":
        stack.recorder.free = 1
    else:
        del stack.feeds["a"]

    result = _run(tmp_path, stack.state_dir, release_wiring_fn=lambda: wiring(stack), refill=True)

    assert _rows(result)[0] == ("a", "failed", True)
    card = result["releases"]["outcomes"][0]["card"]
    assert card.code == {"disk": "EMB-91", "download": "EMB-41"}[why]
    assert card.friendly.startswith("The data of a is gone from your stores, and getting it back")


@pytest.mark.parametrize("held", [("a",), ("a", "b")])
def test_an_emptied_release_the_feed_dropped_names_the_way_out(tmp_path, held):
    stack = sized_stack(tmp_path, *held)
    stack.qclient.points.clear()
    offered = [r for r in stack.index.releases if r.name != "a"]
    stack.index = dataclasses.replace(stack.index, releases=tuple(offered), current="b")
    current = state_mod.load(stack.state_dir)
    current.held["a"].mode = "pinned"
    state_mod.save(stack.state_dir, current)

    result = _run(tmp_path, stack.state_dir, release_wiring_fn=lambda: wiring(stack), refill=True)

    (row,) = [r for r in result["releases"]["outcomes"] if r["release"] == "a"]
    card = row["card"]
    assert card.code == "EMB-44" and "no longer offer" in card.friendly
    assert "embeddington releases drop a" in card.fix
    if len(held) == 1:
        assert "add another release first" in card.fix and "releases add" in card.fix
        assert card.fix_command is None
    else:
        assert "add another" not in card.fix
        assert card.fix_command == "embeddington releases drop a"


def test_the_held_releases_that_are_gone_are_found_and_unfinished_ones_left_out(tmp_path):
    stack = _emptied_stack(tmp_path, "a", "b")
    marker = state_mod.restoring_path(stack.state_dir, "b")
    marker.write_text("{}")
    gone = import_step.emptied_releases(stack.state_dir, stack.qdrant, stack.arango)
    assert gone == ("a",)
    stack.live.server_error = (503, "starting", 503)
    with pytest.raises(Exception, match="starting"):
        import_step.emptied_releases(stack.state_dir, stack.qdrant, stack.arango)


def test_no_release_is_looked_for_on_an_install_without_any(tmp_path):
    assert import_step.emptied_releases(tmp_path / "state", None, None) == ()


def test_a_damaged_release_state_is_not_a_release_that_is_gone(tmp_path):
    path = state_mod.state_path(tmp_path / "state")
    path.parent.mkdir(parents=True)
    path.write_text("{")
    assert import_step.emptied_releases(tmp_path / "state", None, None) == ()
