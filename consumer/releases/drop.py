"""Drop one release from an install that holds several, and add one back.

A drop runs in a fixed order while it holds the install lock:

0. Journal part files a killed drop left (``drop-*.jsonl.zst.part``) are deleted.
1. ``preview_drop`` refuses a release the install does not hold, or the last one it holds,
   and counts what the drop will do. It writes nothing.
2. ``write_journal`` writes the before-image of every document the drop can change to
   ``<state>/releases/backups/drop-<R>-<stamp>.jsonl.zst``, under a name no journal in the
   folder has (a second drop in the same second gets ``-2``). Then the release's restoring
   marker, ``<state>/releases/<R>.restoring``, is written as ``{"op": "drop", ...}``. It
   replaces, in one step, the marker of an add that did not finish: the last thing asked for
   is to have the release gone, so no update may download it again by itself.
3. ``stores.remove_release_data`` removes the release.
4. The drop is checked four ways: the removal's counts equal the preview's, field by field;
   every other held release's counts equal the preview's; the release itself is gone from both
   stores; and, streaming the journal, every journaled edge still holds exactly the other
   releases' entries it held, every journaled entity exactly the other releases' tags, and no
   journaled entity the preview kept is gone.
5. When every check passes, the release leaves the state (and the default, if it was the
   default), the search defaults are published, the marker is deleted, and the release's
   journals are deleted, this drop's own included: the feed can download the release again.
   A release the index no longer offers cannot be downloaded again, so every journal of it is
   then kept, this drop's and the older ones: a drop killed part way and run again journals
   only what the killed run left, so an older journal can be the only full copy. Otherwise,
   or if step 3 or 4 fails,
   the state file is left as it was and the stores are put back from the journal, which is
   then checked the same way (every other release's counts and the release's own, and every
   journaled document as the journal has it). The journal is renamed
   ``...-rolled-back.jsonl.zst``, which no later drop deletes, and the error says whether the
   rollback is complete, naming the journal file. The drop's marker is deleted only when the
   rollback checks out complete and the release was whole before: one that an add or an
   earlier drop had left incomplete still is, and keeps the drop's marker.

A drop killed outright (SIGKILL, the OOM killer, a power cut) runs no rollback. Its marker then
stays: the next update reports the release ``needs-readd`` and incomplete and applies nothing
to it, and running the drop again (or adding the release again) finishes the job. A removal
killed after its edge pass can leave entities with no release and no edge; every removal ends
by sweeping those, so the drop run again deletes them too (and its preview counts them).

The preview's counts are worked out from reads alone, with the same ``release_ops`` rules the
removal uses; the drop is never run on a copy to find them. The undo for a finished drop is
adding the release again, from a fresh download (``readd_release``).
"""

from __future__ import annotations

import errno
import io
import itertools
import json
import os
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import zstandard

from consumer.releases import add as add_mod
from consumer.releases import state as state_mod
from consumer.releases import stores
from consumer.releases.errors import (
    DiskFull,
    LastReleaseRefused,
    ReleaseCheckFailed,
    ReleaseNotHeld,
)
from consumer.releases.index import ReleaseIndex
from consumer.releases.lock import install_lock
from consumer.releases.stores import ReleaseCounts
from embeddington import release_ops

JOURNAL_SCHEMA = 1
ARANGO_BATCH = 1000  # entity ids per query, and documents per bulk write when restoring
QDRANT_BATCH = 256  # points per scroll page and per upsert
_KINDS = ("point", "edge", "entity")
_UNSAFE = re.compile(r"[^0-9A-Za-z+._-]")
_SUFFIX = ".jsonl.zst"
_KEPT = "-rolled-back.jsonl.zst"  # a rolled-back drop's journal; never pruned


