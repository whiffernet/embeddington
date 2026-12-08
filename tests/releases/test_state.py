"""Tests for the per-install release state: what an install holds, and its search default."""

import json
import os
import stat
from pathlib import Path

import pytest

from consumer.releases import errors
from consumer.releases import state as st
from consumer.releases.index import ReleaseEntry, ReleaseIndex
from embeddington.errors import ManifestError


def _entry(name, status, frozen_on=None):
    return ReleaseEntry(
        name=name,
        label=name.title(),
        status=status,
        feed_tag=f"feed-{name}",
        baseline_size_bytes=1,
        disk_estimate_bytes=2,
        frozen_on=frozen_on,
    )


def _index(*names_status):
    entries = tuple(_entry(n, s, "2026-01-01" if s == "frozen" else None) for n, s in names_status)
    current = next(e.name for e in entries if e.status == "current")
    return ReleaseIndex(schema_version="1.0", current=current, releases=entries)


# Newest first, as published.
INDEX = _index(("brazil", "current"), ("australia", "frozen"), ("zurich", "frozen"))


def _held(*names):
    return {n: st.HeldRelease(name=n, mode="follow-current", cursor=None) for n in names}


def test_round_trip_and_mode(tmp_path):
    state = st.ReleaseState(
        default_release="australia",
        held={
            "australia": st.HeldRelease(
                name="australia",
                mode="pinned",
                cursor="abc",
                last_update={"at": "t", "outcome": "ok", "applied": 3},
            ),
            "brazil": st.HeldRelease(name="brazil", mode="follow-current", cursor=None),
        },
        migrated_at="2026-12-07T00:00:00Z",
        migrate_backup="/x/backup",
    )
    st.save(tmp_path, state)
    path = st.state_path(tmp_path)
    assert path == tmp_path / "releases" / "state.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert st.load(tmp_path) == state
    assert not list(path.parent.glob("*.tmp"))


def test_save_sorts_keys(tmp_path):
    st.save(tmp_path, st.ReleaseState(held=_held("zurich", "australia")))
    text = st.state_path(tmp_path).read_text()
    assert text.index('"australia"') < text.index('"zurich"')


def test_load_absent_is_none(tmp_path):
    assert st.load(tmp_path) is None


def test_load_refuses_unknown_schema(tmp_path):
    st.save(tmp_path, st.ReleaseState(held=_held("brazil")))
    path = st.state_path(tmp_path)
    doc = json.loads(path.read_text())
    doc["schema"] = 2
    path.write_text(json.dumps(doc))
    with pytest.raises(ManifestError):
        st.load(tmp_path)


@pytest.mark.parametrize("text", ["{not json", "[]", ""])
def test_load_refuses_unreadable(tmp_path, text):
    path = st.state_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(text)
    with pytest.raises(ManifestError):
        st.load(tmp_path)


def test_load_refuses_bad_mode(tmp_path):
    st.save(tmp_path, st.ReleaseState(held=_held("brazil")))
    path = st.state_path(tmp_path)
    doc = json.loads(path.read_text())
    doc["held"]["brazil"]["mode"] = "sideways"
    path.write_text(json.dumps(doc))
    with pytest.raises(ManifestError):
        st.load(tmp_path)


def test_save_refuses_default_not_held(tmp_path):
    state = st.ReleaseState(default_release="australia", held=_held("brazil"))
    with pytest.raises(ManifestError):
        st.save(tmp_path, state)
    assert not st.state_path(tmp_path).exists()


def test_load_refuses_default_not_held(tmp_path):
    path = st.state_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"schema": 1, "default_release": "australia", "held": {}, "migrated_at": None})
    )
    with pytest.raises(ManifestError):
        st.load(tmp_path)


def test_resolve_held_current():
    state = st.ReleaseState(held=_held("brazil", "australia"))
    assert st.resolve_default(state, INDEX) == ("brazil", None)


def test_resolve_missing_current_uses_newest_held_with_note():
    state = st.ReleaseState(held=_held("zurich", "australia"))
    name, note = st.resolve_default(state, INDEX)
    assert name == "australia"
    assert note is not None and "brazil" in note


