"""Tests for moving a single-release install onto per-release feeds, and undoing that move.

A legacy (v4) install here is a ``Stack`` whose stores already hold one corpus with no release
tags, a legacy ``.cursor`` and a ``current_release`` file. Every op that would reach a store's
HTTP API, a container runtime or the network is a recording double (``MigrateFakes``) acting on
the stack's fake stores; the dump double writes and reads the real arangodump layout (gzipped
data files), so the backup's document count runs the real counting code. Nothing here starts a
process.
"""

import copy
import fcntl
import gzip
import hashlib
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from qdrant_client import models as qmodels

from consumer import release_client, restore_ops, updater, writers
from consumer.cursor_store import read_cursor
from consumer.releases import add as add_mod
from consumer.releases import errors, state
from consumer.releases import migrate as migrate_mod
from consumer.releases.drop import backups_dir, drop_release
from consumer.releases.index import feed_client, parse_index
from consumer.releases.lock import install_lock_path
from consumer.releases.stores import ReleaseCounts
from consumer.releases.update import update_releases
from embeddington.apply.schema_names import resolve_schema_names
from embeddington.format import bundle as bundle_mod
from embeddington.format import records
from embeddington.format.manifest import sha256_file
from tests.releases import fixtures as fx
from tests.releases.test_stores import _fake_pair, _real_pair

LEGACY_HEAD = "v4-head"
BACKUP = "migrate-2026-12-07T12-00-00+00-00"
V2, V3 = resolve_schema_names("v2"), resolve_schema_names("v3")
WIPE = [
    ("drop_kg", V2["graph"]),
    ("drop_kg", V3["graph"]),
    ("drop_view", V2["search_view"]),
    ("drop_view", V3["search_view"]),
    ("qdrant.delete_collection",),
]
BACKUP_CALLS = {"snapshot", "dump"}


class Killed(BaseException):
    """Stands in for the process being killed: nothing in the engine handles it."""


# --- a legacy install ---


def legacy_stack(root: Path, *, schema: str = "v3") -> fx.Stack:
    """A single-release install: one corpus in the stores, a legacy cursor, a current_release.

    Its documents carry no release tags, as a v4 feed writes them. ``schema`` picks the KG
    collections they live in.
    """
    stack = fx.Stack(root)
    _put_legacy_kg(stack, schema)
    stack.qclient.exists = True
    stack.qclient.vector_params = {"size": fx.SIZE, "distance": qmodels.Distance.COSINE}
    stack.qclient.points = {
        f"legacy-{n}": {
            "vector": [0.1 * n, 0.2, 0.3, 0.4],
            "payload": {"filename": f"doc{n}.md", "release": "pdf-legacy", "text": f"chunk {n}"},
        }
        for n in (1, 2, 3)
    }
    stack.state_dir.mkdir(parents=True, exist_ok=True)
    (stack.state_dir / ".cursor").write_text(LEGACY_HEAD + "\n")
    (stack.state_dir / "current_release").write_text("pdf-legacy\n")
    return stack


def _put_legacy_kg(stack: fx.Stack, schema: str) -> None:
    """Three untagged entities and two edges in ``schema``'s two KG collections."""
    names = resolve_schema_names(schema)
    ents, rels = names["entities"], names["relationships"]
    stack.live.db_exists = True
    stack.live.collections[ents] = {
        k: {"_key": k, "_id": f"{ents}/{k}", "_rev": f"_l{k}", "name": k, "type": "Thing"}
        for k in ("L1", "L2", "L3")
    }
    stack.live.collections[rels] = {
        k: {
            "_key": k,
            "_id": f"{rels}/{k}",
            "_rev": f"_l{k}",
            "_from": f"{ents}/{a}",
            "_to": f"{ents}/{b}",
            "predicate": "USES",
        }
        for k, a, b in (("LR1", "L1", "L2"), ("LR2", "L2", "L3"))
    }


def _md5(name: str) -> str:
    return hashlib.md5(name.encode("utf-8")).hexdigest()


def write_dump(dest: Path, db, views, *, short: str | None = None) -> None:
    """Write ``db`` the way arangodump 3.12 does: a structure file and a gzipped data file each.

    ``short`` names a collection whose data file loses its last document.
    """
    dest.mkdir(parents=True, exist_ok=True)
    meta = {"database": fx.LIVE_DB, "useEnvelope": False, "useVPack": False}
    (dest / "dump.json").write_text(json.dumps(meta))
    for name, docs in sorted(db.collections.items()):
        stem = f"{name}_{_md5(name)}"
        kind = 3 if name.startswith("relationships") else 2
        structure = {"indexes": [], "parameters": {"name": name, "type": kind}}
        (dest / f"{stem}.structure.json").write_text(json.dumps(structure))
        rows = [docs[k] for k in sorted(docs)]
        if name == short:
            rows = rows[:-1]
        with gzip.open(dest / f"{stem}.data.json.gz", "wt", encoding="utf-8") as fh:
            for doc in rows:
                fh.write(json.dumps(doc, sort_keys=True) + "\n")
    for view in sorted(views):
        doc = {"name": view, "type": "arangosearch", "links": {}}
        (dest / f"{view}.view.json").write_text(json.dumps(doc))