@dataclass(frozen=True)
class DropPreview:
    """What dropping one release does: promised by ``preview_drop``, reported by the drop.

    Attributes:
        release: The release being dropped.
        points: Its points, all deleted.
        edges_trimmed: Edges that keep another release's entries and lose only this one's.
        edges_deleted: Edges this release alone asserted.
        entities_untagged: Entities that lose this release's tag and stay.
        entities_deleted: Entities deleted: tagged with this release and left with no release
            and no edge, plus entities already untagged by an earlier drop whose last edge
            this drop deletes, plus entities an earlier drop that did not finish left with no
            release and no edge (the sweep).
        others: Every other held release's counts, which the drop must leave as they are.
        offered: The release index still offers the release, so a re-add can download it
            again. When it does not, the drop cannot be undone, and its journal is kept.
        default_reset: The release is the install's named default, so the default goes back
            to "current".
        journal: Where the drop's before-images are kept: set only after a verified drop of a
            release the index no longer offers, whose journals (this one and any older one)
            are all kept. None in a preview, and after a verified drop of an offered release,
            whose journals are deleted.
    """

    release: str
    points: int
    edges_trimmed: int
    edges_deleted: int
    entities_untagged: int
    entities_deleted: int
    others: dict[str, ReleaseCounts]
    offered: bool
    default_reset: bool = False
    journal: Path | None = None


def backups_dir(state_dir: Path) -> Path:
    """Return ``<state>/releases/backups``, where drop journals live."""
    return Path(state_dir) / "releases" / "backups"


def preview_drop(name: str, *, state, qdrant, arango, index: ReleaseIndex) -> DropPreview:
    """Count what dropping ``name`` would do, reading only.

    Args:
        name: The release to drop.
        state: The install's ``ReleaseState``, or None when it has none.
        qdrant: A Qdrant writer.
        arango: An Arango writer.
        index: The release index, to say whether the release is still offered.

    Returns:
        The counts ``drop_release`` then reports, every other held release's counts, whether
        the release is still offered, and whether the default would be reset.

    Raises:
        ReleaseNotHeld: The install does not hold ``name`` (or has no release state).
        LastReleaseRefused: ``name`` is the only release the install holds.
        RecordError: A stored edge or entity is malformed; the drop would refuse it too.
    """
    return _preview(name, state=state, qdrant=qdrant, arango=arango, index=index)[0]


def _preview(name: str, *, state, qdrant, arango, index) -> tuple[DropPreview, _Plan]:
    """``preview_drop``, with the plan behind it (which entities it expects to delete)."""
    if state is None or name not in state.held:
        raise ReleaseNotHeld(name)
    if len(state.held) == 1:
        raise LastReleaseRefused(name)
    plan = _plan(name, arango)
    preview = DropPreview(
        release=name,
        points=qdrant.count_points_in_release(name),
        edges_trimmed=plan.edges_trimmed,
        edges_deleted=plan.edges_deleted,
        entities_untagged=plan.entities_untagged,
        entities_deleted=plan.entities_deleted,
        others={
            other: stores.count_release(qdrant, arango, other)
            for other in sorted(state.held)
            if other != name
        },
        offered=index.get(name) is not None,
        default_reset=state.default_release == name,
    )
    return preview, plan


@dataclass
class _Plan:
    """The edge and entity counts of a drop, worked out without writing.

    ``deleted`` holds the keys of the entities the drop is expected to delete, so the drop can
    tell an entity it should have deleted from one it should have kept.
    """

    edges_trimmed: int = 0
    edges_deleted: int = 0
    entities_untagged: int = 0
    entities_deleted: int = 0
    deleted: set[str] = field(default_factory=set)


def _plan(release: str, arango) -> _Plan:
    """Walk the edge pass, the entity pass, the orphan pass and the sweep of a removal, reading.

    ``stores.remove_release_data`` deletes an edge when ``trim_edge_provenance`` leaves it
    nothing, and asks whether an entity has edges AFTER that. Here the same question is asked
    of the live graph with the doomed edges left out.
    """
    plan = _Plan()
    doomed: dict[str, list[str]] = {}  # entity handle -> keys of doomed edges at either end
    for batch in arango.iter_edges_with_release(release):
        for edge in batch:
            if release_ops.trim_edge_provenance(edge, release) is None:
                plan.edges_deleted += 1
                for end in {edge["_from"], edge["_to"]}:
                    doomed.setdefault(end, []).append(edge["_key"])
            else:
                plan.edges_trimmed += 1

    def deleted(entities: list[dict]) -> list[str]:
        handles = [arango.entity_id(e["_key"]) for e in entities]
        gone = [key for handle in handles for key in doomed.get(handle, ())]
        touched = arango.entity_ids_with_edges_excluding(handles, gone)
        keys = [
            e["_key"]
            for e, handle in zip(entities, handles, strict=True)
            if release_ops.drop_release_from_entity(e, release, handle in touched) is None
        ]
        plan.deleted.update(keys)
        return keys

    for batch in arango.iter_entities_tagged(release):
        gone = len(deleted(batch))
        plan.entities_deleted += gone
        plan.entities_untagged += len(batch) - gone

    # The orphan pass: an entity an earlier drop left bare (no release, kept by an edge) goes
    # when this drop deletes its last edge. Only the ends of deleted edges are looked at.
    for keys in _chunks(sorted({handle.split("/", 1)[1] for handle in doomed}), ARANGO_BATCH):
        bare = [e for e in arango.get_entities(keys).values() if _is_bare(e)]
        if bare:
            plan.entities_deleted += len(deleted(bare))

    # The sweep: a bare entity that no edge touches even now (a drop killed before its orphan
    # pass left it) goes too. One with any edge is the orphan pass's, counted above or kept.
    # The removal picks them with this same selection, so the two counts cannot drift apart.
    for _, keys in stores.sweep_pages(arango, release):
        plan.deleted.update(keys)
        plan.entities_deleted += len(keys)
    return plan