def test_resolve_named_default():
    state = st.ReleaseState(default_release="zurich", held=_held("brazil", "zurich"))
    assert st.resolve_default(state, INDEX) == ("zurich", None)


def test_resolve_unlisted_held_release_still_resolves_with_note():
    state = st.ReleaseState(default_release="legacy-x", held=_held("brazil", "legacy-x"))
    name, note = st.resolve_default(state, INDEX)
    assert name == "legacy-x"
    assert note is not None and "legacy-x" in note


def test_resolve_current_with_only_unlisted_held_falls_back_by_name():
    state = st.ReleaseState(held=_held("old-b", "old-a"))
    name, note = st.resolve_default(state, INDEX)
    assert name == "old-a"
    assert note is not None


def test_resolve_nothing_held_raises():
    with pytest.raises(ManifestError):
        st.resolve_default(st.ReleaseState(), INDEX)


def test_restoring_path(tmp_path):
    assert st.restoring_path(tmp_path, "australia") == tmp_path / "releases" / "australia.restoring"


@pytest.mark.parametrize("name", ["../x", "a/b", "", "Bad"])
def test_restoring_path_refuses_bad_name(tmp_path, name):
    with pytest.raises(ManifestError):
        st.restoring_path(tmp_path, name)


@pytest.mark.parametrize(
    ("text", "op"),
    [
        (None, None),
        ('{"op": "drop", "release": "zurich", "started_at": "now"}', "drop"),
        ('{"release": "zurich", "started_at": "now"}', "add"),
        ("{}", "add"),
        ("not json", "add"),
    ],
    ids=["none", "drop", "add", "empty", "unreadable"],
)
def test_restoring_op_says_what_left_the_marker(tmp_path, text, op):
    if text is not None:
        marker = st.restoring_path(tmp_path, "zurich")
        marker.parent.mkdir(parents=True)
        marker.write_text(text)

    assert st.restoring_op(tmp_path, "zurich") == op


def test_publish_writes_files(tmp_path):
    state = st.ReleaseState(held=_held("brazil", "australia"))
    st.publish_search_defaults(tmp_path, state, INDEX)
    assert (tmp_path / "current_release").read_text() == "brazil\n"
    assert (tmp_path / "newest_release").read_text() == "brazil\n"
    for p in (
        tmp_path / "current_release",
        tmp_path / "newest_release",
        tmp_path / "releases" / "offered.json",
    ):
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    offered = json.loads((tmp_path / "releases" / "offered.json").read_text())
    assert offered == [
        {"name": "brazil", "label": "Brazil", "status": "current", "frozen_on": None, "held": True},
        {
            "name": "australia",
            "label": "Australia",
            "status": "frozen",
            "frozen_on": "2026-01-01",
            "held": True,
        },
        {
            "name": "zurich",
            "label": "Zurich",
            "status": "frozen",
            "frozen_on": "2026-01-01",
            "held": False,
        },
    ]


def test_publish_named_default_not_reverted_by_second_call(tmp_path):
    state = st.ReleaseState(held=_held("brazil", "australia"))
    st.publish_search_defaults(tmp_path, state, INDEX)
    state.default_release = "australia"
    st.publish_search_defaults(tmp_path, state, INDEX)
    st.publish_search_defaults(tmp_path, state, INDEX)
    assert (tmp_path / "current_release").read_text() == "australia\n"
    assert (tmp_path / "newest_release").read_text() == "brazil\n"


def test_publish_leaves_no_tmp_files(tmp_path):
    st.publish_search_defaults(tmp_path, st.ReleaseState(held=_held("brazil")), INDEX)
    assert not list(tmp_path.rglob("*.tmp"))


def test_failed_write_cleans_up_tmp_and_keeps_original(tmp_path, monkeypatch):
    st.save(tmp_path, st.ReleaseState(held=_held("brazil")))
    path = st.state_path(tmp_path)
    before = path.read_text()

    def boom(src, dst):
        raise OSError("disk gone")

    monkeypatch.setattr(st.os, "replace", boom)
    with pytest.raises(OSError, match="disk gone"):
        st.save(tmp_path, st.ReleaseState(held=_held("brazil", "australia")))
    assert not list(path.parent.glob("*.tmp"))
    assert path.read_text() == before


