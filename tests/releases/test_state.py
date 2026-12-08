"""Tests for the per-install release state: what an install holds, and its search default."""

import json
import os
import stat
from pathlib import Path

import pytest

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