def _is_bare(entity: dict) -> bool:
    """Whether an entity has a ``releases`` list and it is empty (as the orphan pass asks)."""
    releases = entity.get("releases")
    return isinstance(releases, list) and not releases


def _chunks(items: Iterable[Any], size: int) -> Iterator[list[Any]]:
    buf: list[Any] = []
    for item in items:
        buf.append(item)
        if len(buf) >= size:
            yield buf
            buf = []
    if buf:
        yield buf


# --- the journal ---


def write_journal(
    release: str, *, qdrant, arango, path: Path, now: Callable[[], str] | None = None
) -> Path:
    """Write the before-image of every document a drop of ``release`` can change.

    The journal is zstd-compressed JSON lines, written as it is read (no release's points are
    held in memory), to a part file that is renamed into place only when complete. Its mode is
    0600. The first line is ``{"kind": "header", "release", "schema": 1, "created"}``; every
    other line is ``{"kind": "point" | "edge" | "entity", "doc": ...}`` and holds, as full
    documents:

    - every point of the release, with its vector;
    - every edge with an entry for the release;
    - every entity with an empty ``releases`` list. The orphan pass deletes one when it deletes
      its last edge, and the sweep one that no edge touches; all of them are kept, not only
      the ones the preview expects to go, so a faulty trim or sweep can be undone as well;
    - every entity tagged with the release.

    The journal is moved into place only if nothing is at ``path``: it never replaces a file.

    Args:
        release: The release.
        qdrant: A Qdrant writer.
        arango: An Arango writer.
        path: Where to write it; its folder is created if missing.
        now: Returns the time for the header, as an ISO string; the UTC time when None.

    Returns:
        ``path``.

    Raises:
        FileExistsError: A file is already at ``path``; it is left as it was.
        DiskFull: The disk filled up while it was written (``ENOSPC``); the part file is
            removed, as on any failure.
    """
    path = Path(path)
    created = now() if now is not None else datetime.now(UTC).isoformat(timespec="seconds")
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), 0o600)
            with zstandard.ZstdCompressor().stream_writer(fh, closefd=False) as sink:
                header = {"kind": "header", "release": release, "schema": JOURNAL_SCHEMA}
                _line(sink, {**header, "created": created})
                _journal_docs(sink, release, qdrant, arango)
            fh.flush()
            os.fsync(fh.fileno())  # on disk before the drop changes anything
        _move_no_clobber(part, path)
    except BaseException as exc:
        part.unlink(missing_ok=True)
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            raise DiskFull("the drop's journal", path.parent) from exc
        raise
    return path


def _move_no_clobber(src: Path, dst: Path) -> None:
    """Rename ``src`` to ``dst``, never replacing a file already at ``dst``.

    A hard link fails when ``dst`` exists, where ``os.replace`` would replace it. On a
    filesystem without hard links the check and the rename are two steps; the install lock
    keeps every other drop out between them.

    Raises:
        FileExistsError: ``dst`` exists (the error names its file name only).
    """
    try:
        os.link(src, dst)
    except FileExistsError:
        raise FileExistsError(errno.EEXIST, "a journal of that name exists", dst.name) from None
    except OSError:
        if dst.exists():
            raise FileExistsError(errno.EEXIST, "a journal of that name exists", dst.name) from None
        os.replace(src, dst)
        return
    src.unlink()


