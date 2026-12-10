"""Move a single-release install onto per-release feeds, and undo that move.

A single-release (legacy, v4) install holds one corpus in one Qdrant collection and one KG,
with a legacy ``.cursor`` next to the state. ``migrate`` replaces it with the releases the user
chose, each added from its own feed. It deletes the user's only live copy, so it runs in a
fixed order while it holds the install lock:

1. Check. Every chosen release is offered. The install has no release state (or an unfinished
   migrate, which is resumed below) and its stores hold something to migrate.
2. Back up into ``<state>/releases/backups/migrate-<stamp>.part/``: a Qdrant snapshot, an
   arangodump of the live database, and copies of the legacy cursor and ``current_release``.
   Check the backup: the snapshot matched the checksum Qdrant reported for it as it was
   downloaded; every live KG collection is in the dump with its live document count, counted
   from the dump's (gzipped) data files; each copy is byte-identical to its original. Then
   write ``backup.json``, sync everything to disk, and publish the folder by renaming it to
   ``migrate-<stamp>/``. A miss removes the ``.part`` folder and raises ``BackupCheckFailed``
   before anything else is touched.
3. Save a release state that holds no release yet and names the backup (``migrate_backup``,
   with ``migrated_at`` None). That pair is the mark of an unfinished migrate.
4. Wipe the single-release data: both KG schema generations (graph and collections), both
   search views, then the Qdrant collection. Each step is idempotent and absent-tolerant.
5. Add each chosen release with ``add_release``: the index's current release as
   ``follow-current``, the others ``pinned``. The first add recreates the live structure (the
   collections and the search view) from its own dump, since none is left.
6. Finish: set ``migrated_at``, save, then delete the legacy cursor.

Resume. Running ``migrate`` on an unfinished migrate takes no second backup. It wipes again only
while no release is held yet (the stores then hold legacy or partial data only), adds only the
chosen releases not yet held (and re-adds a held one whose add did not finish, with the mode it
is held with: the index's current release may have moved since), then finishes.
A failed add leaves what succeeded in the state and raises ``MigrateIncomplete``, which says to
run the migrate again or to undo it. Until the migrate finishes, every other change to the
install (an add, an update, a drop) refuses with ``MigrateUnfinished``, and the single-release
updater refuses any install with a release state (``MigratedInstall``).

Undo. ``undo_migrate`` works on a finished or an unfinished migrate until its backup is pruned.
It checks the backup first, then drops whatever is live (and the staging database a killed add
left), restores the snapshot and the dump, recreates the named graph, and checks the restored
counts against ``backup.json``. Only then
does it put the legacy cursor and ``current_release`` back and delete the release state, last,
so an undo that fails can be run again. The backup is kept.

``prune_migrate_backup`` deletes the backup once a finished migrate is 14 days old; an
unfinished migrate's backup is never pruned. ``prune_unnamed_backups`` deletes the backups no
state names (the one an undo keeps, an orphan of a stopped migrate) once they are 14 days old.
Every side effect outside the live writers passed in goes through ``MigrateOps``, so a test
runs none of them for real.
"""

from __future__ import annotations

import errno
import gzip
import hashlib
import itertools
import json
import os
import re
import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from consumer import restore_ops, writers
from consumer.releases import state as state_mod
from consumer.releases.add import AddOps, AddResult, add_release, staging_database
from consumer.releases.drop import backups_dir
from consumer.releases.errors import (
    BackupCheckFailed,
    MigrateIncomplete,
    MigrateRefused,
    ReleaseNotOffered,
    UndoIncomplete,
    UndoRefused,
    UndoUnfinished,
)
from consumer.releases.index import ReleaseEntry, ReleaseIndex
from consumer.releases.lock import install_lock
from consumer.releases.stores import ReleaseCounts, StoreEndpoints
from embeddington.apply.schema_names import KNOWN_KG_SCHEMAS, resolve_schema_names
from embeddington.errors import ManifestError

PRUNE_AFTER = timedelta(days=14)  # a finished migrate's backup is kept this long
FOLLOW_CURRENT, PINNED = "follow-current", "pinned"
BACKUP_SCHEMA = 1

_PREFIX = "migrate-"
_PART = ".part"
_META = "backup.json"
_DUMP_DIR = "arango"
_CURSOR = "cursor"
_CURRENT_RELEASE = "current_release"
_UNSAFE = re.compile(r"[^0-9A-Za-z+._-]")  # a stamp keeps no ":" (or anything else unsafe)
_BACKUP_NAME = re.compile(r"^migrate-[0-9A-Za-z+._-]+$")
_STRUCTURE = ".structure.json"
_DATA = r"(?:\.\d+)?\.data\.json(?:\.gz)?$"  # one data file, or one of several split ones
_COPIES = ((_CURSOR, "legacy cursor"), (_CURRENT_RELEASE, "current_release file"))