def test_publish_writes_search_default_last(tmp_path, monkeypatch):
    written = []
    real = st._atomic_write

    def spy(path, text):
        written.append(path.name)
        real(path, text)

    monkeypatch.setattr(st, "_atomic_write", spy)
    st.publish_search_defaults(tmp_path, st.ReleaseState(held=_held("brazil")), INDEX)
    assert written == ["offered.json", "newest_release", "current_release"]


def test_undo_started_round_trips_and_an_older_file_loads_it_as_none(tmp_path):
    stamp = "2026-12-07T12:00:00+00:00"
    st.save(
        tmp_path,
        st.ReleaseState(held=_held("brazil"), migrate_backup="migrate-x", undo_started=stamp),
    )
    path = st.state_path(tmp_path)
    doc = json.loads(path.read_text())
    assert doc["undo_started"] == stamp
    assert st.load(tmp_path).undo_started == stamp

    del doc["undo_started"]  # a file written before the field existed
    path.write_text(json.dumps(doc))
    assert st.load(tmp_path).undo_started is None

    doc["undo_started"] = 5
    path.write_text(json.dumps(doc))
    with pytest.raises(ManifestError):
        st.load(tmp_path)


def test_save_syncs_the_file_before_the_rename_and_the_folder_after(tmp_path, monkeypatch):
    events = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        info = os.fstat(fd)
        events.append(("fsync", "folder" if stat.S_ISDIR(info.st_mode) else "file", info.st_ino))
        real_fsync(fd)

    def replace(src, dst):
        events.append(("replace", Path(src).name, Path(dst).name))
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)

    path = st.state_path(tmp_path)
    for _ in range(2):  # every save, not only the first
        events.clear()
        st.save(tmp_path, st.ReleaseState(held=_held("brazil")))
        assert events == [
            ("fsync", "file", path.stat().st_ino),  # the file that was renamed into place
            ("replace", "state.json.tmp", "state.json"),
            ("fsync", "folder", path.parent.stat().st_ino),
        ]


# --- final review: a damaged state file has its own error (R53) ---


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        "[]",
        "",
        '{"schema": 2}',
        '{"schema": 1, "held": []}',
        '{"schema": 1, "held": {"brazil": {"name": "brazil"}}}',
        '{"schema": 1, "held": {"brazil": {"name": "brazil", "mode": "sideways"}}}',
        '{"schema": 1, "default_release": "australia", "held": {}}',
    ],
    ids=[
        "bad-json",
        "not-an-object",
        "empty",
        "unknown-schema",
        "held-not-an-object",
        "held-without-mode",
        "bad-mode",
        "default-not-held",
    ],
)
def test_a_damaged_state_file_raises_its_own_error(tmp_path, text):
    path = st.state_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(text)

    with pytest.raises(errors.ReleaseStateError) as caught:
        st.load(tmp_path)

    assert isinstance(caught.value, ManifestError)  # existing callers still catch it


def test_saving_an_invalid_state_is_not_a_damaged_file(tmp_path):
    state = st.ReleaseState(default_release="australia", held=_held("brazil"))

    with pytest.raises(ManifestError) as caught:
        st.save(tmp_path, state)

    assert not isinstance(caught.value, errors.ReleaseStateError)


# --- final review: locked edits of the default and of a release's mode (R56) ---


def _saved(tmp_path, *names, **kw):
    st.save(tmp_path, st.ReleaseState(held=_held(*names), **kw))
    return tmp_path


def _files(tmp_path):
    return {
        str(p.relative_to(tmp_path)): p.read_bytes()
        for p in sorted(tmp_path.rglob("*"))
        if p.is_file() and p.name != "install.lock"
    }


def test_set_default_names_a_held_release_and_publishes_it(tmp_path):
    _saved(tmp_path, "brazil", "australia")

    st.set_default(tmp_path, "australia", index=INDEX)

    assert st.load(tmp_path).default_release == "australia"
    assert (tmp_path / "current_release").read_text() == "australia\n"
    st.set_default(tmp_path, "current", index=INDEX)
    assert st.load(tmp_path).default_release == "current"
    assert (tmp_path / "current_release").read_text() == "brazil\n"