def _journal_path(folder: Path, release: str, created: str) -> Path:
    """Name a drop's journal so that it is no journal already in ``folder``, kept or not.

    The name is ``drop-<release>-<stamp>.jsonl.zst``; when that, or its rolled-back form, is
    taken (a retry in the same second), ``-2``, ``-3`` and so on go after the stamp.
    """
    stem = f"drop-{release}-{_UNSAFE.sub('-', created)}"
    for n in itertools.count(1):
        base = stem if n == 1 else f"{stem}-{n}"
        if not (folder / (base + _SUFFIX)).exists() and not (folder / (base + _KEPT)).exists():
            return folder / (base + _SUFFIX)
    raise AssertionError("unreachable")  # pragma: no cover


def _line(sink, record: dict) -> None:
    sink.write(json.dumps(record, sort_keys=True).encode("utf-8") + b"\n")


def _journal_docs(sink, release: str, qdrant, arango) -> None:
    for page in qdrant.scroll_points_in_release(release, batch=QDRANT_BATCH):
        for point in page:
            _line(sink, {"kind": "point", "doc": point})
    for batch in arango.iter_edges_with_release(release):
        for edge in batch:
            _line(sink, {"kind": "edge", "doc": edge})
    # Every bare entity: every page the sweep's selection reads, so whatever it picks is kept.
    # The orphan pass's candidates (bare entities at the ends of the release's edges) are
    # among them too.
    for candidates, _ in stores.sweep_pages(arango, release):
        for entity in candidates:
            _line(sink, {"kind": "entity", "doc": entity})
    for batch in arango.iter_entities_tagged(release):
        for entity in batch:
            _line(sink, {"kind": "entity", "doc": entity})


def _read_journal(path: Path, kind: str) -> Iterator[dict]:
    """Yield the documents of one kind from a journal, streaming."""
    with open(path, "rb") as fh, zstandard.ZstdDecompressor().stream_reader(fh) as raw:
        for text in io.TextIOWrapper(raw, encoding="utf-8"):
            if text.strip():
                record = json.loads(text)
                if record.get("kind") == kind:
                    yield record["doc"]


def _journal_release(path: Path) -> str | None:
    """The release a journal's header names, or None when it has no readable header."""
    try:
        with open(path, "rb") as fh, zstandard.ZstdDecompressor().stream_reader(fh) as raw:
            header = json.loads(io.TextIOWrapper(raw, encoding="utf-8").readline())
    except (OSError, ValueError, zstandard.ZstdError):
        return None
    if isinstance(header, dict) and header.get("kind") == "header":
        name = header.get("release")
        return name if isinstance(name, str) else None
    return None


def _restore(path: Path, qdrant, arango) -> None:
    """Write a journal's before-images back: entities first, then edges, then points.

    Each write replaces the document with the same key, or creates it if the drop deleted it.
    """
    for batch in _chunks(_read_journal(path, "entity"), ARANGO_BATCH):
        arango.put_entities(batch)
    for batch in _chunks(_read_journal(path, "edge"), ARANGO_BATCH):
        arango.put_edges(batch)
    qdrant.upsert_points(
        ((p["id"], p["vector"], p["payload"]) for p in _read_journal(path, "point")),
        batch=QDRANT_BATCH,
    )


def _keep(journal: Path) -> tuple[Path, bool]:
    """Rename a rolled-back drop's journal to its ``-rolled-back`` name, which is never pruned.

    Returns:
        Where the journal now is, and whether it was renamed. A journal that could not be
        renamed is left, whole, under its own name.
    """
    kept = journal.with_name(journal.name.removesuffix(_SUFFIX) + _KEPT)
    try:
        _move_no_clobber(journal, kept)
    except OSError:
        return journal, False
    return kept, True