# Both KG schema generations: the wipe and the undo drop whatever of either is there.
_GENERATIONS = tuple(resolve_schema_names(schema) for schema in KNOWN_KG_SCHEMAS)
_ENTITY_COLLECTIONS = frozenset(g["entities"] for g in _GENERATIONS)
_EDGE_COLLECTIONS = frozenset(g["relationships"] for g in _GENERATIONS)
_KG_COLLECTIONS = sorted(_ENTITY_COLLECTIONS | _EDGE_COLLECTIONS)


@dataclass(frozen=True)
class MigrateOps:
    """Every side effect of a migrate or an undo outside the live writers passed in.

    Attributes:
        snapshot_qdrant: ``(dest_dir) -> path``. Snapshots the live collection into
            ``dest_dir / restore_ops.SNAPSHOT_FILE``, checked against the checksum Qdrant
            reports (``restore_ops.SnapshotChecksumError`` when it misses).
        dump_arango: ``(dest_dir) -> dump_dir``. arangodumps the live database into
            ``dest_dir``.
        kg_counts: ``() -> {collection: documents}`` for every KG collection, of either schema
            generation, that the live database holds.
        drop_kg: ``(names) -> None``. Drops one generation's named graph and two collections.
        drop_view: ``(view) -> None``. Drops one search view.
        restore_qdrant: ``(snapshot) -> None``. Restores a snapshot into the live collection.
        restore_arango: ``(dump_dir) -> None``. Restores a dump, data included, into the live
            database, the search views' analyzers made first.
        ensure_named_graph: ``(names) -> None``. Creates one generation's named graph if absent.
        live_qdrant: ``() -> writer``. The live Qdrant writer, for the undo.
        add: The ops each ``add_release`` of the migrate uses; ``AddOps.real`` when None.
    """

    snapshot_qdrant: Callable[[Path], Path]
    dump_arango: Callable[[Path], Path]
    kg_counts: Callable[[], dict[str, int]]
    drop_kg: Callable[[dict[str, str]], None]
    drop_view: Callable[[str], None]
    restore_qdrant: Callable[[Path], None]
    restore_arango: Callable[[Path], None]
    ensure_named_graph: Callable[[dict[str, str]], None]
    live_qdrant: Callable[[], Any]
    add: AddOps | None = None

    @classmethod
    def real(cls, endpoints: StoreEndpoints) -> MigrateOps:
        """Wire the real snapshot, dump, drop and restore functions to ``endpoints``.

        Args:
            endpoints: The live stores, and the KG schema the adds use.

        Returns:
            The ops.
        """
        url, db = endpoints.arango_url, endpoints.database
        user, password = endpoints.username, endpoints.password

        def restore_arango(dump_dir: Path) -> None:
            restore_ops.ensure_view_analyzers(url, db, user, password, dump_dir)
            restore_ops.restore_arango_dump(url, db, user, password, dump_dir)

        def ensure_named_graph(names: dict[str, str]) -> None:
            restore_ops.ensure_named_graph(
                url,
                db,
                user,
                password,
                graph_name=names["graph"],
                entities=names["entities"],
                relationships=names["relationships"],
            )

        return cls(
            snapshot_qdrant=lambda dest: restore_ops.snapshot_qdrant_collection(
                endpoints.qdrant_url, endpoints.collection, dest
            ),
            dump_arango=lambda dest: restore_ops.dump_arango_database(
                url, db, user, password, dest
            ),
            kg_counts=lambda: restore_ops.collection_counts(
                url, db, user, password, list(_KG_COLLECTIONS)
            ),
            drop_kg=lambda names: restore_ops.drop_old_schema_collections(
                url, db, user, password, names
            ),
            drop_view=lambda view: restore_ops.drop_search_view(url, db, user, password, view),
            restore_qdrant=lambda snapshot: restore_ops.restore_qdrant_snapshot(
                endpoints.qdrant_url, endpoints.collection, snapshot
            ),
            restore_arango=restore_arango,
            ensure_named_graph=ensure_named_graph,
            live_qdrant=lambda: writers.QdrantConsumerWriter.connect(
                endpoints.qdrant_url, endpoints.collection
            ),
            add=AddOps.real(endpoints),
        )


@dataclass(frozen=True)
class MigratePreview:
    """What a migrate to the chosen releases would download, and what it replaces.

    Attributes:
        releases: The chosen releases, in the order given, each once.
        download_bytes: The sum of their baselines' sizes.
        disk_estimate_bytes: The sum of their disk estimates.
        legacy_counts: The single-release store's total counts: points in the collection,
            and entity and edge documents across both KG schema generations. An install whose
            schema cutover left the old generation beside the new one counts both: the migrate
            backs up and replaces both.
    """

    releases: list[str]
    download_bytes: int
    disk_estimate_bytes: int
    legacy_counts: ReleaseCounts