@pytest.mark.parametrize("name", ["zurich", "Bad"])
def test_set_default_refuses_a_release_not_held_and_writes_nothing(tmp_path, name):
    _saved(tmp_path, "brazil")
    before = _files(tmp_path)

    with pytest.raises((errors.ReleaseNotHeld, ManifestError)):
        st.set_default(tmp_path, name, index=INDEX)

    assert _files(tmp_path) == before


def test_set_default_on_an_install_with_no_release_state_is_refused(tmp_path):
    with pytest.raises(errors.ReleaseNotHeld):
        st.set_default(tmp_path, "brazil", index=INDEX)

    assert _files(tmp_path) == {}


def test_set_mode_changes_one_release_and_publishes_nothing(tmp_path):
    _saved(tmp_path, "brazil", "australia")
    before = _files(tmp_path)

    st.set_mode(tmp_path, "australia", "pinned")

    loaded = st.load(tmp_path)
    assert (loaded.held["australia"].mode, loaded.held["brazil"].mode) == (
        "pinned",
        "follow-current",
    )
    assert set(_files(tmp_path)) == set(before)  # the state file only; no search default


def test_set_mode_refuses_a_bad_mode_or_a_release_not_held(tmp_path):
    _saved(tmp_path, "brazil")
    before = _files(tmp_path)

    with pytest.raises(ValueError, match="sideways"):
        st.set_mode(tmp_path, "brazil", "sideways")
    with pytest.raises(errors.ReleaseNotHeld):
        st.set_mode(tmp_path, "zurich", "pinned")

    assert _files(tmp_path) == before


@pytest.mark.parametrize("edit", ["default", "mode"])
def test_the_state_edits_wait_for_no_one_and_refuse_while_another_change_runs(tmp_path, edit):
    from tests.releases import fixtures as fx

    _saved(tmp_path, "brazil", "australia")
    before = _files(tmp_path)

    with fx.lock_held_by_another_process(tmp_path):
        with pytest.raises(errors.InstallBusy):
            if edit == "default":
                st.set_default(tmp_path, "australia", index=INDEX)
            else:
                st.set_mode(tmp_path, "australia", "pinned")

    assert _files(tmp_path) == before


@pytest.mark.parametrize("unfinished", ["migrate", "undo"])
@pytest.mark.parametrize("edit", ["default", "mode"])
def test_the_state_edits_refuse_an_unfinished_migrate_or_undo(tmp_path, edit, unfinished):
    extra = {"migrate_backup": "backup-1"}
    if unfinished == "undo":
        extra = {"migrate_backup": "backup-1", "migrated_at": "then", "undo_started": "now"}
    _saved(tmp_path, "brazil", "australia", **extra)
    before = _files(tmp_path)

    with pytest.raises(errors.MigrateUnfinished):
        if edit == "default":
            st.set_default(tmp_path, "australia", index=INDEX)
        else:
            st.set_mode(tmp_path, "australia", "pinned")

    assert _files(tmp_path) == before


# --- PR 190's final review, carried over: markers of releases not held (R63) ---


def test_partial_releases_not_held_names_every_unheld_release_whose_add_did_not_finish(tmp_path):
    """A drop saves the state only once the release is gone from both stores, so a drop marker
    on a release the state does not hold never means data is left (R67); an add's can."""
    for name in ("c", "a", "b"):
        marker = st.restoring_path(tmp_path, name)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('{"op": "drop"}\n' if name == "c" else "{}\n")
    (tmp_path / "releases" / "e.restoring").write_text("half a marker")  # unreadable: an add's
    (tmp_path / "releases" / "Not_A_Release.restoring").write_text("{}\n")
    (tmp_path / "releases" / "d.restoring").mkdir()  # not a marker file
    held = st.ReleaseState(held={"a": st.HeldRelease("a", "pinned")})

    assert st.partial_releases_not_held(tmp_path, held) == ["b", "e"]  # adds' markers, not c's
    assert st.partial_releases_not_held(tmp_path, None) == ["a", "b", "e"]
    assert st.partial_releases_not_held(tmp_path / "elsewhere", held) == []
