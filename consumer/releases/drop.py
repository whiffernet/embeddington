"""Drop one release from an install that holds several, and add one back.

A drop runs in a fixed order while it holds the install lock:

1. ``preview_drop`` refuses a release the install does not hold, or the last one it holds,
   and counts what the drop will do. It writes nothing.
2. ``write_journal`` writes the before-image of every document the drop can change to
   ``<state>/releases/backups/drop-<R>-<stamp>.jsonl.zst``.
3. ``stores.remove_release_data`` removes the release.
4. Every other held release's counts are checked against the preview's.
5. On a match, the release leaves the state (and the default, if it was the default),
   the search defaults are published, and older journals for the release are deleted.
   On a mismatch, or if step 3 or 4 fails, the journal is written back and the state file
   is left as it was.

The preview's counts are worked out from reads alone, with the same ``release_ops`` rules the
removal uses; the drop is never run on a copy to find them. The undo for a finished drop is
adding the release again, from a fresh download (``readd_release``).
"""

from __future__ import annotations

import io
import json
import os
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import zstandard

from consumer.releases import add as add_mod
from consumer.releases import state as state_mod
from consumer.releases import stores
from consumer.releases.errors import LastReleaseRefused, ReleaseCheckFailed, ReleaseNotHeld
from consumer.releases.index import ReleaseIndex
from consumer.releases.lock import install_lock
from consumer.releases.stores import ReleaseCounts
from embeddington import release_ops

JOURNAL_SCHEMA = 1
ARANGO_BATCH = 1000  # entity ids per query, and documents per bulk write when restoring
QDRANT_BATCH = 256  # points per scroll page and per upsert
_KINDS = ("point", "edge", "entity")
_UNSAFE = re.compile(r"[^0-9A-Za-z+._-]")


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
            this drop deletes.
        others: Every other held release's counts, which the drop must leave as they are.
        default_reset: The release is the install's named default, so the default goes back
            to "current".
        journal: Where the drop wrote its before-images; None in a preview.
    """

    release: str
    points: int
    edges_trimmed: int
    edges_deleted: int
    entities_untagged: int
    entities_deleted: int
    others: dict[str, ReleaseCounts]
    default_reset: bool = False
    journal: Path | None = None


def backups_dir(state_dir: Path) -> Path:
    """Return ``<state>/releases/backups``, where drop journals live."""
    return Path(state_dir) / "releases" / "backups"


def preview_drop(name: str, *, state, qdrant, arango) -> DropPreview:
    """Count what dropping ``name`` would do, reading only.

    Args:
        name: The release to drop.
        state: The install's ``ReleaseState``, or None when it has none.
        qdrant: A Qdrant writer.
        arango: An Arango writer.

    Returns:
        The counts ``drop_release`` then reports, every other held release's counts, and
        whether the default would be reset.

    Raises:
        ReleaseNotHeld: The install does not hold ``name`` (or has no release state).
        LastReleaseRefused: ``name`` is the only release the install holds.
        RecordError: A stored edge or entity is malformed; the drop would refuse it too.
    """
    if state is None or name not in state.held:
        raise ReleaseNotHeld(name)
    if len(state.held) == 1:
        raise LastReleaseRefused(name)
    plan = _plan(name, arango)
    return DropPreview(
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
        default_reset=state.default_release == name,
    )


@dataclass
class _Plan:
    """The edge and entity counts of a drop, worked out without writing."""

    edges_trimmed: int = 0
    edges_deleted: int = 0
    entities_untagged: int = 0
    entities_deleted: int = 0


def _plan(release: str, arango) -> _Plan:
    """Walk the edge pass, the entity pass and the orphan pass of a removal, reading only.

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

    def deleted(entities: list[dict]) -> int:
        handles = [arango.entity_id(e["_key"]) for e in entities]
        gone = [key for handle in handles for key in doomed.get(handle, ())]
        touched = arango.entity_ids_with_edges_excluding(handles, gone)
        return sum(
            1
            for e, handle in zip(entities, handles, strict=True)
            if release_ops.drop_release_from_entity(e, release, handle in touched) is None
        )

    for batch in arango.iter_entities_tagged(release):
        gone = deleted(batch)
        plan.entities_deleted += gone
        plan.entities_untagged += len(batch) - gone

    # The orphan pass: an entity an earlier drop left bare (no release, kept by an edge) goes
    # when this drop deletes its last edge. Only the ends of deleted edges are looked at.
    for keys in _chunks(sorted({handle.split("/", 1)[1] for handle in doomed}), ARANGO_BATCH):
        bare = [e for e in arango.get_entities(keys).values() if _is_bare(e)]
        if bare:
            plan.entities_deleted += deleted(bare)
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
    - every entity tagged with the release;
    - every entity with an empty ``releases`` list at either end of such an edge. The orphan
      pass deletes these when it deletes their last edge; all of them are kept, not only the
      ones the preview expects to go, so a faulty trim can be undone as well.

    Args:
        release: The release.
        qdrant: A Qdrant writer.
        arango: An Arango writer.
        path: Where to write it; its folder is created if missing.
        now: Returns the time for the header, as an ISO string; the UTC time when None.

    Returns:
        ``path``.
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
        os.replace(part, path)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return path