def preview_migrate(
    choices: Iterable[str], index: ReleaseIndex, *, qdrant, arango
) -> MigratePreview:
    """Say what migrating to ``choices`` would download and replace. Reads only; no lock.

    Args:
        choices: Release names; a repeated name counts once.
        index: The release index.
        qdrant: The live Qdrant writer.
        arango: The live Arango writer. Whichever KG schema it targets, the documents of every
            KG collection of either generation the database holds are counted.

    Returns:
        The preview.

    Raises:
        ReleaseNotOffered: A name is not in the index. Nothing was read from the stores.
        ValueError: ``choices`` is empty.
    """
    entries = _entries(choices, index)
    kg = arango.count_collections(_KG_COLLECTIONS)
    return MigratePreview(
        releases=[e.name for e in entries],
        download_bytes=sum(e.baseline_size_bytes for e in entries),
        disk_estimate_bytes=sum(e.disk_estimate_bytes for e in entries),
        legacy_counts=ReleaseCounts(
            points=qdrant.point_count(),
            entities=_sum(kg, _ENTITY_COLLECTIONS),
            edges=_sum(kg, _EDGE_COLLECTIONS),
        ),
    )


def migrate(
    choices: Iterable[str],
    *,
    index: ReleaseIndex,
    client_for: Callable[[ReleaseEntry], Any],
    endpoints: StoreEndpoints,
    qdrant,
    arango,
    state_dir: Path,
    work_dir: Path,
    legacy_cursor: Path,
    now: Callable[[], str],
    ops: MigrateOps | None = None,
    on_added: Callable[[AddResult], None] | None = None,
) -> list[AddResult]:
    """Move a single-release install onto the chosen releases, or resume a move that stopped.

    The steps, what each failure leaves, and how a resume runs are in the module docstring.
    The install lock is held for the whole run.

    A resume keeps every release already held and adds the chosen releases not yet held (and
    re-adds a held one whose add did not finish). A held release that is not among the new
    choices stays held; drop it afterwards if it is not wanted.

    Args:
        choices: The releases to hold afterwards; a repeated name counts once.
        index: The release index.
        client_for: Returns a release's ``ReleaseClient`` (``feed_client``) for an index entry.
        endpoints: The live stores, and the KG schema the releases' feeds are in.
        qdrant: The live Qdrant writer.
        arango: The live Arango writer, bound to ``endpoints``' KG schema.
        state_dir: The install's state directory.
        work_dir: Scratch space for the adds' downloads.
        legacy_cursor: The single-release install's cursor file.
        now: Returns the current time as an ISO string; it stamps the backup.
        ops: The side-effecting ops; ``MigrateOps.real(endpoints)`` when None.
        on_added: Called with each add's result once that release is held, before the next
            add begins, so the caller can record what the stores now hold (their KG schema,
            and that they hold releases) even if a later add fails. Never for a failed add.

    Returns:
        What each add in this run did, in the order of ``choices``. A resume returns only the
        releases it added.

    Raises:
        ReleaseNotOffered: A chosen release is not in the index. Nothing was touched.
        ValueError: ``choices`` is empty. Nothing was touched.
        InstallBusy: Another change holds the install lock. Nothing was touched.
        UndoUnfinished: An undo of this migrate began and did not finish; only the undo, run
            again, may continue. Nothing was touched.
        MigrateRefused: The install has a release state that is not an unfinished migrate's,
            its stores hold nothing to migrate, or a resume that still has to wipe finds its
            backup missing, damaged or of other stores. Nothing was touched.
        BackupCheckFailed: The backup did not check out. Nothing was changed and the
            unfinished backup was removed.
        MigrateIncomplete: The wipe failed, or an add failed after it. The state keeps the
            releases added so far; run the migrate again to resume, or undo it.
        ManifestError: The release state is unreadable, or names no valid backup folder.
    """
    entries = _entries(choices, index)
    ops = ops or MigrateOps.real(endpoints)
    with install_lock(state_dir):
        current = state_mod.load(state_dir)
        if state_mod.undo_unfinished(current):
            raise UndoUnfinished()
        if current is None:
            live = _live_counts(qdrant, ops)
            if not live["points"] and not any(live["collections"].values()):
                raise MigrateRefused(
                    "its stores hold no single-release data to migrate; add releases instead"
                )
            name = _take_backup(
                state_dir=Path(state_dir),
                endpoints=endpoints,
                live=live,
                legacy_cursor=Path(legacy_cursor),
                now=now,
                ops=ops,
            )
            current = state_mod.ReleaseState(migrate_backup=name)
            state_mod.save(state_dir, current)
        elif not state_mod.migrate_unfinished(current):
            raise MigrateRefused(_not_single_release(current))
        elif not current.held:  # a resume that must wipe again: only with a sound backup
            problem = _resume_backup_problem(Path(state_dir), current.migrate_backup, endpoints)
            if problem:
                raise MigrateRefused(
                    f"its backup {current.migrate_backup} {problem}, so the migrate cannot "
                    "safely continue: it still has to remove the single-release data, which "
                    "could then not be put back; nothing was changed"
                )

        if not current.held:  # nothing added yet: the stores hold legacy or partial data only
            try:
                _wipe(qdrant, ops)
            except Exception as exc:
                raise MigrateIncomplete(None, []) from exc

        results = []
        for entry in entries:
            held = entry.name in current.held
            if held and not state_mod.restoring_path(state_dir, entry.name).exists():
                continue
            # A held release is re-added with the mode it is held with: a re-add keeps it
            # (R55), and the index's current release may have moved since the migrate began.
            if held:
                mode = current.held[entry.name].mode
            else:
                mode = FOLLOW_CURRENT if entry.name == index.current else PINNED
            try:
                added = add_release(
                    entry,
                    client=client_for(entry),
                    endpoints=endpoints,
                    qdrant=qdrant,
                    arango=arango,
                    state_dir=state_dir,
                    work_dir=work_dir,
                    mode=mode,
                    now=now,
                    index=index,
                    readd=held,
                    ops=ops.add,
                    _during_migrate=True,
                )
            except Exception as exc:
                raise MigrateIncomplete(entry.name, _held_now(state_dir)) from exc
            results.append(added)
            if on_added is not None:
                on_added(added)

        done = state_mod.load(state_dir)
        if done is None:  # the state was saved above and only this run writes it
            raise ManifestError("the release state disappeared during the migrate")
        done.migrated_at = now()
        state_mod.save(state_dir, done)
        Path(legacy_cursor).unlink(missing_ok=True)
        return results