def _roll_back(
    journal: Path, before: dict[str, ReleaseCounts], qdrant, arango
) -> tuple[str, Exception | None, bool]:
    """Put the stores back from ``journal``, check them, and say how that went.

    The check is every count in ``before`` (each other held release's, and the dropped
    release's own) and every journaled edge and entity, which must be as the journal has it.
    The message names the journal by its file name only.

    Args:
        journal: The drop's journal.
        before: The counts of every held release, the dropped one included, before the drop.
        qdrant: The live Qdrant writer.
        arango: The live Arango writer.

    Returns:
        A sentence for the error, the exception that stopped the restore (if one did), and
        whether the restore was written and checked in full. Only such a rollback says the
        stores were rolled back.
    """
    kept, renamed = _keep(journal)
    where = f"journal is kept as {kept.name}"
    if not renamed:
        where += " (it could not be marked as kept: move it aside before dropping it again)"
    try:
        _restore(kept, qdrant, arango)
    except Exception as exc:
        message = (
            f"putting the stores back from the journal failed ({type(exc).__name__}), "
            f"so the restore is INCOMPLETE; the {where}"
        )
        return message, exc, False
    try:
        off = _restore_problems(kept, before, qdrant, arango)
    except Exception as exc:
        message = (
            "the stores were put back from the journal, but checking them failed "
            f"({type(exc).__name__}), so the restore may be INCOMPLETE; the {where}"
        )
        return message, exc, False
    if off:
        message = (
            "the stores were put back from the journal, but the restore is INCOMPLETE "
            f"({'; '.join(off)}); the {where}"
        )
        return message, None, False
    done = f"the stores were rolled back to how they were before the drop, and its {where}"
    return done, None, True


def _delete_part_journals(folder: Path) -> None:
    """Delete the journal part files (``drop-*.jsonl.zst.part``) a killed drop left in ``folder``.

    A part file is never a whole journal: ``write_journal`` renames it into place only once it
    is complete. Only a drop writes them, and the install lock keeps every other drop out, so
    any part file here is a dead drop's. Nothing else in the folder (a migrate's backup among
    it) is touched.
    """
    if not folder.is_dir():
        return
    for part in folder.glob(f"drop-*{_SUFFIX}.part"):
        if part.is_file():
            part.unlink(missing_ok=True)


def _delete_journals(folder: Path, release: str) -> None:
    """Delete every journal of ``release`` in ``folder`` except the rolled-back ones.

    A rolled-back drop's journal (``...-rolled-back.jsonl.zst``) is never deleted. A release's
    name can be another's prefix (``a`` and ``a-x``), so a file counts as this release's only
    when its header names it.
    """
    for path in folder.glob(f"drop-{release}-*{_SUFFIX}"):
        if path.name.endswith(_KEPT):
            continue
        if _journal_release(path) == release:
            path.unlink(missing_ok=True)


# --- the checks ---


def _pairs(path: Path, kind: str, fetch) -> Iterator[tuple[dict, dict | None]]:
    """Yield each journaled document of ``kind`` with the store's copy now (None if gone).

    Streams the journal: ``ARANGO_BATCH`` documents are read, and fetched, at a time.
    """
    for batch in _chunks(_read_journal(path, kind), ARANGO_BATCH):
        now = fetch([doc["_key"] for doc in batch])
        for doc in batch:
            yield doc, now.get(doc["_key"])


def _other_entries(edge: dict | None, release: str) -> list[dict]:
    """An edge's provenance entries for every release but ``release``, in canonical order."""
    if edge is None:
        return []
    entries = edge.get("provenance") or []
    return release_ops.canonical_provenance(e for e in entries if e.get("release") != release)


def _other_tags(entity: dict | None, release: str) -> list[str]:
    """An entity's ``releases`` without ``release``; nothing for a deleted entity."""
    if entity is None:
        return []
    return [r for r in entity.get("releases") or [] if r != release]


def _plain(doc: dict) -> dict:
    """A stored document without the fields the store sets itself."""
    return {k: v for k, v in doc.items() if k not in ("_id", "_rev")}


def _many(n: int, noun: str) -> str:
    """``1 edge``, ``2 edges``, ``1 entity``, ``3 entities``."""
    plural = noun[:-1] + "ies" if noun.endswith("y") else noun + "s"
    return f"{n} {noun if n == 1 else plural}"


def _left_problems(name: str, left: ReleaseCounts) -> list[str]:
    """What of the dropped release the stores still hold after its removal, if anything.

    Nothing else checks this: the journal checks compare every document without the release,
    so they cannot see a point, tag or entry of the release itself that the removal missed.
    """
    if left == ReleaseCounts(0, 0, 0):
        return []
    held = ", ".join(
        f"{f.name} {getattr(left, f.name)}" for f in fields(ReleaseCounts) if getattr(left, f.name)
    )
    return [f"the removal left {name!r} in the stores ({held})"]