def read_dump(dump_dir: Path) -> tuple[dict, set]:
    """Read a dump written by ``write_dump`` (or arangodump) back: collections and views."""
    collections = {}
    for structure in dump_dir.glob("*.structure.json"):
        name = json.loads(structure.read_text())["parameters"]["name"]
        stem = structure.name[: -len(".structure.json")]
        docs = {}
        for path in dump_dir.glob(f"{stem}*.data.json*"):
            opener = gzip.open if path.suffix == ".gz" else open
            with opener(path, "rt", encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        doc = json.loads(line)
                        docs[doc["_key"]] = doc
        collections[name] = docs
    views = {json.loads(v.read_text())["name"] for v in dump_dir.glob("*.view.json")}
    return collections, views


class MigrateFakes:
    """Recording doubles for every migrate and undo op, acting on a Stack's fake stores.

    Every call goes into the stack's one call log (``stack.recorder.calls``), next to the
    add's own ops, so the order across the backup, the wipe and the adds can be checked. The
    live Qdrant writer is wrapped so its writes (``delete_collection`` among them) are logged
    as ``("qdrant.<method>",)``. ``hooks[name]`` runs before the op of that name.
    """

    def __init__(self, stack: fx.Stack, *, views=(V3["search_view"],)):
        self.stack = stack
        self.calls = stack.recorder.calls
        self.views = set(views)
        self.hooks: dict = {}
        self.dump_short: str | None = None  # a collection whose dump loses a document
        self.restore_short: str | None = None  # a collection whose restore loses a document
        self.snapshot_mismatch = False  # the snapshot op finds Qdrant's checksum wrong
        self.qdrant = fx.GuardedWriter(stack.qdrant, lambda name: self._call(f"qdrant.{name}"))

    def _call(self, name, *args):
        self.calls.append((name, *args))
        hook = self.hooks.get(name)
        if hook is not None:
            hook(name, *args)

    def snapshot(self, dest):
        self._call("snapshot")
        q = self.stack.qclient
        path = Path(dest) / restore_ops.SNAPSHOT_FILE
        body = {
            "exists": q.exists,
            "size": q.vector_params["size"],
            "distance": str(qmodels.Distance(q.vector_params["distance"]).value),
            "points": q.points,
        }
        path.write_bytes(json.dumps(body, sort_keys=True).encode("utf-8"))
        if self.snapshot_mismatch:
            path.unlink()  # as the real op does before it raises
            raise restore_ops.SnapshotChecksumError("technology")
        return path

    def dump(self, dest):
        self._call("dump")
        write_dump(Path(dest), self.stack.live, self.views, short=self.dump_short)
        return Path(dest)

    def kg_counts(self):
        live = self.stack.live
        if not live.db_exists:
            return {}
        ours = {n for g in (V2, V3) for n in (g["entities"], g["relationships"])}
        return {n: len(live.collections[n]) for n in sorted(ours) if n in live.collections}

    def drop_kg(self, names):
        self._call("drop_kg", names["graph"])
        for name in (names["entities"], names["relationships"]):
            self.stack.live.collections.pop(name, None)

    def drop_view(self, view):
        self._call("drop_view", view)
        self.views.discard(view)

    def restore_qdrant(self, path):
        self._call("restore_qdrant")
        body = json.loads(Path(path).read_bytes())
        q = self.stack.qclient
        q.exists = body["exists"]
        q.vector_params = {"size": body["size"], "distance": qmodels.Distance(body["distance"])}
        q.points = body["points"]

    def restore_arango(self, dump_dir):
        self._call("restore_arango")
        collections, views = read_dump(Path(dump_dir))
        live = self.stack.live
        live.db_exists = True
        for name, docs in collections.items():
            if name == self.restore_short:
                docs.pop(sorted(docs)[-1])
            live.collections[name] = docs
        self.views |= views

    def ensure_named_graph(self, names):
        self._call("ensure_graph", names["graph"])

    def live_qdrant(self):
        return self.qdrant

    def ops(self) -> migrate_mod.MigrateOps:
        return migrate_mod.MigrateOps(
            snapshot_qdrant=self.snapshot,
            dump_arango=self.dump,
            kg_counts=self.kg_counts,
            drop_kg=self.drop_kg,
            drop_view=self.drop_view,
            restore_qdrant=self.restore_qdrant,
            restore_arango=self.restore_arango,
            ensure_named_graph=self.ensure_named_graph,
            live_qdrant=self.live_qdrant,
            add=self.stack.recorder.ops(),
        )


def _migrate(stack, fakes, choices=("a", "b"), *, now=fx.NOW, arango=None, legacy_cursor=None):
    return migrate_mod.migrate(
        list(choices),
        index=stack.index,
        client_for=lambda entry: feed_client(stack.fetcher(), fx.REPO, entry),
        endpoints=fx.ENDPOINTS,
        qdrant=fakes.qdrant,
        arango=arango or stack.arango,
        state_dir=stack.state_dir,
        work_dir=stack.work_dir,
        legacy_cursor=legacy_cursor or stack.state_dir / ".cursor",
        now=lambda: now,
        ops=fakes.ops(),
    )


def _undo(stack, fakes):
    migrate_mod.undo_migrate(state_dir=stack.state_dir, endpoints=fx.ENDPOINTS, ops=fakes.ops())


def _fresh(root, choices=("a", "b")):
    """A fresh install that adds the same releases: the current one follows, the rest pinned."""
    stack = fx.Stack(root)
    results = [
        stack.add(name, mode="follow-current" if name == stack.index.current else "pinned")
        for name in choices
    ]
    return stack, results


def _stores(stack):
    """Every byte of both live stores."""
    return stack.snapshot()[:5]


def _files(stack):
    """Every file under the state dir except the migrate backups (kept after an undo)."""
    return {k: v for k, v in stack.snapshot()[5].items() if not k.startswith("releases/backups/")}


def _backups(stack):
    folder = backups_dir(stack.state_dir)
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def _names(calls):
    return [c[0] for c in calls]


def _at(delta: timedelta) -> str:
    return (datetime.fromisoformat(fx.NOW) + delta).isoformat()


def _lock_is_held(state_dir) -> bool:
    """Whether another open of the lock file is refused, i.e. some holder has the lock now.

    A second ``open`` is a second open file description, so ``flock`` on it conflicts with
    the engine's lock even inside this process: no child process is needed.
    """
    fd = os.open(install_lock_path(state_dir), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _kill_once(fakes, name):
    """Make the op ``name`` raise ``Killed`` the first time it is called."""

    def hook(*_):
        del fakes.hooks[name]
        raise Killed(name)

    fakes.hooks[name] = hook


# --- the brief's tests ---


@pytest.mark.parametrize("schema", ["v3", "v2"])
def test_migrate_ends_with_the_same_counts_as_a_fresh_install_of_the_same_releases(
    tmp_path, schema
):
    stack = legacy_stack(tmp_path / "legacy", schema=schema)
    fakes = MigrateFakes(stack, views=(resolve_schema_names(schema)["search_view"],))
    fresh, fresh_results = _fresh(tmp_path / "fresh")

    results = _migrate(stack, fakes)

    assert results == fresh_results
    assert stack.docs() == fresh.docs()
    assert set(stack.live.collections) == {fx.ENTITIES, fx.RELATIONSHIPS}  # no legacy left
    assert not any(p.startswith("legacy-") for p in stack.qclient.points)
    assert stack.qclient.created == fresh.qclient.created
    for name in ("a", "b"):
        assert fx.count_release(stack.qdrant, stack.arango, name) == fx.count_release(
            fresh.qdrant, fresh.arango, name
        )
    done = state.load(stack.state_dir)
    assert done.held == state.load(fresh.state_dir).held
    assert done.migrated_at == fx.NOW and done.migrate_backup == BACKUP
    assert not (stack.state_dir / ".cursor").exists()  # the legacy cursor goes last
    assert (stack.state_dir / "current_release").read_text() == "a\n"


def test_migrate_backs_up_before_it_changes_anything(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    stores_before = _stores(stack)
    cursor_before = (stack.state_dir / ".cursor").read_bytes()
    seen = {}

    def at_the_first_change(*_):
        if not seen:
            seen["state"] = state.load(stack.state_dir)
            seen["stores"] = _stores(stack)
            seen["backups"] = _backups(stack)

    fakes.hooks["drop_kg"] = at_the_first_change
    _migrate(stack, fakes)

    # The backup's two ops come first; the wipe comes next, and nothing else before it.
    assert fakes.calls[:2] == [("snapshot",), ("dump",)]
    assert fakes.calls[2:7] == WIPE
    assert not BACKUP_CALLS & set(_names(fakes.calls[2:]))
    # At the first change: the backup is published and verified, the state records it.
    assert seen["stores"] == stores_before
    assert seen["backups"] == [BACKUP]
    assert seen["state"] == state.ReleaseState(held={}, migrate_backup=BACKUP, migrated_at=None)
    folder = backups_dir(stack.state_dir) / BACKUP
    meta = json.loads((folder / "backup.json").read_text())
    assert meta["counts"] == {"points": 3, "entities": 3, "edges": 2}
    assert meta["collection"] == fx.ENDPOINTS.collection and meta["db"] == fx.LIVE_DB
    assert meta["created"] == fx.NOW
    assert meta["snapshot_sha256"] == sha256_file(folder / restore_ops.SNAPSHOT_FILE)
    assert meta["cursor_sha256"] == hashlib.sha256(cursor_before).hexdigest()
    assert (folder / "cursor").read_bytes() == cursor_before
    assert ":" not in BACKUP


def test_migrate_refuses_an_install_that_already_holds_releases(tmp_path):
    stack = fx.Stack(tmp_path)
    stack.add("a", mode="follow-current")
    fakes = MigrateFakes(stack)
    before = stack.snapshot()
    calls = len(fakes.calls)

    with pytest.raises(errors.MigrateRefused):
        _migrate(stack, fakes, ["b"])

    assert stack.snapshot() == before
    assert fakes.calls[calls:] == []
    assert _backups(stack) == []


def test_migrate_refuses_an_install_it_already_migrated(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    _migrate(stack, fakes, ["a"])
    before = stack.snapshot()
    calls = len(fakes.calls)

    with pytest.raises(errors.MigrateRefused):
        _migrate(stack, fakes, ["a", "b"])

    assert stack.snapshot() == before
    assert fakes.calls[calls:] == []


def test_undo_migrate_restores_the_legacy_cursor_and_clears_the_state(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    stores_before, files_before = _stores(stack), _files(stack)
    _migrate(stack, fakes)
    assert _stores(stack) != stores_before

    _undo(stack, fakes)

    assert _stores(stack) == stores_before
    assert _files(stack) == files_before  # the cursor and current_release are back, no state
    assert read_cursor(stack.state_dir / ".cursor") == LEGACY_HEAD
    assert state.load(stack.state_dir) is None
    assert not (stack.state_dir / "newest_release").exists()
    assert fakes.views == {V3["search_view"]}  # the dump's view came back with it
    assert ("ensure_graph", V3["graph"]) in fakes.calls
    assert _backups(stack) == [BACKUP]  # kept: nothing is deleted on the way back


def test_migrate_reports_each_add_as_it_lands_and_not_a_failed_one(tmp_path):
    """Minor 4: ``on_added`` hears of each release once its add lands, before the next add, so
    the caller can record what the stores now hold even when a later add fails."""
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    broken = copy.deepcopy(stack.feeds["b"])
    broken.assets.pop(next(iter(broken.manifest["baselines"][-1]["assets"].values())))
    stack.set_feed(broken)
    heard = []

    def on_added(result):
        heard.append((result.release, sorted(state.load(stack.state_dir).held)))

    with pytest.raises(errors.MigrateIncomplete):
        migrate_mod.migrate(
            ["a", "b"],
            index=stack.index,
            client_for=lambda entry: feed_client(stack.fetcher(), fx.REPO, entry),
            endpoints=fx.ENDPOINTS,
            qdrant=fakes.qdrant,
            arango=stack.arango,
            state_dir=stack.state_dir,
            work_dir=stack.work_dir,
            legacy_cursor=stack.state_dir / ".cursor",
            now=lambda: fx.NOW,
            ops=fakes.ops(),
            on_added=on_added,
        )

    assert heard == [("a", ["a"])]  # a, once it was held; never b


def test_a_migrate_on_a_mac_is_not_asked_for_a_first_installs_disk(tmp_path, monkeypatch):
    """Its first add runs after the wipe: a refusal there would leave the stores empty (#224)."""
    monkeypatch.setattr(add_mod, "_on_mac", lambda: True)
    stack = legacy_stack(tmp_path)
    stack.recorder.free = max(
        e.baseline_size_bytes + e.disk_estimate_bytes for e in stack.index.releases
    )

    _migrate(stack, MigrateFakes(stack))

    assert set(state.load(stack.state_dir).held) == {"a", "b"}


def test_migrate_resumes_after_a_failed_add(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    good_b = stack.feeds["b"]
    broken = copy.deepcopy(good_b)
    broken.assets.pop(next(iter(broken.manifest["baselines"][-1]["assets"].values())))
    stack.set_feed(broken)  # b's point bundle is missing from its feed

    with pytest.raises(errors.MigrateIncomplete) as err:
        _migrate(stack, fakes)

    assert err.value.release == "b" and err.value.held == ["a"]
    assert "migrate again" in str(err.value) and "undo" in str(err.value)
    assert isinstance(err.value.__cause__, FileNotFoundError)
    half = state.load(stack.state_dir)
    assert sorted(half.held) == ["a"] and half.migrated_at is None
    assert half.migrate_backup == BACKUP
    assert (stack.state_dir / ".cursor").exists()  # still a way back

    stack.set_feed(good_b)
    calls = len(fakes.calls)
    results = _migrate(stack, fakes)

    rerun = _names(fakes.calls[calls:])
    assert not BACKUP_CALLS & set(rerun)  # no second backup
    assert not {"drop_kg", "drop_view", "qdrant.delete_collection"} & set(rerun)  # a is kept
    assert [r.release for r in results] == ["b"]
    fresh, _ = _fresh(tmp_path / "fresh")
    assert stack.docs() == fresh.docs()
    assert state.load(stack.state_dir).migrated_at == fx.NOW
    assert _backups(stack) == [BACKUP]
    assert not (stack.state_dir / ".cursor").exists()


def test_backup_is_pruned_after_14_days_and_not_before(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    _migrate(stack, fakes)
    folder = backups_dir(stack.state_dir) / BACKUP

    almost = migrate_mod.prune_migrate_backup(
        stack.state_dir, lambda: _at(timedelta(days=14, seconds=-1))
    )
    assert almost is None and folder.is_dir()
    assert state.load(stack.state_dir).migrate_backup == BACKUP

    message = migrate_mod.prune_migrate_backup(stack.state_dir, lambda: _at(timedelta(days=14)))

    assert isinstance(message, str) and "\n" not in message and BACKUP in message
    assert not folder.exists()
    after = state.load(stack.state_dir)
    assert after.migrate_backup is None and after.migrated_at == fx.NOW
    assert (
        migrate_mod.prune_migrate_backup(stack.state_dir, lambda: _at(timedelta(days=30))) is None
    )


def _v4_client(tmp_path):
    """A v4 feed one diff past LEGACY_HEAD, served by a fake fetcher."""
    recs = [
        records.header("4.0.0", LEGACY_HEAD, "v4-next", points=1, entities=0, edges=0),
        records.point_upsert("legacy-4", [0.4, 0.3, 0.2, 0.1], {"filename": "doc4.md"}),
    ]
    path = tmp_path / "v4-diff.jsonl.zst"
    bundle_mod.write_bundle(path, recs)
    manifest = {
        "schema_version": "4.0.0",
        "current_release": "pdf-legacy",
        "baselines": [
            {
                "tag": "baseline-v4",
                "head_sha": LEGACY_HEAD,
                "assets": {"qdrant": "q.zst", "arango": "a.zst"},
                "sha256": {"qdrant": "x", "arango": "y"},
            }
        ],
        "diffs": [
            {
                "prev_sha": LEGACY_HEAD,
                "head_sha": "v4-next",
                "asset": path.name,
                "sha256": sha256_file(path),
            }
        ],
    }
    base = f"https://github.com/{fx.REPO}/releases/download/diffs"
    fetcher = fx.FakeFetcher(
        {
            f"{base}/manifest.json": json.dumps(manifest).encode("utf-8"),
            f"{base}/{path.name}": path.read_bytes(),
        }
    )
    return release_client.ReleaseClient(fetcher, repo=fx.REPO)


def test_a_v4_install_behaves_as_before_until_it_migrates(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    before = stack.snapshot()

    preview = migrate_mod.preview_migrate(
        ["a"], stack.index, qdrant=stack.qdrant, arango=stack.arango
    )
    assert stack.snapshot() == before  # a preview reads only
    assert preview.legacy_counts == ReleaseCounts(points=3, entities=3, edges=2)

    result = updater.update(
        _v4_client(tmp_path),
        stack.qdrant,
        stack.arango,
        stack.state_dir / ".cursor",
        tmp_path / "w",
    )

    assert result["mode"] == "diffs" and result["applied"] == 1
    assert read_cursor(stack.state_dir / ".cursor") == "v4-next"
    assert set(stack.qclient.points) == {"legacy-1", "legacy-2", "legacy-3", "legacy-4"}
    assert (stack.state_dir / "current_release").read_text() == "pdf-legacy\n"
    assert state.load(stack.state_dir) is None
    assert not (stack.state_dir / "releases").exists()  # no release state was ever written

    _migrate(stack, fakes, ["a"])  # and the migrate backs up the cursor the update advanced
    folder = backups_dir(stack.state_dir) / BACKUP
    assert (folder / "cursor").read_text() == "v4-next"
    assert json.loads((folder / "backup.json").read_text())["counts"]["points"] == 4


# --- what migrate refuses, and the preview ---


def test_preview_migrate_counts_the_downloads_and_the_legacy_store(tmp_path):
    stack = legacy_stack(tmp_path)
    before = stack.snapshot()

    preview = migrate_mod.preview_migrate(
        ["a", "b", "a"], stack.index, qdrant=stack.qdrant, arango=stack.arango
    )

    assert preview == migrate_mod.MigratePreview(
        releases=["a", "b"],
        download_bytes=2000,
        disk_estimate_bytes=8000,
        legacy_counts=ReleaseCounts(points=3, entities=3, edges=2),
    )
    assert stack.snapshot() == before
    assert not install_lock_path(stack.state_dir).exists()  # no lock taken to read


def test_migrate_and_its_preview_refuse_a_release_the_index_does_not_offer(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    before = stack.snapshot()

    with pytest.raises(errors.ReleaseNotOffered):
        migrate_mod.preview_migrate(["a", "zz"], stack.index, qdrant=stack.qdrant, arango=None)
    with pytest.raises(errors.ReleaseNotOffered):
        _migrate(stack, fakes, ["a", "zz"])

    assert stack.snapshot() == before
    assert fakes.calls == []


def test_migrate_refuses_an_empty_choice_and_an_install_with_nothing_to_migrate(tmp_path):
    legacy = legacy_stack(tmp_path / "legacy")
    with pytest.raises(ValueError):
        _migrate(legacy, MigrateFakes(legacy), [])

    empty = fx.Stack(tmp_path / "empty")
    fakes = MigrateFakes(empty)
    with pytest.raises(errors.MigrateRefused):
        _migrate(empty, fakes, ["a"])
    assert fakes.calls == [] and _backups(empty) == []


# --- R29: the backup is verified before anything changes ---


def _assert_nothing_changed(stack, fakes, stores_before, files_before):
    assert _stores(stack) == stores_before
    assert _files(stack) == files_before
    assert state.load(stack.state_dir) is None
    assert _backups(stack) == []  # no .part, nothing published
    assert set(_names(fakes.calls)) <= BACKUP_CALLS


def test_a_snapshot_whose_checksum_misses_changes_nothing(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    fakes.snapshot_mismatch = True
    stores_before, files_before = _stores(stack), _files(stack)

    with pytest.raises(errors.BackupCheckFailed, match="checksum"):
        _migrate(stack, fakes)

    _assert_nothing_changed(stack, fakes, stores_before, files_before)


def test_a_dump_that_misses_a_document_changes_nothing(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    fakes.dump_short = fx.ENTITIES
    stores_before, files_before = _stores(stack), _files(stack)

    with pytest.raises(errors.BackupCheckFailed) as err:
        _migrate(stack, fakes)

    assert fx.ENTITIES in str(err.value) and "3" in str(err.value) and "2" in str(err.value)
    _assert_nothing_changed(stack, fakes, stores_before, files_before)


def test_a_dump_that_misses_a_collection_changes_nothing(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    real_dump = fakes.dump

    def without_edges(dest):
        out = real_dump(dest)
        for path in out.glob(f"{fx.RELATIONSHIPS}_*"):
            path.unlink()
        return out

    fakes.dump = without_edges
    stores_before, files_before = _stores(stack), _files(stack)

    with pytest.raises(errors.BackupCheckFailed, match=fx.RELATIONSHIPS):
        _migrate(stack, fakes)

    _assert_nothing_changed(stack, fakes, stores_before, files_before)


def test_a_cursor_copy_that_differs_changes_nothing(tmp_path, monkeypatch):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    real_copy = migrate_mod._copy_private

    def corrupting_copy(src, dst):
        original = real_copy(src, dst)
        if Path(dst).name == "cursor":
            Path(dst).write_bytes(original[:-1])
        return original

    monkeypatch.setattr(migrate_mod, "_copy_private", corrupting_copy)
    stores_before, files_before = _stores(stack), _files(stack)

    with pytest.raises(errors.BackupCheckFailed, match="cursor"):
        _migrate(stack, fakes)

    _assert_nothing_changed(stack, fakes, stores_before, files_before)


def test_a_killed_backup_leaves_no_part_and_the_next_migrate_clears_an_old_one(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    _kill_once(fakes, "dump")
    stores_before, files_before = _stores(stack), _files(stack)

    with pytest.raises(Killed):
        _migrate(stack, fakes)
    _assert_nothing_changed(stack, fakes, stores_before, files_before)

    stale = backups_dir(stack.state_dir) / "migrate-2026-01-01T00-00-00+00-00.part"
    stale.mkdir(parents=True)  # what a SIGKILL during a backup would leave
    _migrate(stack, fakes)
    assert _backups(stack) == [BACKUP]


# --- R27: resume an unfinished migrate after a kill ---


def _assert_like_a_fresh_install(stack, tmp_path):
    fresh, _ = _fresh(tmp_path / "fresh")
    assert stack.docs() == fresh.docs()
    done = state.load(stack.state_dir)
    assert done.held == state.load(fresh.state_dir).held
    assert done.migrated_at == fx.NOW
    assert not (stack.state_dir / ".cursor").exists()
    for name in ("a", "b"):
        assert not state.restoring_path(stack.state_dir, name).exists()


def test_a_kill_after_the_backup_leaves_the_stores_and_a_rerun_migrates(tmp_path, monkeypatch):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    stores_before = _stores(stack)
    real_save = state.save

    def killed_save(*args, **kwargs):
        monkeypatch.setattr(state, "save", real_save)
        raise Killed("save")

    monkeypatch.setattr(state, "save", killed_save)
    with pytest.raises(Killed):
        _migrate(stack, fakes)

    assert _stores(stack) == stores_before  # the backup is all that happened
    assert state.load(stack.state_dir) is None
    assert _backups(stack) == [BACKUP]

    _migrate(stack, fakes, now="2026-12-07T12:00:01+00:00")  # no state: a migrate from scratch

    second = "migrate-2026-12-07T12-00-01+00-00"
    assert state.load(stack.state_dir).migrate_backup == second
    assert _backups(stack) == [BACKUP, second]
    fresh, _ = _fresh(tmp_path / "fresh")
    assert stack.docs() == fresh.docs()


@pytest.mark.parametrize(
    "kill_at",
    ["drop_kg", "drop_view", "qdrant.delete_collection"],
    ids=["after-the-state-save", "mid-wipe", "mid-wipe-qdrant"],
)
def test_a_migrate_killed_in_the_wipe_resumes_without_a_second_backup(tmp_path, kill_at):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    _kill_once(fakes, kill_at)

    with pytest.raises(Killed):
        _migrate(stack, fakes)
    half = state.load(stack.state_dir)
    assert half == state.ReleaseState(held={}, migrate_backup=BACKUP, migrated_at=None)

    calls = len(fakes.calls)
    _migrate(stack, fakes)

    rerun = fakes.calls[calls:]
    assert not BACKUP_CALLS & set(_names(rerun))  # no second backup
    assert rerun[: len(WIPE)] == WIPE  # nothing held yet: the wipe runs again, whole
    assert _backups(stack) == [BACKUP]
    _assert_like_a_fresh_install(stack, tmp_path)
    assert state.load(stack.state_dir).migrate_backup == BACKUP


@pytest.mark.parametrize("killed_in", ["a", "b"])
def test_a_migrate_killed_mid_add_resumes_and_ends_like_a_fresh_install(tmp_path, killed_in):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    adding = []

    def kill_mid_merge(name):
        # Between the entity merge and the edge merge of the release being added.
        held = state.load(stack.state_dir).held
        current = "b" if "a" in held else "a"
        if name == "put_edges" and current == killed_in and not adding:
            adding.append(current)
            raise Killed(name)

    arango = fx.GuardedWriter(stack.arango, kill_mid_merge)
    with pytest.raises(Killed):
        _migrate(stack, fakes, arango=arango)
    assert state.restoring_path(stack.state_dir, killed_in).exists()
    assert fx.count_release(stack.qdrant, stack.arango, killed_in).entities > 0  # partial data

    calls = len(fakes.calls)
    results = _migrate(stack, fakes, arango=arango)

    rerun = _names(fakes.calls[calls:])
    assert not BACKUP_CALLS & set(rerun)
    wiped_again = "drop_kg" in rerun
    assert wiped_again == (killed_in == "a")  # only while nothing was held yet
    added = [r.release for r in results]
    assert added == (["a", "b"] if killed_in == "a" else ["b"])
    _assert_like_a_fresh_install(stack, tmp_path)


def test_a_resume_re_adds_a_held_release_whose_add_did_not_finish(tmp_path, monkeypatch):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    real_save = state.save

    def killed_after_b_is_recorded(state_dir, value):
        real_save(state_dir, value)
        if "b" in value.held and state.restoring_path(state_dir, "b").exists():
            raise Killed("after the save that records b, before its marker is deleted")

    with monkeypatch.context() as m:
        m.setattr(state, "save", killed_after_b_is_recorded)
        with pytest.raises(Killed):
            _migrate(stack, fakes)  # b is in the state, its marker still there
    assert "b" in state.load(stack.state_dir).held
    assert state.restoring_path(stack.state_dir, "b").exists()

    results = _migrate(stack, fakes)

    assert [(r.release, r.readd) for r in results] == [("b", True)]
    _assert_like_a_fresh_install(stack, tmp_path)


# --- R28: undo ---


def test_undo_after_an_unfinished_migrate_puts_the_legacy_install_back(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    stores_before, files_before = _stores(stack), _files(stack)
    good_b = stack.feeds["b"]
    broken = copy.deepcopy(good_b)
    broken.assets.pop(next(iter(broken.manifest["baselines"][-1]["assets"].values())))
    stack.set_feed(broken)
    with pytest.raises(errors.MigrateIncomplete):
        _migrate(stack, fakes)

    _undo(stack, fakes)

    assert _stores(stack) == stores_before
    assert _files(stack) == files_before
    assert state.load(stack.state_dir) is None


def test_undo_after_a_kill_mid_add_clears_the_unfinished_add_too(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    stores_before, files_before = _stores(stack), _files(stack)

    def kill(name):
        if name == "put_edges":
            raise Killed(name)

    with pytest.raises(Killed):
        _migrate(stack, fakes, arango=fx.GuardedWriter(stack.arango, kill))
    assert state.restoring_path(stack.state_dir, "a").exists()

    _undo(stack, fakes)

    assert _stores(stack) == stores_before
    assert _files(stack) == files_before  # the marker went with the state


def test_undo_is_refused_once_the_backup_is_pruned(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    _migrate(stack, fakes)
    assert migrate_mod.prune_migrate_backup(stack.state_dir, lambda: _at(timedelta(days=15)))
    before = stack.snapshot()
    calls = len(fakes.calls)

    with pytest.raises(errors.UndoRefused, match="no backup"):
        _undo(stack, fakes)

    assert stack.snapshot() == before
    assert fakes.calls[calls:] == []


def test_undo_is_refused_when_the_backup_folder_is_gone(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    _migrate(stack, fakes)
    for path in sorted((backups_dir(stack.state_dir) / BACKUP).rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    (backups_dir(stack.state_dir) / BACKUP).rmdir()
    before = stack.snapshot()
    calls = len(fakes.calls)

    with pytest.raises(errors.UndoRefused, match="gone"):
        _undo(stack, fakes)

    assert stack.snapshot() == before
    assert fakes.calls[calls:] == []


def test_undo_is_refused_on_an_install_that_never_migrated(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    before = stack.snapshot()

    with pytest.raises(errors.UndoRefused):
        _undo(stack, fakes)

    assert stack.snapshot() == before and fakes.calls == []


def test_undo_refuses_a_damaged_backup_before_it_drops_anything(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    _migrate(stack, fakes)
    snapshot = backups_dir(stack.state_dir) / BACKUP / restore_ops.SNAPSHOT_FILE
    snapshot.write_bytes(snapshot.read_bytes() + b" ")
    before = stack.snapshot()
    calls = len(fakes.calls)

    with pytest.raises(errors.UndoRefused, match="damaged"):
        _undo(stack, fakes)

    assert stack.snapshot() == before
    assert fakes.calls[calls:] == []


def test_an_undo_whose_counts_miss_keeps_the_backup_and_the_state(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    stores_before, files_before = _stores(stack), _files(stack)
    _migrate(stack, fakes)
    fakes.restore_short = fx.ENTITIES

    with pytest.raises(errors.UndoIncomplete) as err:
        _undo(stack, fakes)

    assert BACKUP in str(err.value) and fx.ENTITIES in str(err.value)
    kept = state.load(stack.state_dir)
    assert kept is not None and kept.migrate_backup == BACKUP
    assert (backups_dir(stack.state_dir) / BACKUP / "backup.json").is_file()
    assert not (stack.state_dir / ".cursor").exists()  # put back only after the counts match

    fakes.restore_short = None  # and the undo can simply be run again
    _undo(stack, fakes)
    assert _stores(stack) == stores_before and _files(stack) == files_before


def test_an_undo_that_fails_part_way_keeps_the_state_and_can_be_run_again(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    stores_before, files_before = _stores(stack), _files(stack)
    _migrate(stack, fakes)

    def boom(*_):
        del fakes.hooks["restore_arango"]
        raise RuntimeError("arangorestore exited 1")

    fakes.hooks["restore_arango"] = boom
    with pytest.raises(errors.UndoIncomplete) as err:
        _undo(stack, fakes)
    assert isinstance(err.value.__cause__, RuntimeError)
    assert state.load(stack.state_dir).migrate_backup == BACKUP

    _undo(stack, fakes)
    assert _stores(stack) == stores_before and _files(stack) == files_before


def test_undo_drops_whatever_is_live_before_it_restores(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    _migrate(stack, fakes)
    calls = len(fakes.calls)

    _undo(stack, fakes)

    undo = fakes.calls[calls:]
    first_restore = _names(undo).index("restore_qdrant")
    staging = [("drop", fx.staging_db(name)) for name in ("a", "b")]
    assert sorted(undo[:first_restore]) == sorted(WIPE + staging)
    assert _names(undo)[first_restore:] == ["restore_qdrant", "restore_arango", "ensure_graph"]


# --- R6: the wipe drops the search views too ---


def test_the_wipe_drops_both_search_views_and_the_add_restores_the_structure(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack, views=(V2["search_view"], V3["search_view"]))
    at_first_add = {}

    def first_download(*_):
        at_first_add.setdefault("views", set(fakes.views))
        at_first_add.setdefault("collections", set(stack.live.collections))

    stack.recorder.download = _wrap(stack.recorder.download, first_download)
    _migrate(stack, fakes, ["a"])

    assert at_first_add == {"views": set(), "collections": set()}
    names = _names(fakes.calls)
    assert names.index("drop_view") < names.index("download")
    # Neither KG collection is there, so the add restores the live structure (with its view).
    restore = fakes.calls.index(("restore", fx.LIVE_DB, False))
    assert restore > max(i for i, c in enumerate(fakes.calls) if c[0] == "drop_view")


def _wrap(fn, before):
    def wrapped(*args, **kwargs):
        before()
        return fn(*args, **kwargs)

    return wrapped


# --- R2: delete_collection, and the edge count, on the real writer and every fake ---


@pytest.mark.parametrize("make", [_fake_pair, _real_pair], ids=["fake", "real"])
def test_delete_collection_is_absent_tolerant_and_fakes_match(make):
    qdrant, _ = make()
    qdrant.ensure_collection(4, "Cosine", 16, 100)
    qdrant.upsert_points(iter([("p1", [0.1, 0.2, 0.3, 0.4], {"release": "a"})]))
    assert qdrant.vector_size() == 4 and qdrant.count_points_in_release("a") == 1

    qdrant.delete_collection()
    assert qdrant.vector_size() is None and qdrant.count_points_in_release("a") == 0
    qdrant.delete_collection()  # absent: nothing happens, nothing raises
    assert qdrant.vector_size() is None

    qdrant.ensure_collection(4, "Cosine", 16, 100)
    assert qdrant.vector_size() == 4 and qdrant.count_points_in_release("a") == 0


def test_the_real_delete_collection_asks_qdrant_only_when_the_collection_exists():
    client = fx.FakeQdrantClient()
    deletes = []
    real = client.delete_collection
    client.delete_collection = lambda name: deletes.append(name) or real(name)
    qdrant = writers.QdrantConsumerWriter(client, "technology")

    qdrant.delete_collection()
    qdrant.delete_collection()

    assert deletes == ["technology"]


@pytest.mark.parametrize("make", [_fake_pair, _real_pair], ids=["fake", "real"])
def test_edge_count_counts_every_edge_and_fakes_match(make):
    _, arango = make()
    assert arango.edge_count() == 0
    arango.put_edges(
        [
            {"_key": "e1", "_from": "entities_v3/x", "_to": "entities_v3/y"},
            {"_key": "e2", "_from": "entities_v3/y", "_to": "entities_v3/z"},
        ]
    )
    assert arango.edge_count() == 2


def test_edge_count_of_an_absent_database_is_zero():
    db = fx.FakeArangoServer().db("nothing-yet")
    arango = writers.ArangoConsumerWriter(db, entities=fx.ENTITIES, relationships=fx.RELATIONSHIPS)
    assert arango.edge_count() == 0


@pytest.mark.parametrize("make", [_fake_pair, _real_pair], ids=["fake", "real"])
def test_count_collections_counts_the_named_collections_present_and_fakes_match(make):
    _, arango = make()
    arango.put_entities([{"_key": k, "name": k} for k in ("x", "y")])
    arango.put_edges([{"_key": "e1", "_from": "entities_v3/x", "_to": "entities_v3/y"}])
    if make is _fake_pair:
        arango.extra_collections.add("scratch")
    else:
        arango._db.collections["scratch"] = {}

    counts = arango.count_collections(
        ["relationships_v3", "entities_v2", "scratch", "entities_v3", "absent"]
    )

    assert counts == {"relationships_v3": 1, "scratch": 0, "entities_v3": 2}
    assert list(counts) == ["relationships_v3", "scratch", "entities_v3"]  # in the order asked


def test_count_collections_of_an_absent_database_is_empty():
    db = fx.FakeArangoServer().db("nothing-yet")
    arango = writers.ArangoConsumerWriter(db, entities=fx.ENTITIES, relationships=fx.RELATIONSHIPS)
    assert arango.count_collections([fx.ENTITIES, fx.RELATIONSHIPS]) == {}


# --- the lock ---


def test_migrate_and_undo_hold_the_install_lock(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    held = []
    fakes.hooks["snapshot"] = lambda *_: held.append(("snapshot", _lock_is_held(stack.state_dir)))
    fakes.hooks["drop_kg"] = lambda *_: held.append(("wipe", _lock_is_held(stack.state_dir)))
    fakes.hooks["restore_qdrant"] = lambda *_: held.append(("undo", _lock_is_held(stack.state_dir)))

    _migrate(stack, fakes, ["a"])
    _undo(stack, fakes)

    assert ("snapshot", True) in held and ("wipe", True) in held and ("undo", True) in held
    assert all(locked for _, locked in held)
    assert not _lock_is_held(stack.state_dir)  # and both let it go


def test_migrate_undo_and_prune_refuse_while_another_change_holds_the_lock(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    _migrate(stack, fakes, ["a"])
    before = stack.snapshot()
    calls = len(fakes.calls)

    fd = os.open(install_lock_path(stack.state_dir), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(errors.InstallBusy):
            _undo(stack, fakes)
        with pytest.raises(errors.InstallBusy):
            migrate_mod.prune_migrate_backup(stack.state_dir, lambda: _at(timedelta(days=30)))
    finally:
        os.close(fd)

    assert stack.snapshot() == before and fakes.calls[calls:] == []

    legacy = legacy_stack(tmp_path / "other")
    other = MigrateFakes(legacy)
    before = legacy.snapshot()
    fd = os.open(install_lock_path(legacy.state_dir), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(errors.InstallBusy):
            _migrate(legacy, other)
    finally:
        os.close(fd)
    assert legacy.snapshot() == before and other.calls == []


# --- prune ---


def test_an_unfinished_migrate_backup_is_never_pruned(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    _kill_once(fakes, "drop_view")
    with pytest.raises(Killed):
        _migrate(stack, fakes)
    before = stack.snapshot()

    assert (
        migrate_mod.prune_migrate_backup(stack.state_dir, lambda: _at(timedelta(days=400))) is None
    )

    assert stack.snapshot() == before
    assert _backups(stack) == [BACKUP]


def test_prune_does_nothing_on_an_install_without_a_migrate(tmp_path):
    stack = legacy_stack(tmp_path)
    before = stack.snapshot()
    assert (
        migrate_mod.prune_migrate_backup(stack.state_dir, lambda: _at(timedelta(days=99))) is None
    )
    assert stack.snapshot() == before


# --- restore_ops: the snapshot and the dump ---

CHECKSUM_BODY = b"qdrant snapshot bytes" * 1000


def _qdrant_transport(seen, *, checksum=None, post_status=200, get_status=200):
    good = hashlib.sha256(CHECKSUM_BODY).hexdigest()

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, dict(req.url.params)))
        if req.method == "POST":
            body = {"result": {"name": "tech-1.snapshot", "size": len(CHECKSUM_BODY)}}
            body["result"]["checksum"] = good if checksum is None else checksum
            return httpx.Response(post_status, json=body)
        if req.method == "GET":
            return httpx.Response(get_status, content=CHECKSUM_BODY)
        return httpx.Response(200, json={"result": True})

    return httpx.MockTransport(handler)


def _use_transport(monkeypatch, transport):
    monkeypatch.setattr(
        restore_ops, "_http_client", lambda timeout: httpx.Client(transport=transport)
    )


def test_snapshot_qdrant_collection_downloads_checks_and_deletes_the_server_copy(
    tmp_path, monkeypatch
):
    seen = []
    _use_transport(monkeypatch, _qdrant_transport(seen))

    path = restore_ops.snapshot_qdrant_collection("http://q:6333", "technology", tmp_path / "b")

    assert path == tmp_path / "b" / restore_ops.SNAPSHOT_FILE
    assert path.read_bytes() == CHECKSUM_BODY
    assert oct(path.stat().st_mode & 0o777) == oct(0o600)
    assert [(m, p) for m, p, _ in seen] == [
        ("POST", "/collections/technology/snapshots"),
        ("GET", "/collections/technology/snapshots/tech-1.snapshot"),
        ("DELETE", "/collections/technology/snapshots/tech-1.snapshot"),
    ]
    assert seen[0][2] == {"wait": "true"}


def test_a_snapshot_whose_checksum_differs_is_removed_and_refused(tmp_path, monkeypatch):
    seen = []
    _use_transport(monkeypatch, _qdrant_transport(seen, checksum="0" * 64))

    with pytest.raises(restore_ops.SnapshotChecksumError):
        restore_ops.snapshot_qdrant_collection("http://q:6333", "technology", tmp_path)

    assert not (tmp_path / restore_ops.SNAPSHOT_FILE).exists()
    assert seen[-1][0] == "DELETE"  # the server copy is removed either way


def test_a_snapshot_with_no_reported_checksum_is_refused(tmp_path, monkeypatch):
    _use_transport(monkeypatch, _qdrant_transport([], checksum=""))

    with pytest.raises(restore_ops.SnapshotChecksumError):
        restore_ops.snapshot_qdrant_collection("http://q:6333", "technology", tmp_path)
    assert not (tmp_path / restore_ops.SNAPSHOT_FILE).exists()


def test_a_snapshot_qdrant_refuses_is_an_error_naming_the_collection_not_the_url(
    tmp_path, monkeypatch
):
    _use_transport(monkeypatch, _qdrant_transport([], post_status=404))

    with pytest.raises(restore_ops.SnapshotError) as err:
        restore_ops.snapshot_qdrant_collection("http://q:6333", "technology", tmp_path)

    assert "technology" in str(err.value) and "404" in str(err.value)
    assert "http://" not in str(err.value)


def test_dump_arango_database_runs_arangodump_as_the_user_and_masks_the_password(
    tmp_path, monkeypatch
):
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 1, b"", f"arangodump: login failed for {fx.CANARY}".encode()
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError) as err:
        restore_ops.dump_arango_database(
            "http://127.0.0.1:8529", "technology_kg", "root", fx.CANARY, tmp_path / "arango"
        )

    rendered = f"{err.value}{err.value!r}{err.value.__cause__!r}"
    assert fx.CANARY not in rendered and restore_ops.REDACTED in rendered
    assert "login failed" in rendered
    (cmd,) = seen
    assert cmd[cmd.index("--server.password") + 1] == fx.CANARY  # the tool still gets it
    assert cmd[cmd.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"  # files stay ours
    assert f"{(tmp_path / 'arango').resolve()}:/dump" in cmd  # written, so not read-only
    assert "arangodump" in cmd and cmd[cmd.index("--server.database") + 1] == "technology_kg"
    assert cmd[cmd.index("--output-directory") + 1] == "/dump"
    assert (tmp_path / "arango").is_dir()  # made by us, before the container runs


def test_dump_arango_database_returns_the_dump_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, b"", b"")
    )
    out = restore_ops.dump_arango_database(
        "http://a:8529", "technology_kg", "root", fx.CANARY, tmp_path / "d"
    )
    assert out == tmp_path / "d"


class _FakeArango:
    """A python-arango client double: records view drops, lists and counts collections."""

    def __init__(self, hosts, *, collections=None, missing_db=False):
        self.dropped = []
        self._collections = collections or {}
        self._missing_db = missing_db

    def db(self, name, username, password):
        outer = self

        class _Db:
            def delete_view(self, view, ignore_missing=False):
                outer.dropped.append((name, view, ignore_missing))

            def collections(self):
                if outer._missing_db:
                    from arango.exceptions import CollectionListError

                    from tests.consumer.conftest import _arango_server_error

                    raise _arango_server_error(CollectionListError, 1228, "database not found")
                return [{"name": n, "system": False} for n in outer._collections]

            def collection(self, coll):
                return type("C", (), {"count": lambda _self: outer._collections[coll]})()

        return _Db()


def test_drop_search_view_drops_the_named_view_and_tolerates_its_absence(monkeypatch):
    import arango

    made = []
    monkeypatch.setattr(
        arango,
        "ArangoClient",
        lambda hosts, **_options: made.append(_FakeArango(hosts)) or made[-1],
    )

    restore_ops.drop_search_view("http://a:8529", "technology_kg", "root", fx.CANARY, "v_search")

    assert made[0].dropped == [("technology_kg", "v_search", True)]


def test_collection_counts_counts_the_named_collections_present(monkeypatch):
    import arango

    monkeypatch.setattr(
        arango,
        "ArangoClient",
        lambda hosts, **_options: _FakeArango(hosts, collections={"entities_v3": 5, "other": 9}),
    )
    counts = restore_ops.collection_counts(
        "http://a:8529", "db", "root", fx.CANARY, ["entities_v2", "entities_v3"]
    )
    assert counts == {"entities_v3": 5}

    monkeypatch.setattr(
        arango, "ArangoClient", lambda hosts, **_options: _FakeArango(hosts, missing_db=True)
    )
    assert restore_ops.collection_counts("http://a:8529", "db", "root", fx.CANARY, ["x"]) == {}


def test_dump_counts_reads_gzipped_and_plain_data_files(tmp_path):
    db = fx.FakeArangoServer().db("x")
    db.db_exists = True
    db.collections["entities_v3"] = {f"k{i}": {"_key": f"k{i}"} for i in range(5)}
    db.collections["relationships_v3"] = {}
    write_dump(tmp_path, db, ())
    stem = f"relationships_v3_{_md5('relationships_v3')}"
    (tmp_path / f"{stem}.data.json.gz").unlink()
    (tmp_path / f"{stem}.data.json").write_text('{"_key": "e1"}\n\n{"_key": "e2"}\n')

    assert migrate_mod.dump_counts(tmp_path) == {"entities_v3": 5, "relationships_v3": 2}


def test_dump_counts_refuses_a_dump_it_cannot_count(tmp_path):
    (tmp_path / "dump.json").write_text(json.dumps({"useEnvelope": True}))
    with pytest.raises(errors.BackupCheckFailed):
        migrate_mod.dump_counts(tmp_path)


def test_migrate_ops_real_passes_the_endpoints_to_every_op(monkeypatch, tmp_path):
    seen = {}

    def record(name):
        return lambda *args, **kwargs: seen.setdefault(name, (args, kwargs))

    for name in (
        "snapshot_qdrant_collection",
        "dump_arango_database",
        "collection_counts",
        "drop_old_schema_collections",
        "drop_search_view",
        "restore_qdrant_snapshot",
        "ensure_view_analyzers",
        "restore_arango_dump",
        "ensure_named_graph",
    ):
        monkeypatch.setattr(restore_ops, name, record(name))
    ops = migrate_mod.MigrateOps.real(fx.ENDPOINTS)

    ops.snapshot_qdrant(tmp_path)
    ops.dump_arango(tmp_path)
    ops.kg_counts()
    ops.drop_kg(V3)
    ops.drop_view(V3["search_view"])
    ops.restore_qdrant(tmp_path / "s")
    ops.restore_arango(tmp_path / "d")
    ops.ensure_named_graph(V3)

    ep = fx.ENDPOINTS
    assert seen["snapshot_qdrant_collection"][0] == (ep.qdrant_url, ep.collection, tmp_path)
    assert seen["restore_qdrant_snapshot"][0] == (ep.qdrant_url, ep.collection, tmp_path / "s")
    arango = (ep.arango_url, ep.database, ep.username, ep.password)
    for name in (
        "dump_arango_database",
        "collection_counts",
        "drop_old_schema_collections",
        "drop_search_view",
        "ensure_view_analyzers",
        "restore_arango_dump",
        "ensure_named_graph",
    ):
        assert seen[name][0][:4] == arango, name
    assert seen["restore_arango_dump"][1].get("import_data", True) is True
    assert seen["ensure_named_graph"][1]["graph_name"] == V3["graph"]
    assert set(seen["collection_counts"][0][4]) == {
        n for g in (V2, V3) for n in (g["entities"], g["relationships"])
    }
    assert isinstance(ops.add, migrate_mod.AddOps)


# --- pre-review fixes: R38, R39, R40 and the staging databases an undo drops ---

UNFINISHED = "an earlier migrate did not finish; run migrate again to finish it, or undo it"


def _killed_before_the_wipe(tmp_path):
    """A migrate killed after it saved its state and before the wipe: the legacy data is live."""
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    _kill_once(fakes, "drop_kg")
    with pytest.raises(Killed):
        _migrate(stack, fakes)
    assert state.load(stack.state_dir) == state.ReleaseState(
        held={}, migrate_backup=BACKUP, migrated_at=None
    )
    return stack, fakes


def _plain_add(stack, read):
    return stack.add("a")


def _plain_update(stack, read):
    def index_loader():
        read.append("index")
        return stack.index

    def add(*args, **kwargs):
        read.append("add")
        raise AssertionError("the update added a release")

    return update_releases(
        index_loader=index_loader,
        client_for=lambda entry: feed_client(stack.fetcher(), fx.REPO, entry),
        endpoints=fx.ENDPOINTS,
        qdrant=stack.qdrant,
        arango=stack.arango,
        state_dir=stack.state_dir,
        work_dir=stack.work_dir,
        now=lambda: fx.NOW,
        add=add,
    )


def _plain_drop(stack, read):
    return drop_release(
        "a",
        state_dir=stack.state_dir,
        qdrant=stack.qdrant,
        arango=stack.arango,
        now=lambda: fx.NOW,
        index=stack.index,
    )


@pytest.mark.parametrize(
    "change", [_plain_add, _plain_update, _plain_drop], ids=lambda f: f.__name__
)
def test_every_other_change_refuses_while_a_migrate_is_unfinished(tmp_path, change):
    stack, fakes = _killed_before_the_wipe(tmp_path)
    before = stack.snapshot()
    calls, read = len(fakes.calls), []

    with pytest.raises(errors.MigrateUnfinished) as err:
        change(stack, read)

    assert str(err.value) == UNFINISHED
    assert stack.snapshot() == before  # the legacy data and every state file, byte for byte
    assert fakes.calls[calls:] == [] and read == []  # nothing downloaded, no index read

    _migrate(stack, fakes)  # the migrate itself still resumes and finishes
    _assert_like_a_fresh_install(stack, tmp_path)


def test_a_plain_add_refuses_mid_migrate_after_a_kill_mid_add(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)

    def kill_in_b(name):
        if "a" in state.load(stack.state_dir).held:
            stack.recorder.before_live_write = None
            raise Killed(name)

    stack.recorder.before_live_write = kill_in_b
    with pytest.raises(Killed):
        _migrate(stack, fakes)
    before = stack.snapshot()

    with pytest.raises(errors.MigrateUnfinished):
        stack.add("b", readd=True)
    with pytest.raises(errors.MigrateUnfinished):
        stack.add("a", readd=True)

    assert stack.snapshot() == before
    _migrate(stack, fakes)
    _assert_like_a_fresh_install(stack, tmp_path)


# R39: the legacy updater refuses an install that holds per-release data.


class _NoLegacyFeed:
    """A legacy release client that fails the test if the legacy updater reads it."""

    def fetch_manifest(self):
        raise AssertionError("the legacy updater read its feed")


def _legacy_update(stack):
    return updater.update(
        _NoLegacyFeed(), stack.qdrant, stack.arango, stack.state_dir / ".cursor", stack.work_dir
    )


@pytest.mark.parametrize("finished", [True, False], ids=["migrated", "migrate-unfinished"])
def test_the_legacy_update_refuses_an_install_with_per_release_data(tmp_path, finished):
    if finished:
        stack = legacy_stack(tmp_path)
        _migrate(stack, MigrateFakes(stack))
    else:
        stack, _ = _killed_before_the_wipe(tmp_path)
    before = stack.snapshot()

    with pytest.raises(errors.MigratedInstall) as err:
        _legacy_update(stack)

    assert str(err.value) == "this install holds per-release data; use the per-release update"
    assert stack.snapshot() == before
    assert (stack.state_dir / ".cursor").exists() is not finished  # no cursor written back


def test_the_legacy_update_refuses_inside_the_install_lock(tmp_path):
    stack = legacy_stack(tmp_path)
    _migrate(stack, MigrateFakes(stack))
    before = stack.snapshot()

    fd = os.open(install_lock_path(stack.state_dir), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(errors.InstallBusy):  # the lock first, then the refusal
            _legacy_update(stack)
    finally:
        os.close(fd)

    assert stack.snapshot() == before


# R40: count the KG generation the stores actually hold.


def test_preview_counts_a_v2_install_through_a_v3_writer(tmp_path):
    stack = legacy_stack(tmp_path, schema="v2")  # stack.arango is bound to the v3 names

    preview = migrate_mod.preview_migrate(
        ["a"], stack.index, qdrant=stack.qdrant, arango=stack.arango
    )

    assert preview.legacy_counts == ReleaseCounts(points=3, entities=3, edges=2)


def test_a_v2_dump_that_misses_a_document_changes_nothing(tmp_path):
    stack = legacy_stack(tmp_path, schema="v2")
    fakes = MigrateFakes(stack, views=(V2["search_view"],))
    fakes.dump_short = V2["entities"]
    stores_before, files_before = _stores(stack), _files(stack)

    with pytest.raises(errors.BackupCheckFailed) as err:
        _migrate(stack, fakes)

    assert f"{V2['entities']} holds 3 documents but the dump has 2" in str(err.value)
    _assert_nothing_changed(stack, fakes, stores_before, files_before)


def _both_generations(root):
    """A legacy install whose schema cutover left the old v2 KG beside the live v3 one."""
    stack = legacy_stack(root)
    _put_legacy_kg(stack, "v2")
    return stack


def test_preview_counts_both_generations_when_both_are_there(tmp_path):
    stack = _both_generations(tmp_path)

    preview = migrate_mod.preview_migrate(
        ["a"], stack.index, qdrant=stack.qdrant, arango=stack.arango
    )

    # Everything the migrate backs up and wipes: the v3 KG and the leftover v2 one.
    assert preview.legacy_counts == ReleaseCounts(points=3, entities=6, edges=4)


@pytest.mark.parametrize("short", [V2["relationships"], V3["entities"]])
def test_with_both_generations_a_dump_short_in_either_changes_nothing(tmp_path, short):
    stack = _both_generations(tmp_path)
    fakes = MigrateFakes(stack)
    fakes.dump_short = short
    stores_before, files_before = _stores(stack), _files(stack)

    with pytest.raises(errors.BackupCheckFailed) as err:
        _migrate(stack, fakes)

    assert short in str(err.value)
    _assert_nothing_changed(stack, fakes, stores_before, files_before)


def test_with_both_generations_the_backup_counts_both_and_undo_puts_both_back(tmp_path):
    stack = _both_generations(tmp_path)
    fakes = MigrateFakes(stack)
    stores_before, files_before = _stores(stack), _files(stack)

    _migrate(stack, fakes)

    meta = json.loads((backups_dir(stack.state_dir) / BACKUP / "backup.json").read_text())
    assert meta["counts"] == {"points": 3, "entities": 6, "edges": 4}
    assert meta["collections"] == {
        V2["entities"]: 3,
        V2["relationships"]: 2,
        V3["entities"]: 3,
        V3["relationships"]: 2,
    }
    assert not {V2["entities"], V2["relationships"]} & set(stack.live.collections)

    _undo(stack, fakes)

    assert _stores(stack) == stores_before and _files(stack) == files_before
    assert ("ensure_graph", V2["graph"]) in fakes.calls
    assert ("ensure_graph", V3["graph"]) in fakes.calls


# Concern 5: an undo drops the staging databases a killed add left.


@pytest.mark.parametrize("with_index", [True, False], ids=["index", "markers"])
def test_undo_drops_the_staging_databases_a_killed_add_left(tmp_path, with_index):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)

    def kill_in_a(name):
        stack.recorder.before_live_write = None
        raise Killed(name)

    stack.recorder.before_live_write = kill_in_a
    with pytest.raises(Killed):
        _migrate(stack, fakes)
    # A SIGKILL skips the add's own staging drop: put back what it would have left.
    for name in (fx.staging_db("a"), "embeddington_stage_zz", "embeddington_stage_"):
        db = stack.server.db(name)
        db.db_exists = True
        db.collections[fx.ENTITIES] = {}
    assert state.restoring_path(stack.state_dir, "a").exists()
    calls = len(fakes.calls)

    migrate_mod.undo_migrate(
        state_dir=stack.state_dir,
        endpoints=fx.ENDPOINTS,
        ops=fakes.ops(),
        index=stack.index if with_index else None,
    )

    dropped = {c[1] for c in fakes.calls[calls:] if c[0] == "drop"}
    expected = {fx.staging_db("a"), fx.staging_db("b")} if with_index else {fx.staging_db("a")}
    assert dropped == expected  # each derived name; never a prefix match
    assert not stack.server.exists(fx.staging_db("a"))
    assert stack.server.exists("embeddington_stage_zz")  # not a release this install knows
    assert stack.server.exists("embeddington_stage_")
    assert state.load(stack.state_dir) is None


# --- fix round 1: R41 (an unfinished undo), R42 (a resume's wipe needs its backup), minors ---

UNDO_UNFINISHED = "an earlier undo did not finish; run undo again"
UNDO_STAMP = "2026-12-08T09:00:00+00:00"


def _migrated(tmp_path, finished):
    """A legacy install migrated to a and b, or whose migrate was killed in b's add."""
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    before = (_stores(stack), _files(stack))
    if finished:
        _migrate(stack, fakes)
        return stack, fakes, before

    def kill_in_b(name):
        if "a" in state.load(stack.state_dir).held:
            stack.recorder.before_live_write = None
            raise Killed(name)

    stack.recorder.before_live_write = kill_in_b
    with pytest.raises(Killed):
        _migrate(stack, fakes)
    assert sorted(state.load(stack.state_dir).held) == ["a"]
    return stack, fakes, before


@pytest.mark.parametrize("finished", [False, True], ids=["unfinished-migrate", "finished-migrate"])
def test_an_undo_killed_part_way_blocks_every_other_change_until_it_is_run_again(
    tmp_path, finished
):
    stack, fakes, (stores_before, files_before) = _migrated(tmp_path, finished)
    marked = []
    fakes.hooks["drop_kg"] = lambda *_: marked.append(state.load(stack.state_dir).undo_started)
    _kill_once(fakes, "restore_arango")

    with pytest.raises(Killed):
        migrate_mod.undo_migrate(
            state_dir=stack.state_dir,
            endpoints=fx.ENDPOINTS,
            ops=fakes.ops(),
            now=lambda: UNDO_STAMP,
        )

    del fakes.hooks["drop_kg"]
    assert marked and set(marked) == {UNDO_STAMP}  # marked durably before the first drop
    assert state.load(stack.state_dir).undo_started == UNDO_STAMP
    half = stack.snapshot()  # Qdrant restored, the KG wiped: neither legacy nor per-release
    calls = len(fakes.calls)

    def refuses(change):
        read = []
        with pytest.raises(errors.UndoUnfinished) as err:
            change(read)
        assert str(err.value) == UNDO_UNFINISHED and read == []
        assert stack.snapshot() == half and fakes.calls[calls:] == []

    refuses(lambda read: _migrate(stack, fakes))
    refuses(lambda read: stack.add("b", readd=finished))
    refuses(lambda read: _plain_update(stack, read))
    refuses(lambda read: _plain_drop(stack, read))
    assert (
        migrate_mod.prune_migrate_backup(stack.state_dir, lambda: _at(timedelta(days=30))) is None
    )
    assert stack.snapshot() == half and _backups(stack) == [BACKUP]

    _undo(stack, fakes)  # the retry restores everything and checks it

    assert _stores(stack) == stores_before and _files(stack) == files_before
    assert state.load(stack.state_dir) is None and _backups(stack) == [BACKUP]


def test_an_undo_that_stops_on_an_error_blocks_the_migrate_it_was_undoing(tmp_path):
    # The review's sequence: migrate [a, b] holds a and stops in b; the undo stops after the
    # Qdrant restore; "run the migrate again" must not add b into the restored legacy data.
    stack, fakes, (stores_before, files_before) = _migrated(tmp_path, False)
    fakes.restore_short = fx.ENTITIES

    with pytest.raises(errors.UndoIncomplete):
        _undo(stack, fakes)

    assert state.load(stack.state_dir).undo_started is not None
    half = stack.snapshot()
    calls = len(fakes.calls)
    for change in (lambda: _migrate(stack, fakes), lambda: _plain_drop(stack, [])):
        with pytest.raises(errors.UndoUnfinished):
            change()
    assert stack.snapshot() == half and fakes.calls[calls:] == []

    fakes.restore_short = None
    _undo(stack, fakes)
    assert _stores(stack) == stores_before and _files(stack) == files_before


def _killed_at_the_kg_drop(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    _kill_once(fakes, "drop_kg")
    with pytest.raises(Killed):
        _migrate(stack, fakes)
    return stack, fakes


@pytest.mark.parametrize("fault", ["missing", "damaged", "unreadable", "other-stores"])
def test_a_resume_that_must_still_wipe_refuses_without_a_sound_backup(tmp_path, fault):
    stack, fakes = _killed_at_the_kg_drop(tmp_path)
    folder = backups_dir(stack.state_dir) / BACKUP
    meta = folder / "backup.json"
    if fault == "missing":
        shutil.rmtree(folder)
    elif fault == "damaged":
        (folder / restore_ops.SNAPSHOT_FILE).write_bytes(b"not the snapshot")
    elif fault == "unreadable":
        meta.write_text("{")
    else:
        meta.write_text(meta.read_text().replace('"technology"', '"another"'))
    before = stack.snapshot()
    calls = len(fakes.calls)

    with pytest.raises(errors.MigrateRefused) as err:
        _migrate(stack, fakes)

    message = str(err.value)
    assert BACKUP in message and "cannot safely continue" in message
    assert ("missing" in message) is (fault == "missing")
    assert stack.snapshot() == before and fakes.calls[calls:] == []


def test_a_resume_past_the_wipe_finishes_without_its_backup(tmp_path):
    stack, fakes, _ = _migrated(tmp_path, False)  # a is held: the wipe is done
    shutil.rmtree(backups_dir(stack.state_dir) / BACKUP)

    _migrate(stack, fakes)

    _assert_like_a_fresh_install(stack, tmp_path)


def test_a_wipe_that_fails_says_to_run_the_migrate_again_or_undo_it(tmp_path):
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    boom = RuntimeError("the view could not be dropped")

    def fail(*_):
        del fakes.hooks["drop_view"]
        raise boom

    fakes.hooks["drop_view"] = fail

    with pytest.raises(errors.MigrateIncomplete) as err:
        _migrate(stack, fakes)

    assert err.value.__cause__ is boom
    assert err.value.release is None and err.value.held == []
    assert "run the migrate again to finish it, or undo it" in str(err.value)
    assert "the view could not be dropped" not in str(err.value)
    _migrate(stack, fakes)
    _assert_like_a_fresh_install(stack, tmp_path)


@pytest.mark.parametrize(
    "existing, says",
    [
        (state.ReleaseState(), "holds no release"),
        (
            state.ReleaseState(held={"a": state.HeldRelease("a", "follow-current")}),
            "already holds releases",
        ),
        (
            state.ReleaseState(
                held={"a": state.HeldRelease("a", "follow-current")}, migrated_at=fx.NOW
            ),
            "already migrated",
        ),
    ],
    ids=["empty-state", "holds-releases", "migrated"],
)
def test_migrate_says_why_it_refuses_an_install_with_a_release_state(tmp_path, existing, says):
    stack = legacy_stack(tmp_path)
    state.save(stack.state_dir, existing)
    fakes = MigrateFakes(stack)
    before = stack.snapshot()

    with pytest.raises(errors.MigrateRefused) as err:
        _migrate(stack, fakes)

    assert says in str(err.value)
    assert stack.snapshot() == before and fakes.calls == []


def test_a_resume_keeps_the_releases_held_and_adds_the_chosen_ones_not_yet_held(tmp_path):
    stack, fakes, _ = _migrated(tmp_path, False)  # a held, b's add killed
    calls = len(fakes.calls)

    results = _migrate(stack, fakes, ["b"])  # a is not among the new choices

    assert [r.release for r in results] == ["b"]
    assert not any(c[:2] == ("download", "feed-a") for c in fakes.calls[calls:])
    held = state.load(stack.state_dir).held
    assert sorted(held) == ["a", "b"] and held["a"].mode == "follow-current"
    assert state.load(stack.state_dir).migrated_at == fx.NOW


def test_prune_leaves_an_orphan_backup_alone(tmp_path):
    stack = legacy_stack(tmp_path / "legacy")
    orphan = backups_dir(stack.state_dir) / "migrate-2026-11-01T00-00-00+00-00"
    orphan.mkdir(parents=True)
    (orphan / "backup.json").write_text("{}")
    later = lambda: _at(timedelta(days=30))  # noqa: E731

    assert migrate_mod.prune_migrate_backup(stack.state_dir, later) is None  # no state at all

    _migrate(stack, MigrateFakes(stack), ["a"])
    message = migrate_mod.prune_migrate_backup(stack.state_dir, later)

    assert BACKUP in message
    assert _backups(stack) == [orphan.name]  # only the backup the state names is removed


def test_undo_works_for_a_migrate_taken_with_no_legacy_cursor(tmp_path):
    stack = legacy_stack(tmp_path)
    (stack.state_dir / ".cursor").unlink()
    fakes = MigrateFakes(stack)
    stores_before, files_before = _stores(stack), _files(stack)

    _migrate(stack, fakes)
    meta = json.loads((backups_dir(stack.state_dir) / BACKUP / "backup.json").read_text())
    assert meta["cursor_sha256"] is None

    _undo(stack, fakes)

    assert _stores(stack) == stores_before and _files(stack) == files_before
    assert not (stack.state_dir / ".cursor").exists()


# --- PR 190's final review, carried over: a resume keeps a held release's mode (R60) ---


def test_a_resume_after_the_current_release_moved_re_adds_with_the_held_mode(tmp_path, monkeypatch):
    """a is current when the migrate starts and is held as follow-current; the migrate is killed
    before a's marker goes. By the resume, b is the index's current release. The resume re-adds
    a with the mode a is held with, never the mode the moved index would give it.
    """
    stack = legacy_stack(tmp_path)
    fakes = MigrateFakes(stack)
    real_save = state.save

    def killed_after_a_is_recorded(state_dir, value):
        real_save(state_dir, value)
        if "a" in value.held and state.restoring_path(state_dir, "a").exists():
            raise Killed("after the save that records a, before its marker is deleted")

    with monkeypatch.context() as m:
        m.setattr(state, "save", killed_after_a_is_recorded)
        with pytest.raises(Killed):
            _migrate(stack, fakes)
    assert state.load(stack.state_dir).held["a"].mode == "follow-current"
    doc = copy.deepcopy(fx.INDEX_DOC)
    doc["current"] = "b"
    doc["releases"][0]["status"], doc["releases"][1]["status"] = "updated", "current"
    stack.index = parse_index(doc)

    results = _migrate(stack, fakes)

    assert [(r.release, r.readd) for r in results] == [("a", True), ("b", False)]
    done = state.load(stack.state_dir)
    assert done.migrated_at == fx.NOW
    assert {name: held.mode for name, held in done.held.items()} == {
        "a": "follow-current",  # as it was held
        "b": "follow-current",  # the index's current release now
    }
    assert not state.restoring_path(stack.state_dir, "a").exists()