def undo_migrate(
    *,
    state_dir: Path,
    endpoints: StoreEndpoints,
    ops: MigrateOps | None = None,
    index: ReleaseIndex | None = None,
    now: Callable[[], str] | None = None,
) -> None:
    """Put the single-release install back from the backup a migrate took.

    Works on a finished or an unfinished migrate, until its backup is pruned. Holds the
    install lock. The order is in the module docstring. Before its first destructive step it
    saves ``undo_started`` in the state, so that until it finishes (deleting the state, last)
    every other change refuses with ``UndoUnfinished``; an undo run again is the retry.

    Args:
        state_dir: The install's state directory.
        endpoints: The live stores; they must be the ones the backup was taken of.
        ops: The side-effecting ops; ``MigrateOps.real(endpoints)`` when None.
        index: The release index. The staging database an add of each release it lists would
            use is dropped (an absent one is fine). Those of the held releases and of every add
            that left its restoring marker are dropped whether it is given or not.
        now: Returns the current time as an ISO string; it stamps ``undo_started``. The
            current UTC time when None.

    Raises:
        InstallBusy: Another change holds the install lock. Nothing was touched.
        UndoRefused: There is no migrate to undo, its backup is gone (pruned), the backup is of
            other stores, or it is damaged. Nothing was changed.
        UndoIncomplete: The restore stopped on an error (its ``__cause__``), or the restored
            counts differ from the backup's. The backup and the state are kept; run the undo
            again.
        ManifestError: The release state is unreadable, or names no valid backup folder.
    """
    ops = ops or MigrateOps.real(endpoints)
    with install_lock(state_dir):
        current = state_mod.load(state_dir)
        if current is None or (current.migrated_at is None and not current.migrate_backup):
            raise UndoRefused("this install was never migrated")
        if not current.migrate_backup:
            raise UndoRefused("its backup was pruned, so there is no backup to undo it from")
        name = current.migrate_backup
        folder = _backup_folder(state_dir, name)
        if not folder.is_dir():
            raise UndoRefused(f"its backup {name} is gone, so the migrate can no longer be undone")
        meta = _read_meta(folder, name)
        if meta["collection"] != endpoints.collection or meta["db"] != endpoints.database:
            raise UndoRefused(
                f"the backup {name} is of another Qdrant collection or Arango database"
            )
        damage = _backup_damage(folder, meta)
        if damage:
            raise UndoRefused(
                f"the backup {name} is damaged ({'; '.join(damage)}); nothing was changed"
            )

        if current.undo_started is None:  # a retry keeps the first stamp
            current.undo_started = (now or _utc_now)()
            state_mod.save(state_dir, current)  # durable before the first destructive step

        staging = _staging_databases(Path(state_dir), current, index, endpoints.database)
        add_ops = ops.add or AddOps.real(endpoints)
        qdrant = ops.live_qdrant()
        try:
            _wipe(qdrant, ops)
            for db in staging:  # what a killed add of the migrate left
                add_ops.drop_database(db)
            ops.restore_qdrant(folder / restore_ops.SNAPSHOT_FILE)
            ops.restore_arango(folder / _DUMP_DIR)
            for names in _GENERATIONS:  # arangodump carries no named graph
                if names["entities"] in meta["collections"] and (
                    names["relationships"] in meta["collections"]
                ):
                    ops.ensure_named_graph(names)
            restored = _live_counts(qdrant, ops)
        except Exception as exc:
            raise UndoIncomplete(name, f"it stopped on {type(exc).__name__}") from exc
        off = _count_problems(meta, restored)
        if off:
            raise UndoIncomplete(name, "; ".join(off))

        _put_back(folder / _CURSOR, Path(meta["cursor_path"]), meta["cursor_sha256"])
        _put_back(
            folder / _CURRENT_RELEASE,
            Path(state_dir) / _CURRENT_RELEASE,
            meta["current_release_sha256"],
        )
        _clear_release_files(Path(state_dir))
        state_mod.state_path(state_dir).unlink()  # last: a failed undo can be run again