def _removal_problems(
    preview: DropPreview, removed: stores.RemovalCounts, after: dict[str, ReleaseCounts]
) -> list[str]:
    """What the removal's counts and the other releases' counts got wrong, if anything."""
    problems = []
    wrong = [
        f"{f.name} {getattr(removed, f.name)}, previewed {getattr(preview, f.name)}"
        for f in fields(stores.RemovalCounts)
        if getattr(removed, f.name) != getattr(preview, f.name)
    ]
    if wrong:
        problems.append(f"the removal's counts differ from the preview ({', '.join(wrong)})")
    if after != preview.others:
        problems.append(_describe(preview.others, after))
    return problems


def _document_problems(path: Path, release: str, deleted: set[str], arango) -> list[str]:
    """Check every journaled edge and entity after a removal, streaming the journal.

    An edge must hold exactly the other releases' entries it held (none, if it is gone). An
    entity must hold exactly the other releases' tags it held (none, if it is gone), and may
    be gone only if the preview expected it to go.

    Args:
        path: The drop's journal.
        release: The release dropped.
        deleted: The keys of the entities the preview expected the drop to delete.
        arango: The live Arango writer.

    Returns:
        One sentence per kind of fault found; empty when every document is right.
    """
    problems = []
    edges = sum(
        1
        for was, now in _pairs(path, "edge", arango.get_edges)
        if _other_entries(was, release) != _other_entries(now, release)
    )
    if edges:
        problems.append(f"{_many(edges, 'edge')} lost or changed another release's entries")
    tags = held = 0
    for was, now in _pairs(path, "entity", arango.get_entities):
        if _other_tags(was, release) != _other_tags(now, release):
            tags += 1
        elif now is None and was["_key"] not in deleted:
            held += 1
    if tags:
        problems.append(f"{_many(tags, 'entity')} lost or gained another release's tag")
    if held:
        verb = "was" if held == 1 else "were"
        problems.append(f"{_many(held, 'bare entity')} that an edge still holds {verb} deleted")
    return problems


def _restore_problems(path: Path, before: dict[str, ReleaseCounts], qdrant, arango) -> list[str]:
    """Check the stores after a restore: every count as before, every document as journaled."""
    off = []
    for name in sorted(before):
        now = stores.count_release(qdrant, arango, name)
        if now != before[name]:
            off.append(f"the counts of {name!r} are still off ({_moved(before[name], now)})")
    for kind, fetch in (("edge", arango.get_edges), ("entity", arango.get_entities)):
        n = sum(
            1 for was, now in _pairs(path, kind, fetch) if now is None or _plain(now) != _plain(was)
        )
        if n:
            verb = "is" if n == 1 else "are"
            off.append(f"{_many(n, kind)} {verb} not as the journal has it")
    return off


# --- the drop ---