def _line(sink, record: dict) -> None:
    sink.write(json.dumps(record, sort_keys=True).encode("utf-8") + b"\n")


def _journal_docs(sink, release: str, qdrant, arango) -> None:
    for page in qdrant.scroll_points_in_release(release, batch=QDRANT_BATCH):
        for point in page:
            _line(sink, {"kind": "point", "doc": point})
    bare_seen: set[str] = set()
    for batch in arango.iter_edges_with_release(release):
        ends = set()
        for edge in batch:
            _line(sink, {"kind": "edge", "doc": edge})
            ends.update(handle.split("/", 1)[1] for handle in (edge["_from"], edge["_to"]))
        for key, entity in sorted(arango.get_entities(sorted(ends - bare_seen)).items()):
            if _is_bare(entity):
                bare_seen.add(key)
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


def _restore_after(exc: BaseException, path: Path, qdrant, arango) -> None:
    """Put the stores back after ``exc``; if that fails too, say so on ``exc``."""
    try:
        _restore(path, qdrant, arango)
    except Exception as restore_exc:
        exc.add_note(
            f"putting the stores back from the drop journal {path.name} failed too "
            f"({type(restore_exc).__name__}); the journal is kept"
        )


def _delete_older_journals(folder: Path, release: str, keep: Path) -> None:
    """Delete every journal of ``release`` in ``folder`` except ``keep``.

    A release's name can be another's prefix (``a`` and ``a-x``), so a file counts as this
    release's only when its header names it.
    """
    for path in folder.glob(f"drop-{release}-*.jsonl.zst"):
        if path != keep and _journal_release(path) == release:
            path.unlink(missing_ok=True)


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
        What the drop did, with where its journal is. Its counts equal ``preview_drop``'s.

    Raises:
        InstallBusy: Another change holds the install lock; nothing was read or written.
        ReleaseNotHeld: The install does not hold ``name``.
        LastReleaseRefused: ``name`` is the only held release.
        ReleaseCheckFailed: Another release's counts changed; every document was put back
            from the journal and the state is unchanged.
        StoreWriteError, RecordError: The removal failed part way; every document was put
            back from the journal, the state is unchanged, and the error is raised again.
    """
    with install_lock(state_dir):
        current = state_mod.load(state_dir)
        preview = preview_drop(name, state=current, qdrant=qdrant, arango=arango)
        created = now()
        folder = backups_dir(state_dir)
        journal = folder / f"drop-{name}-{_UNSAFE.sub('-', created)}.jsonl.zst"
        write_journal(name, qdrant=qdrant, arango=arango, path=journal, now=lambda: created)

        try:
            removed = stores.remove_release_data(name, qdrant=qdrant, arango=arango)
            after = {other: stores.count_release(qdrant, arango, other) for other in preview.others}
            if after == preview.others:
                del current.held[name]  # its cursor goes with it
                if preview.default_reset:
                    current.default_release = state_mod._CURRENT
                state_mod.save(state_dir, current)
        except BaseException as exc:
            _restore_after(exc, journal, qdrant, arango)
            raise
        if after != preview.others:
            changed = _describe(preview.others, after)
            try:
                _restore(journal, qdrant, arango)
            except Exception as restore_exc:
                raise ReleaseCheckFailed(
                    name,
                    f"{changed}; putting the stores back from the journal {journal.name} failed "
                    f"too ({type(restore_exc).__name__}), and the journal is kept",
                ) from restore_exc
            raise ReleaseCheckFailed(name, f"{changed}; the stores were put back as they were")

        state_mod.publish_search_defaults(state_dir, current, index)
        state_mod.restoring_path(state_dir, name).unlink(missing_ok=True)
        _delete_older_journals(folder, name, keep=journal)
        return DropPreview(
            release=name,
            points=removed.points,
            edges_trimmed=removed.edges_trimmed,
            edges_deleted=removed.edges_deleted,
            entities_untagged=removed.entities_untagged,
            entities_deleted=removed.entities_deleted,
            others=after,
            default_reset=preview.default_reset,
            journal=journal,
        )


def _describe(before: dict[str, ReleaseCounts], after: dict[str, ReleaseCounts]) -> str:
    """Name each release whose counts moved and how, e.g. "'b' (edges 2 to 1)"."""
    moved = []
    for name in sorted(before):
        was, now = before[name], after[name]
        what = [
            f"{f.name} {getattr(was, f.name)} to {getattr(now, f.name)}"
            for f in fields(ReleaseCounts)
            if getattr(was, f.name) != getattr(now, f.name)
        ]
        if what:
            moved.append(f"{name!r} ({', '.join(what)})")
    return f"the drop changed the counts of {', '.join(moved)}"


# --- re-add ---


def readd_release(entry, **add_kwargs) -> add_mod.AddResult:
    """Add a release again, replacing whatever of it the stores hold.

    It is ``add_release(entry, readd=True, ...)``: it always starts from the newest baseline
    and never from the release's old cursor, and takes the same keyword arguments (``index``
    among them).

    Args:
        entry: The release, from the release index.
        **add_kwargs: Every other ``add_release`` keyword argument.

    Returns:
        What the add did.
    """
    return add_mod.add_release(entry, readd=True, **add_kwargs)