def prune_migrate_backup(state_dir: Path, now: Callable[[], str]) -> str | None:
    """Delete a finished migrate's backup once it is 14 days old. Holds the install lock.

    An unfinished migrate's backup is never pruned, nor the backup of a migrate whose undo is
    unfinished: it is the only way back. A backup folder the state does not name is left alone.

    Args:
        state_dir: The install's state directory.
        now: Returns the current time as an ISO string.

    Returns:
        One line saying what was removed, or None when nothing was.

    Raises:
        InstallBusy: Another change holds the install lock. Nothing was touched.
        ManifestError: The state is unreadable, names no valid backup folder, or holds a
            ``migrated_at`` that is not an ISO time.
    """
    with install_lock(state_dir):
        current = state_mod.load(state_dir)
        if (
            current is None
            or state_mod.undo_unfinished(current)
            or not current.migrate_backup
            or current.migrated_at is None
        ):
            return None
        migrated = _instant(current.migrated_at)
        if _instant(now()) - migrated < PRUNE_AFTER:
            return None
        name = current.migrate_backup
        folder = _backup_folder(state_dir, name)
        if folder.exists():
            shutil.rmtree(folder)  # first: a kill after it leaves a state undo refuses clearly
        current.migrate_backup = None
        state_mod.save(state_dir, current)
        return (
            f"Removed the backup {name} taken before the migrate of {migrated.date()}; "
            "the migrate can no longer be undone."
        )


def prune_unnamed_backups(state_dir: Path, now: Callable[[], str]) -> list[str]:
    """Delete the migrate backups no release state names, once they are 14 days old.

    `prune_migrate_backup` removes the backup a finished migrate's state names. Two kinds of
    backup are left that no state names: the one an undo keeps (the undo deletes the state,
    last), and an orphan a migrate leaves when it is stopped between publishing its backup and
    saving the state that names it (nothing was wiped by then: the wipe comes after that
    save). Either is only a copy of data the stores hold again, so each is kept 14 days from
    its ``created`` time (its folder's modification time when ``backup.json`` can't be read)
    and then deleted. A ``.part`` folder, a backup a stopped migrate left half written, is
    deleted at once: with the install lock held no backup is being written. The backup the
    state names is never touched here, nor anything that isn't a migrate backup.

    An install with no backups folder is left alone: not even the lock is taken, so nothing is
    written.

    Args:
        state_dir: The install's state directory.
        now: Returns the current time as an ISO string.

    Returns:
        One line per folder removed, oldest name first; empty when nothing was.

    Raises:
        InstallBusy: Another change holds the install lock. Nothing was touched.
        ManifestError: The release state is unreadable.
    """
    folder = backups_dir(state_dir)
    if not folder.is_dir():
        return []
    removed = []
    with install_lock(state_dir):
        current = state_mod.load(state_dir)
        named = current.migrate_backup if current is not None else None
        moment = _instant(now())
        for path in sorted(folder.iterdir()):
            if not path.is_dir() or path.is_symlink() or not path.name.startswith(_PREFIX):
                continue
            if path.name.endswith(_PART):
                if _BACKUP_NAME.match(path.name[: -len(_PART)]):
                    shutil.rmtree(path)
                    removed.append(
                        f"Removed {path.name}, a backup a stopped migrate left half written."
                    )
                continue
            if path.name == named or not _BACKUP_NAME.match(path.name):
                continue
            created = _created(path)
            if moment - created < PRUNE_AFTER:
                continue
            shutil.rmtree(path)
            removed.append(
                f"Removed the backup {path.name} from {created.date()}, which no migrate uses "
                "any more."
            )
    return removed


def _created(folder: Path) -> datetime:
    """When the backup in ``folder`` was taken: its ``backup.json`` says, else the folder's time."""
    try:
        meta = json.loads((folder / _META).read_text(encoding="utf-8"))
        return _instant(meta["created"])
    except (OSError, ValueError, TypeError, KeyError, ManifestError):
        return datetime.fromtimestamp(folder.stat().st_mtime, tz=UTC)