def drop_release(
    name: str,
    *,
    state_dir: Path,
    qdrant,
    arango,
    now: Callable[[], str],
    index: ReleaseIndex,
) -> DropPreview:
    """Drop one held release, check every other held release, and roll back on a mismatch.

    Holds the install lock for the whole run. The steps and what each failure leaves are in
    the module docstring.

    Args:
        name: The release to drop.
        state_dir: The install's state directory.
        qdrant: The live Qdrant writer.
        arango: The live Arango writer.
        now: Returns the current time as an ISO string; it stamps the journal.
        index: The release index, for publishing the search defaults.

    Returns:
        What the drop did. Its counts equal ``preview_drop``'s. ``journal`` is set only when the
        journals are kept (this one and any older one): the release is no longer offered.

    Raises:
        InstallBusy: Another change holds the install lock; nothing was read or written.
        MigrateUnfinished: An earlier migrate of this install did not finish (or, as
            ``UndoUnfinished``, an earlier undo); nothing beyond the state was read, and
            nothing was written.
        ReleaseNotHeld: The install does not hold ``name``.
        LastReleaseRefused: ``name`` is the only held release.
        ReleaseCheckFailed: A check after the removal failed; the state is unchanged, the
            stores were put back from the journal, and the detail says whether that rollback
            checked out or is INCOMPLETE, naming the kept journal file. An INCOMPLETE rollback
            leaves the drop's restoring marker, so the release reads incomplete.
        StoreWriteError, RecordError: The removal or a check failed part way; the stores were
            put back the same way, the state is unchanged, and the error is raised again with
            a note saying how the rollback went. The marker is left as for a failed check.
    """
    with install_lock(state_dir):
        current = state_mod.load(state_dir)
        state_mod.refuse_unfinished(current)
        folder = backups_dir(state_dir)
        _delete_part_journals(folder)
        if current is None:
            raise ReleaseNotHeld(name)
        preview, plan = _preview(name, state=current, qdrant=qdrant, arango=arango, index=index)
        before = {**preview.others, name: stores.count_release(qdrant, arango, name)}
        created = now()
        journal = _journal_path(folder, name, created)
        write_journal(name, qdrant=qdrant, arango=arango, path=journal, now=lambda: created)
        # From here a kill leaves the drop's marker: the release reads incomplete until a drop or
        # an add of it finishes. It replaces an unfinished add's, which an update that a person
        # starts would go on with: that would download what this person wants gone.
        marker = state_mod.restoring_path(state_dir, name)
        marked_before = marker.exists()
        if state_mod.restoring_op(state_dir, name) != "drop":
            state_mod.write_restoring(state_dir, name, "drop", created)

        try:
            removed = stores.remove_release_data(name, qdrant=qdrant, arango=arango)
            after = {other: stores.count_release(qdrant, arango, other) for other in preview.others}
            problems = _removal_problems(preview, removed, after)
            problems += _left_problems(name, stores.count_release(qdrant, arango, name))
            problems += _document_problems(journal, name, plan.deleted, arango)
            if not problems:
                del current.held[name]  # its cursor goes with it
                if preview.default_reset:
                    current.default_release = state_mod._CURRENT
                state_mod.save(state_dir, current)
        except BaseException as exc:
            note, _, complete = _roll_back(journal, before, qdrant, arango)
            exc.add_note(note)
            if complete and not marked_before:
                marker.unlink(missing_ok=True)
            raise
        if problems:
            rollback, cause, complete = _roll_back(journal, before, qdrant, arango)
            if complete and not marked_before:
                marker.unlink(missing_ok=True)
            raise ReleaseCheckFailed(name, f"{'; '.join(problems)}; {rollback}") from cause

        state_mod.publish_search_defaults(state_dir, current, index)
        marker.unlink(missing_ok=True)
        # A verified drop's journals have done their job: the feed can download the release
        # again. A release the index no longer offers cannot be downloaded, so all of them are
        # kept: when this drop re-ran a killed one, this journal holds only what the killed run
        # left, and the killed run's journal is the only full copy (R58).
        kept = None
        if preview.offered:
            _delete_journals(folder, name)
        else:
            kept = journal
        return DropPreview(
            release=name,
            points=removed.points,
            edges_trimmed=removed.edges_trimmed,
            edges_deleted=removed.edges_deleted,
            entities_untagged=removed.entities_untagged,
            entities_deleted=removed.entities_deleted,
            others=after,
            offered=preview.offered,
            default_reset=preview.default_reset,
            journal=kept,
        )


def _describe(before: dict[str, ReleaseCounts], after: dict[str, ReleaseCounts]) -> str:
    """Name each release whose counts moved and how, e.g. "'b' (edges 2 to 1)"."""
    moved = [
        f"{name!r} ({_moved(before[name], after[name])})"
        for name in sorted(before)
        if before[name] != after[name]
    ]
    return f"the drop changed the counts of {', '.join(moved)}"


def _moved(was: ReleaseCounts, now: ReleaseCounts) -> str:
    """The counts that differ, e.g. "points 2 to 1, edges 3 to 2"."""
    return ", ".join(
        f"{f.name} {getattr(was, f.name)} to {getattr(now, f.name)}"
        for f in fields(ReleaseCounts)
        if getattr(was, f.name) != getattr(now, f.name)
    )


# --- re-add ---


def readd_release(entry, **add_kwargs) -> add_mod.AddResult:
    """Add a release again, replacing whatever of it the stores hold.

    It is ``add_release(entry, readd=True, ...)``: it always starts from the newest baseline
    and never from the release's old cursor, and takes the same keyword arguments (``index``
    among them). A release the install still holds keeps its mode: ``mode`` must be the mode
    it is held with, or ``ValueError`` is raised before anything is fetched.

    Args:
        entry: The release, from the release index.
        **add_kwargs: Every other ``add_release`` keyword argument.

    Returns:
        What the add did.
    """
    return add_mod.add_release(entry, readd=True, **add_kwargs)