def dump_counts(dump_dir: Path) -> dict[str, int]:
    """Count each collection's documents in an arangodump folder, from its data files.

    Each collection has a ``<name>_<hash>.structure.json`` and one or more data files
    ``<name>_<hash>[.<n>].data.json``, gzipped (``.gz``) when arangodump compresses them, as
    3.12 does by default. A data file holds one document per line.

    Args:
        dump_dir: The arangodump output folder.

    Returns:
        ``{collection: documents}`` for every collection with a structure file.

    Raises:
        BackupCheckFailed: The folder has no readable ``dump.json``, its documents are wrapped
            in envelopes or VelocyPack (which this does not count), or a file is unreadable.
    """
    root = Path(dump_dir)
    meta = _dump_meta(root)
    if meta.get("useEnvelope") or meta.get("useVPack"):
        raise BackupCheckFailed("the graph dump is in a format whose documents cannot be counted")
    files = sorted(p.name for p in root.iterdir() if p.is_file())
    counts = {}
    for structure in sorted(root.glob("*" + _STRUCTURE)):
        try:
            name = json.loads(structure.read_text(encoding="utf-8"))["parameters"]["name"]
        except (OSError, ValueError, KeyError, TypeError):
            raise BackupCheckFailed(f"the graph dump's {structure.name} cannot be read") from None
        data = re.compile(re.escape(structure.name[: -len(_STRUCTURE)]) + _DATA)
        counts[name] = sum(_documents(root / f) for f in files if data.match(f))
    return counts


# --- the checks and the backup ---


def _entries(choices: Iterable[str], index: ReleaseIndex) -> list[ReleaseEntry]:
    """The index entries for ``choices``, in order and each once.

    Raises:
        ReleaseNotOffered: A name is not in the index.
        ValueError: There is no name.
    """
    entries: list[ReleaseEntry] = []
    for name in choices:
        entry = index.get(name)
        if entry is None:
            raise ReleaseNotOffered(name)
        if entry not in entries:
            entries.append(entry)
    if not entries:
        raise ValueError("choose at least one release to migrate to")
    return entries


def _not_single_release(state: state_mod.ReleaseState) -> str:
    """Why an install with this (not unfinished-migrate) release state cannot be migrated."""
    if state.migrated_at is not None:
        return "it was already migrated to per-release feeds"
    if state.held:
        names = ", ".join(repr(name) for name in sorted(state.held))
        return f"it already holds releases ({names}); it is not a single-release install"
    return (
        "it has a release state that holds no release, so it is not a single-release install; "
        "add releases instead"
    )


def _resume_backup_problem(
    state_dir: Path, name: str | None, endpoints: StoreEndpoints
) -> str | None:
    """What is wrong with the backup a resume would wipe under, or None. Reads only.

    The checks are the undo's own: the folder is there, ``backup.json`` is readable and of
    these stores, and nothing in the backup differs from it.

    Raises:
        ManifestError: ``name`` is not a backup folder name.
    """
    folder = _backup_folder(state_dir, str(name))
    if not folder.is_dir():
        return "is missing"
    try:
        meta = _read_meta(folder, str(name))
    except UndoRefused:
        return "is damaged (its backup.json cannot be read)"
    if meta["collection"] != endpoints.collection or meta["db"] != endpoints.database:
        return "is of another Qdrant collection or Arango database"
    damage = _backup_damage(folder, meta)
    return f"is damaged ({'; '.join(damage)})" if damage else None


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _held_now(state_dir: Path) -> list[str]:
    """The releases the state holds now, by name; none if it cannot be read."""
    try:
        state = state_mod.load(state_dir)
    except ManifestError:
        return []
    return sorted(state.held) if state is not None else []


def _live_counts(qdrant, ops: MigrateOps) -> dict[str, Any]:
    """The live stores' total counts: ``{"points": n, "collections": {name: documents}}``."""
    return {"points": qdrant.point_count(), "collections": dict(ops.kg_counts())}


def _wipe(qdrant, ops: MigrateOps) -> None:
    """Drop both KG generations, both search views, then the Qdrant collection."""
    for names in _GENERATIONS:
        ops.drop_kg(names)
    for names in _GENERATIONS:
        ops.drop_view(names["search_view"])
    qdrant.delete_collection()


def _take_backup(
    *,
    state_dir: Path,
    endpoints: StoreEndpoints,
    live: dict[str, Any],
    legacy_cursor: Path,
    now: Callable[[], str],
    ops: MigrateOps,
) -> str:
    """Step 2: back up into a ``.part`` folder, check it, publish it. Changes no store.

    Returns:
        The published folder's name (``migrate-<stamp>``).

    Raises:
        BackupCheckFailed: A check missed. The ``.part`` folder was removed.
    """
    created = now()
    folder = backups_dir(state_dir)
    folder.mkdir(parents=True, exist_ok=True)
    for stale in folder.glob(_PREFIX + "*" + _PART):  # an earlier backup that was killed
        if stale.is_dir() and not stale.is_symlink():
            shutil.rmtree(stale)
    name = _backup_name(folder, created)
    part = folder / (name + _PART)
    part.mkdir(mode=0o700)
    try:
        snapshot = Path(ops.snapshot_qdrant(part))
        dump = Path(ops.dump_arango(part / _DUMP_DIR))
        sources = {_CURSOR: legacy_cursor, _CURRENT_RELEASE: state_dir / _CURRENT_RELEASE}
        copies = {
            key: _copy_private(src, part / key) if src.is_file() else None
            for key, src in sources.items()
        }
        _check_backup(part, snapshot, dump, live, copies, endpoints.database)
        meta = {
            "schema": BACKUP_SCHEMA,
            "created": created,
            "collection": endpoints.collection,
            "db": endpoints.database,
            "counts": {
                "points": live["points"],
                "entities": _sum(live["collections"], _ENTITY_COLLECTIONS),
                "edges": _sum(live["collections"], _EDGE_COLLECTIONS),
            },
            "collections": dict(sorted(live["collections"].items())),
            "snapshot_sha256": _sha256(snapshot),
            "cursor_path": os.path.abspath(legacy_cursor),
            "cursor_sha256": _digest(copies[_CURSOR]),
            "current_release_sha256": _digest(copies[_CURRENT_RELEASE]),
        }
        _write_private(part / _META, (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode())
        _sync_tree(part)
        final = folder / name
        if final.exists():  # the install lock keeps every other writer out of this folder
            raise FileExistsError(errno.EEXIST, "a backup of that name exists", name)
        os.rename(part, final)
        _sync_dir(folder)
    except restore_ops.SnapshotChecksumError as exc:
        shutil.rmtree(part, ignore_errors=True)
        raise BackupCheckFailed(
            "the Qdrant snapshot does not match the checksum Qdrant reported for it"
        ) from exc
    except BaseException:
        shutil.rmtree(part, ignore_errors=True)
        raise
    return name


def _check_backup(
    part: Path,
    snapshot: Path,
    dump: Path,
    live: dict[str, Any],
    copies: dict[str, bytes | None],
    database: str,
) -> None:
    """R29's checks on a ``.part`` folder before anything live changes.

    Raises:
        BackupCheckFailed: The snapshot is not in the folder, the dump is of another database
            or misses a live collection or a document, or a copy differs from its original.
    """
    problems = []
    if snapshot != part / restore_ops.SNAPSHOT_FILE or not snapshot.is_file():
        problems.append("the Qdrant snapshot is not in the backup")
    if dump != part / _DUMP_DIR:
        problems.append("the graph dump is not in the backup")
    else:
        if _dump_meta(dump).get("database") != database:
            problems.append(f"the graph dump is not of the database {database}")
        dumped = dump_counts(dump)
        for coll, n in sorted(live["collections"].items()):
            if coll not in dumped:
                problems.append(f"the graph dump has no {coll}")
            elif dumped[coll] != n:
                problems.append(f"{coll} holds {n} documents but the dump has {dumped[coll]}")
    for key, label in _COPIES:
        original = copies[key]
        if original is not None and (part / key).read_bytes() != original:
            problems.append(f"the copy of the {label} differs from the original")
    if problems:
        raise BackupCheckFailed("; ".join(problems))


def _backup_name(folder: Path, created: str) -> str:
    """``migrate-<stamp>``, with ``-2``, ``-3``... when the name (or its ``.part``) is taken."""
    stem = _PREFIX + _UNSAFE.sub("-", created)
    for n in itertools.count(1):
        name = stem if n == 1 else f"{stem}-{n}"
        if not (folder / name).exists() and not (folder / (name + _PART)).exists():
            return name
    raise AssertionError("unreachable")  # pragma: no cover


def _backup_folder(state_dir: Path, name: str) -> Path:
    """Where the backup ``name`` lives.

    Raises:
        ManifestError: ``name`` is not a migrate backup's folder name (guards path traversal).
    """
    if not isinstance(name, str) or not _BACKUP_NAME.match(name):
        raise ManifestError(f"release state: migrate_backup {str(name)[:80]!r} is not a backup")
    return backups_dir(state_dir) / name


def _dump_meta(dump: Path) -> dict:
    """The dump's ``dump.json``.

    Raises:
        BackupCheckFailed: It is missing or unreadable.
    """
    try:
        meta = json.loads((dump / "dump.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BackupCheckFailed("the graph dump has no readable dump.json") from None
    if not isinstance(meta, dict):
        raise BackupCheckFailed("the graph dump has no readable dump.json")
    return meta


def _documents(path: Path) -> int:
    """How many documents (non-blank lines) one data file holds, gzipped or not.

    Raises:
        BackupCheckFailed: The file cannot be read or decompressed.
    """
    opener: Callable[..., Any] = gzip.open if path.name.endswith(".gz") else open
    try:
        with opener(path, "rb") as fh:
            return sum(1 for line in fh if line.strip())
    except (OSError, EOFError):
        raise BackupCheckFailed(f"the graph dump's {path.name} cannot be read") from None


def _sum(collections: dict[str, int], names: frozenset[str]) -> int:
    return sum(n for coll, n in collections.items() if coll in names)


def _copy_private(src: Path, dst: Path) -> bytes:
    """Copy ``src`` to ``dst`` (mode 0600); return the bytes read from ``src``."""
    data = Path(src).read_bytes()
    _write_private(Path(dst), data)
    return data


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _digest(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def _sync_tree(root: Path) -> None:
    """fsync every file and folder under ``root``: the backup is on disk before the wipe."""
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            fd = os.open(os.path.join(dirpath, name), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        _sync_dir(Path(dirpath))


def _sync_dir(path: Path) -> None:
    """fsync a folder, so a rename or new file in it is durable.

    A filesystem that cannot sync a folder (``EINVAL``) syncs its entries some other way.
    """
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
            raise
    finally:
        os.close(fd)


# --- the undo ---


def _read_meta(folder: Path, name: str) -> dict:
    """The backup's ``backup.json``, checked for every field the undo reads.

    Raises:
        UndoRefused: It is missing, unreadable or incomplete.
    """
    try:
        meta = json.loads((folder / _META).read_text(encoding="utf-8"))
        ok = (
            meta["schema"] == BACKUP_SCHEMA
            and isinstance(meta["collection"], str)
            and isinstance(meta["db"], str)
            and isinstance(meta["counts"]["points"], int)
            and isinstance(meta["collections"], dict)
            and isinstance(meta["snapshot_sha256"], str)
            and isinstance(meta["cursor_path"], str)
            and all(
                meta[k] is None or isinstance(meta[k], str)
                for k in ("cursor_sha256", "current_release_sha256")
            )
        )
    except (OSError, ValueError, KeyError, TypeError):
        ok = False
    if not ok:
        raise UndoRefused(f"the backup {name} is damaged (its {_META} cannot be read)")
    return meta


def _backup_damage(folder: Path, meta: dict) -> list[str]:
    """What in the backup no longer matches ``backup.json``; empty when it is whole. Reads only."""
    damage = []
    snapshot = folder / restore_ops.SNAPSHOT_FILE
    if not snapshot.is_file() or _sha256(snapshot) != meta["snapshot_sha256"]:
        damage.append("the Qdrant snapshot does not match its checksum")
    try:
        dumped = dump_counts(folder / _DUMP_DIR)
    except (BackupCheckFailed, OSError):
        damage.append("the graph dump cannot be read")
    else:
        if any(dumped.get(c) != n for c, n in meta["collections"].items()):
            damage.append("the graph dump does not hold the documents it held")
    for key, label in _COPIES:
        want = meta[f"{key}_sha256"]
        copy = folder / key
        if want is not None and (not copy.is_file() or _sha256(copy) != want):
            damage.append(f"the copy of the {label} does not match its checksum")
    return damage


def _count_problems(meta: dict, restored: dict[str, Any]) -> list[str]:
    """How the restored stores differ from the backup's counts; empty when they match."""
    off = []
    want_points, got_points = meta["counts"]["points"], restored["points"]
    if got_points != want_points:
        off.append(f"the collection holds {got_points} points, the backup {want_points}")
    want, got = meta["collections"], restored["collections"]
    for coll in sorted(set(want) | set(got)):
        if want.get(coll) != got.get(coll):
            off.append(f"{coll} holds {got.get(coll, 0)} documents, the backup {want.get(coll, 0)}")
    return off


def _put_back(copy: Path, dest: Path, sha256: str | None) -> None:
    """Restore a file from its backup copy; with no copy (it was absent), remove it."""
    if sha256 is None:
        dest.unlink(missing_ok=True)
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        tmp.write_bytes(copy.read_bytes())
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _staging_databases(
    state_dir: Path, current: state_mod.ReleaseState, index: ReleaseIndex | None, live_db: str
) -> list[str]:
    """The staging database of every release an add of the migrate could have run for.

    Each name is derived as ``add_release`` derives it, never matched by prefix. The live
    database is never among them.
    """
    releases = set(current.held) | set(state_mod.restoring_releases(state_dir))
    if index is not None:
        releases.update(index.names())
    names = (staging_database(release) for release in sorted(releases))
    return [name for name in names if name != live_db]


def _clear_release_files(state_dir: Path) -> None:
    """Remove what the release engine wrote beside the state, except its backups."""
    (state_dir / "newest_release").unlink(missing_ok=True)
    releases = state_dir / "releases"
    (releases / "offered.json").unlink(missing_ok=True)
    for marker in releases.glob("*.restoring"):
        marker.unlink(missing_ok=True)


def _instant(text: str) -> datetime:
    """Parse an ISO time; one without a zone is read as UTC.

    Raises:
        ManifestError: ``text`` is not an ISO time.
    """
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        raise ManifestError(f"release state: {str(text)[:40]!r} is not an ISO time") from None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
