"""Add a release to an install that may already hold others, or re-add one it holds.

A release's baseline is a Qdrant point bundle plus a graph dump. The dump is restored into a
scratch database (``embeddington_stage_<R>``), and both halves are checked to belong to R alone,
and to hold at least one entity and one point, before anything live is touched. Only then are
the live stores written: the graph structure if the install has none yet, the named graph
(ensured on every add), then each staged entity and edge merged with what is already there
(the merge rules are ``embeddington.release_ops``'s, never a copy), then the points. Last, the
release is recorded in the state and the search defaults are published, then the indexes are
ensured and its diffs replayed.

``<state>/releases/<R>.restoring`` marks an add in flight. It is written before the first live
write and removed once the baseline is merged, recorded in the state at its head and the payload
indexes are ensured, before R's diffs are replayed. A run that dies before that leaves it
behind. The next add of R then removes R's partial data before merging, and ends with the same
counts, points and release tags as a clean add. That removal is a live write, so it runs at the
start of step 6, after both checks and after the marker, and not when the install is first
looked at in step 1: a re-add whose check fails then leaves R's data as it was. With no release
state yet, another release's marker beside its data in the stores refuses the add
(``UnfinishedAdd``) until that release is added again.

A diff that fails once the marker is gone leaves R whole at its cursor, exactly as a failed
nightly diff does, and the next update resumes R's chain from there instead of downloading R
again. An add that fails, at any step, removes its downloads.

Every side effect outside the two live writers (downloads, the dump restores, dropping a
database, the named graph, the payload indexes) goes through ``AddOps``, so a test runs none of
them for real. Reads stream: the staged graph is read in pages and the point bundle is read
from disk twice (once to check, once to write), never held in memory whole.
"""

from __future__ import annotations

import json
import shutil
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from consumer import restore_ops, writers
from consumer.fetcher import discard
from consumer.lexical_index import LexicalIndexError
from consumer.releases import state as state_mod
from consumer.releases import stores
from consumer.releases.chain import apply_chain
from consumer.releases.errors import (
    LegacyInstall,
    NotEnoughDisk,
    ReleaseCheckFailed,
    ReleaseStateError,
    UnfinishedAdd,
    error_text,
)
from consumer.releases.index import ReleaseEntry, ReleaseIndex, asset_path, fetch_feed_manifest
from consumer.releases.lock import install_lock
from consumer.releases.stores import ReleaseCounts, StoreEndpoints
from embeddington import release_ops
from embeddington.apply.cursor import plan_release_update
from embeddington.apply.schema_names import resolve_schema_names
from embeddington.errors import ManifestError, RecordError
from embeddington.format import bundle, records

ARANGO_BATCH = 1000  # staged entities or edges read, and live docs merged, per batch
QDRANT_BATCH = 256  # points per Qdrant upsert
STAGING_PREFIX = "embeddington_stage_"
_STORE_MANAGED = ("_id", "_rev")
_MARKER_SUFFIX = ".restoring"  # as state.restoring_path names a marker


@dataclass(frozen=True)
class AddOps:
    """Every side effect of an add outside the two live writers.

    Attributes:
        download: ``(client, tag, asset, dest, sha256) -> path``. Downloads one asset and
            verifies its sha256.
        decompress: ``(archive) -> str``. Extracts the graph dump; returns its directory.
        restore_arango_dump: ``(db, dump_dir, *, import_data=True) -> None``. Restores the dump
            into ``db``, creating it, with the search view's analyzers made first.
            ``import_data=False`` restores the structure only.
        drop_database: ``(db) -> None``. Drops one whole database; an absent one is a no-op.
        ensure_named_graph: ``() -> None``. Creates the live named graph if it is absent.
        ensure_payload_indexes: ``() -> dict``. Makes sure the ``release`` and ``filename``
            payload indexes exist. Raises ``LexicalIndexError`` for any store failure.
        staging_writer: ``(db) -> writer``. An Arango writer bound to ``db``, using the live
            schema's collection names.
        ensure_lexical_index: ``() -> str``. Fills ``chunk_text`` on every point that lacks
            it and makes sure its full-text index exists (incremental: points that already
            carry it are not touched). Returns the index status. Raises
            ``LexicalIndexError`` for any store failure.
        free_space: ``(folder) -> int``. The bytes free on the disk ``folder`` is on (or would
            be on: a folder that does not exist yet is read through its nearest parent).
    """

    download: Callable[[Any, str, str, Path, str], Any]
    decompress: Callable[[Any], str]
    restore_arango_dump: Callable[..., None]
    drop_database: Callable[[str], None]
    ensure_named_graph: Callable[[], None]
    ensure_payload_indexes: Callable[[], Any]
    staging_writer: Callable[[str], Any]
    ensure_lexical_index: Callable[[], Any]
    free_space: Callable[[Path], int]

    @classmethod
    def real(cls, endpoints: StoreEndpoints) -> AddOps:
        """Wire the real restore functions to ``endpoints``.

        Both dump restores (into the staging database and, structure only, into the live one)
        go through the analyzer-safe path the baseline importer uses: the custom analyzers a
        search view names are created before ``arangorestore`` builds the view.

        Args:
            endpoints: The live stores and the schema whose names every op uses.

        Returns:
            The ops.
        """
        names = resolve_schema_names(endpoints.kg_schema)
        url, user, password = endpoints.arango_url, endpoints.username, endpoints.password

        def restore(db, dump_dir, *, import_data=True):
            restore_ops.ensure_view_analyzers(url, db, user, password, dump_dir)
            restore_ops.restore_arango_dump(
                url, db, user, password, dump_dir, import_data=import_data
            )

        def download(client, tag, asset, dest, sha256):
            return client.download_asset(tag, asset, dest, sha256)

        return cls(
            download=download,
            decompress=lambda archive: restore_ops.decompress(archive),
            restore_arango_dump=restore,
            drop_database=lambda db: restore_ops.drop_database(url, db, user, password),
            ensure_named_graph=lambda: restore_ops.ensure_named_graph(
                url,
                endpoints.database,
                user,
                password,
                graph_name=names["graph"],
                entities=names["entities"],
                relationships=names["relationships"],
            ),
            ensure_payload_indexes=lambda: stores.ensure_payload_indexes(endpoints),
            ensure_lexical_index=lambda: stores.ensure_lexical_index(endpoints),
            free_space=_free_space,
            staging_writer=lambda db: writers.ArangoConsumerWriter.connect(
                url,
                db,
                user,
                password,
                entities=names["entities"],
                relationships=names["relationships"],
            ),
        )


PAYLOAD_INDEX_WARNING = (
    "Ensuring the release and filename search indexes failed ({error}); searches still work, "
    "perhaps more slowly, and the next update tries again."
)
LEXICAL_INDEX_WARNING = (
    "Filling the keyword search lane failed ({error}); keyword search may miss some text until "
    "the next update finishes the fill."
)


class StepWarning(str):
    """An index step's warning: the sentence, with the error's own short message beside it.

    It is the sentence (``==``, ``in`` and JSON see only the text), so a caller that prints or
    compares warnings sees a plain string. ``detail`` is what the error said, made one short
    line with any URL credentials hidden (``errors.error_text``), for a receipt that says what
    went wrong.

    Attributes:
        detail: The error's message; empty when there is none.
    """

    detail: str

    def __new__(cls, sentence: str, detail: str = "") -> StepWarning:
        """Build the warning from its sentence and the error's message."""
        warning = super().__new__(cls, sentence)
        warning.detail = detail
        return warning


def run_index_step(step: Callable[[], Any], warning: str, warnings: list[str]) -> None:
    """Run one index step; a store failure becomes ``warning`` (naming its class) in ``warnings``.

    The index steps (the payload indexes, the ``chunk_text`` lexical fill) only affect
    performance, so their failure never stops an add or an update (R62, R68). Only
    ``LexicalIndexError`` counts: the steps raise it for every store failure, transport errors
    included, so any other exception is a fault in the step itself and propagates. The sentence
    names only the error's class; its text rides beside it as the `StepWarning`'s ``detail``,
    one short line with any URL credentials hidden. A sentence already in ``warnings`` is not
    added again (the lexical fill can run, and fail, twice in one add).

    Args:
        step: The index op to run.
        warning: Its warning, with ``{error}`` where the error's class name goes.
        warnings: Where the warning goes, as a `StepWarning`.

    Raises:
        Exception: Anything ``step`` raises other than ``LexicalIndexError``.
    """
    try:
        step()
    except LexicalIndexError as exc:
        sentence = warning.format(error=type(exc).__name__)
        if sentence not in warnings:
            warnings.append(StepWarning(sentence, error_text(exc)))


@dataclass(frozen=True)
class AddResult:
    """What an add did.

    Attributes:
        release: The release added.
        baseline_tag: The tag of the baseline it was added from.
        head_sha: The release's cursor after the add: the baseline's head, or the last diff's.
        counts: The release's points, entities and edges in the stores afterwards.
        diffs_applied: How many diffs were replayed after the baseline.
        readd: Whether the install held this release already, or the stores held leftovers of
            an add of it that did not finish; either way its old data was removed first.
        warnings: One plain sentence for each index step (the payload indexes, the lexical
            fill) that failed after the release was recorded, each a `StepWarning` carrying
            the error's short message; empty when every one went through. The release is
            whole and published either way, and the next update runs both steps again.
    """

    release: str
    baseline_tag: str
    head_sha: str
    counts: ReleaseCounts
    diffs_applied: int
    readd: bool
    warnings: list[str] = field(default_factory=list)


class _Progress:
    """Whether a live store has been written yet (decides what a failure cleans up)."""

    live_written = False


def staging_database(release: str) -> str:
    """The staging database an add of ``release`` restores its graph into.

    Args:
        release: The release's name.

    Returns:
        ``embeddington_stage_<release>``.
    """
    return f"{STAGING_PREFIX}{release}"


def add_release(
    entry: ReleaseEntry,
    *,
    client,
    endpoints: StoreEndpoints,
    qdrant,
    arango,
    state_dir: Path,
    work_dir: Path,
    mode: str,
    now: Callable[[], str],
    index: ReleaseIndex,
    readd: bool = False,
    ops: AddOps | None = None,
    _during_migrate: bool = False,
) -> AddResult:
    """Add (or re-add) one release while holding the install lock for the whole run.

    The lock is taken before step 1 reads the state, and is re-entrant, so a caller that
    already holds it (an update adding a newly offered release) is not refused. Arguments,
    result and errors are those of ``_add_release_locked``, plus ``InstallBusy`` when another
    change is running on this install; nothing has been read or written then.
    """
    with install_lock(state_dir):
        return _add_release_locked(
            entry,
            client=client,
            endpoints=endpoints,
            qdrant=qdrant,
            arango=arango,
            state_dir=state_dir,
            work_dir=work_dir,
            mode=mode,
            now=now,
            index=index,
            readd=readd,
            ops=ops,
            _during_migrate=_during_migrate,
        )


def _add_release_locked(
    entry: ReleaseEntry,
    *,
    client,
    endpoints: StoreEndpoints,
    qdrant,
    arango,
    state_dir: Path,
    work_dir: Path,
    mode: str,
    now: Callable[[], str],
    index: ReleaseIndex,
    readd: bool = False,
    ops: AddOps | None = None,
    _during_migrate: bool = False,
) -> AddResult:
    """Merge one release's newest baseline into the shared stores, then follow its chain.

    The steps run in a fixed order. (1) Check the install, reading only: with no release state,
    refuse data that is not this release's own leftovers; refuse when the work folder's disk
    has less free space than the release's baseline download plus its disk estimate. (2) Fetch
    the feed, plan from its newest baseline, check its vectors fit the live collection and every
    asset name it will download is a plain file name, write the restoring marker. (3) Download
    both baseline assets. (4) Restore the dump into the staging database and check it. (5)
    Check every point in the bundle. (6) Count every other held release, then the first live
    writes: create the live structure if there is none, ensure the named graph (every add, so a
    run killed between the two heals), then remove this release's leftovers (of a held release
    being re-added, or of an add that did not finish).
    (7) Merge entities, then edges, then upsert the points, then check every other held release
    still holds what it held. (8) Drop the staging database,
    record the release at its baseline head, remove the marker and publish the search defaults;
    then ensure the payload indexes and fill the ``chunk_text`` lexical lane, replay its diffs
    (filling the lexical lane again if any were applied) and save. Steps 4 and 5 finish before
    anything live is written, so a failed check leaves the live stores and the state file as
    they were. Leftovers are removed in step 6, not step 1, for the same reason. A diff that
    fails in step 8 leaves the release held and whole at the last diff applied, with no marker
    and the search defaults published, so the next update resumes its chain. An index step that
    fails there with a store failure (``LexicalIndexError``) does not stop the add: it only
    affects performance, so it is a warning on the result, the diffs are still replayed, and the
    next update runs both index steps again (R68). A failure at any step removes this add's
    downloads.

    Args:
        entry: The release to add, from the release index.
        client: The release's ``ReleaseClient`` (from ``feed_client``).
        endpoints: The live stores and the KG schema.
        qdrant: The live Qdrant writer.
        arango: The live Arango writer.
        state_dir: The install's state directory.
        work_dir: Scratch space for downloads; this add's files are removed when it ends,
            whether it succeeds or fails.
        mode: ``"follow-current"`` or ``"pinned"``. A re-add of a held release keeps the mode
            it is held with, so ``mode`` must be that mode.
        now: Returns the current time as an ISO string.
        index: The release index, for publishing the search defaults.
        readd: Allow adding a release the state already holds; its data is replaced.
        ops: The side-effecting ops; ``AddOps.real(endpoints)`` when None.

    Returns:
        What was added, with a warning for each index step that failed (``AddResult``).

    Raises:
        MigrateUnfinished: An earlier migrate of this install did not finish (or, as
            ``UndoUnfinished``, an earlier undo). Nothing has been read beyond the state, or
            written.
        UnfinishedAdd: The install has no release state, and another release's add stopped
            part way and left its data in the stores. Adding that release again finishes it.
        LegacyInstall: The install has no release state, and the stores hold data that no
            unfinished add accounts for.
        ValueError: The state already holds the release and ``readd`` is False, or it is held
            with another mode than ``mode``; ``mode`` is unknown; or the staging database name
            is the live database's. Nothing has been fetched or written.
        NotEnoughDisk: The work folder's disk has too little free space. Nothing has been
            downloaded or written.
        ReleaseCheckFailed: The baseline is not a point bundle; the feed's vectors do not fit
            the live collection (found before any download); the staged graph or the points
            belong to another release or do not fit the stores; the staged graph holds no
            entities or the bundle no points (or not as many as its header counts); or the live
            graph holds only one of its two collections. Nothing live has been written. Also
            raised after the merge when another held release's counts changed: then nothing is
            rolled back (an add keeps no journal) and the marker stays.
        ManifestError: An asset name in the feed is not a plain file name. Nothing has been
            downloaded or written.
        ChecksumError: A download does not match the manifest.
        SchemaVersionError, ManifestError: The feed is not a v5 feed for this release.
    """
    release = entry.name
    ops = ops or AddOps.real(endpoints)
    names = resolve_schema_names(endpoints.kg_schema)
    staging = staging_database(release)
    if staging == endpoints.database:
        raise ValueError(f"the staging database {staging!r} would be the live database")
    if mode not in state_mod._MODES:
        raise ValueError(f"mode {mode!r} is not one of {sorted(state_mod._MODES)}")

    # 1. Check the install. Reads only.
    marker = state_mod.restoring_path(state_dir, release)
    marker_before = marker.exists()
    current = state_mod.load(state_dir)
    # Only the migrate's own adds may run until it finishes; nothing while an undo is unfinished.
    state_mod.refuse_unfinished(current, during_migrate=_during_migrate)
    if current is None:
        refuse_foreign_data(qdrant, arango, release, state_dir)
        current = state_mod.ReleaseState()
    elif release in current.held and not readd:
        raise ValueError(
            f"this install already holds release {release!r}; re-add it to replace its data"
        )
    elif release in current.held and current.held[release].mode != mode:
        held_mode = current.held[release].mode
        raise ValueError(
            f"release {release!r} is held as {held_mode!r}; a re-add keeps the release's mode, "
            f"so pass mode={held_mode!r}"
        )
    held_before = release in current.held
    # A migrating install held data until the wipe, and a refusal now would leave it empty.
    first = not _during_migrate and holds_no_data(current.held, qdrant, arango)
    needed = disk_needed(entry, first=first)
    free = ops.free_space(Path(work_dir))
    if free < needed:  # before any download, and before the marker (R51)
        raise NotEnoughDisk(needed, free)
    others = sorted(name for name in current.held if name != release)

    # 2. Fetch, plan from the newest baseline, mark the add as in flight.
    manifest = fetch_feed_manifest(client, entry)
    plan = plan_release_update(None, manifest)  # no cursor: the newest baseline, then its diffs
    baseline = plan.baseline
    fmt = baseline.get("format", "snapshot")
    if fmt != "bundle":
        raise ReleaseCheckFailed(release, f"its baseline is a {fmt}, not a point bundle")
    _check_vector_size(release, baseline["qdrant_collection"]["size"], qdrant.vector_size())
    scratch = Path(work_dir) / f"add-{release}"
    for name in (*baseline["assets"].values(), *(d["asset"] for d in plan.diffs)):
        asset_path(scratch, name)  # every download stays in scratch, checked before any
    _write_marker(marker, release, now)

    progress = _Progress()
    try:
        removed = _baseline_into_live(
            release,
            baseline,
            client=client,
            qdrant=qdrant,
            arango=arango,
            names=names,
            staging=staging,
            live_db=endpoints.database,
            scratch=scratch,
            ops=ops,
            progress=progress,
            others=others,
        )
    except BaseException:
        if not progress.live_written and not marker_before:
            marker.unlink(missing_ok=True)  # nothing live was touched: leave no trace
        discard(scratch)
        raise

    # 8. Finish: record the release at its baseline and publish, then replay its diffs.
    warnings: list[str] = []
    try:
        current.held[release] = state_mod.HeldRelease(
            release,
            mode,
            cursor=baseline["head_sha"],
            last_update={"at": now(), "outcome": "added", "applied": 0},
        )
        state_mod.save(state_dir, current)  # apply_chain reads and advances this cursor
        # The baseline is merged and recorded at its head: the release is whole. From here a
        # failure is a diff or an index failure, which the next update resumes or heals.
        marker.unlink(missing_ok=True)
        # Searches can use it now, so the defaults are published before the steps that may
        # fail: the indexes and the lexical fill only affect performance, so a store failure in
        # either is a warning and the add goes on (R54, R61, R68).
        state_mod.publish_search_defaults(state_dir, current, index)
        run_index_step(ops.ensure_payload_indexes, PAYLOAD_INDEX_WARNING, warnings)
        # chunk_text for the baseline's points (R50)
        run_index_step(ops.ensure_lexical_index, LEXICAL_INDEX_WARNING, warnings)
        applied = apply_chain(
            release,
            plan.diffs,
            client=client,
            qdrant=qdrant,
            arango=arango,
            state_dir=state_dir,
            work_dir=scratch,
        )
        if applied:  # and for the points the diffs added
            run_index_step(ops.ensure_lexical_index, LEXICAL_INDEX_WARNING, warnings)
        final = state_mod.load(state_dir)  # apply_chain moved the cursor on
        if final is None:  # this add saved it, and only it writes the state under the lock
            raise ReleaseStateError("the release state disappeared during the add")
        held = final.held[release]
        held.last_update = {"at": now(), "outcome": "added", "applied": applied}
        state_mod.save(state_dir, final)  # the diffs moved only its cursor: nothing to republish
    finally:
        discard(scratch)
    return AddResult(
        release=release,
        baseline_tag=baseline["tag"],
        head_sha=held.cursor or baseline["head_sha"],
        counts=stores.count_release(qdrant, arango, release),
        diffs_applied=applied,
        readd=held_before or removed,
        warnings=warnings,
    )


def _baseline_into_live(
    release,
    baseline,
    *,
    client,
    qdrant,
    arango,
    names,
    staging,
    live_db,
    scratch,
    ops,
    progress,
    others,
) -> bool:
    """Steps 3 to 7: download, stage and check, then write the live stores.

    ``others`` are the other held releases: their counts are taken before step 6 and checked
    after step 7, so an add that changed another release's data fails instead of passing.

    Returns:
        Whether leftovers of this release were removed before the merge.

    Raises:
        ReleaseCheckFailed: A check failed; or the merge changed another release's counts,
            which nothing rolls back (an add keeps no journal).
    """
    # 3. Download both baseline assets (each sha256 verified by the client).
    scratch.mkdir(parents=True, exist_ok=True)
    tag, assets, sums = baseline["tag"], baseline["assets"], baseline["sha256"]
    q_dest, a_dest = asset_path(scratch, assets["qdrant"]), asset_path(scratch, assets["arango"])
    q_path = Path(ops.download(client, tag, assets["qdrant"], q_dest, sums["qdrant"]))
    a_path = ops.download(client, tag, assets["arango"], a_dest, sums["arango"])
    dump_dir = ops.decompress(a_path)

    # 4. Stage the graph. A staging database left by a killed run is dropped first.
    ops.drop_database(staging)
    try:
        ops.restore_arango_dump(staging, dump_dir, import_data=True)
        staged = ops.staging_writer(staging)
        _check_staged_graph(staged, release, names)

        # 5. Qdrant pass 1: read the bundle from disk and check every point.
        cfg = baseline["qdrant_collection"]
        _check_points(q_path, release, cfg["size"], qdrant.vector_size())

        # 6. Live structure, then this release's leftovers. The first live writes.
        before = {other: stores.count_release(qdrant, arango, other) for other in others}
        restore_structure = _live_structure_missing(arango, release, names)
        progress.live_written = True
        if restore_structure:
            ops.restore_arango_dump(live_db, dump_dir, import_data=False)
        ops.ensure_named_graph()  # every add (idempotent): heals a run killed before it
        if qdrant.vector_size() is None:
            qdrant.ensure_collection(
                cfg["size"], cfg["distance"], cfg["hnsw_m"], cfg["hnsw_ef_construct"]
            )
        removed = _remove_leftovers(qdrant, arango, release)

        # 7. Merge entities, then edges; then Qdrant pass 2 reads the bundle again.
        _merge_entities(staged, arango, release)
        _merge_edges(staged, arango, release)
        qdrant.upsert_points(_point_tuples(q_path), batch=QDRANT_BATCH)
        _check_others_unchanged(release, before, qdrant, arango)
    except BaseException as exc:
        _drop_after_failure(ops, staging, exc)
        raise
    ops.drop_database(staging)
    return removed


def _check_vector_size(release: str, size: int, have: int | None) -> None:
    """Refuse a feed whose vectors do not fit the live collection, before any download (M4).

    Args:
        release: The release being added.
        size: The vector size the feed's manifest gives for its collection.
        have: The live collection's vector size, or None when there is no collection yet.

    Raises:
        ReleaseCheckFailed: The collection exists and its vectors are another size.
    """
    if have is not None and size != have:
        raise ReleaseCheckFailed(
            release,
            f"its vectors have {size} dimensions and the live collection's have {have}",
        )


def _check_others_unchanged(release: str, before: dict[str, ReleaseCounts], qdrant, arango) -> None:
    """Check every other held release still holds what it held before this add wrote (M5).

    Raises:
        ReleaseCheckFailed: Another release's counts changed, naming the first such release.
            Nothing is rolled back: an add keeps no journal. The add's marker stays, so the
            release being added reads incomplete.
    """
    for other, then in before.items():
        now = stores.count_release(qdrant, arango, other)
        if now != then:
            changed = ", ".join(
                f"{f} {getattr(then, f)} -> {getattr(now, f)}"
                for f in ("points", "entities", "edges")
                if getattr(then, f) != getattr(now, f)
            )
            raise ReleaseCheckFailed(
                release,
                f"the add changed what release {other!r} holds ({changed}); nothing was rolled "
                f"back, because an add keeps no journal: {release!r} stays marked incomplete, "
                f"and {other!r} should be added again",
            )


def _on_mac() -> bool:
    return sys.platform == "darwin"


# On a Mac the stores live in the container runtime's virtual disk, one file that grows with
# everything written to it and doesn't shrink by itself. Measured once (#224): a first load
# that began with about 12.7 GB free ran out nine tenths of the way through its vectors,
# against an index estimate of 2.5 GB. Five times the estimate is the least that refuses it.
MAC_FIRST_ADD_FACTOR = 5


def holds_no_data(held, qdrant, arango) -> bool:
    """Whether the stores hold nothing of any release in ``held``, so the next add is a first.

    That is so with nothing held yet, and when all of it is gone: the container runtime's
    volumes were deleted, say, and its virtual disk has to grow again.

    Args:
        held: The names of the held releases.
        qdrant: The live Qdrant writer.
        arango: The live Arango writer.

    Returns:
        Whether nothing is there; False when a store can't tell.
    """
    try:
        return not any(stores.holds_any(qdrant, arango, name) for name in held)
    except Exception:  # the add's own steps say what is wrong with the store
        return False


def disk_needed(entry: ReleaseEntry, *, first: bool) -> int:
    """Bytes of free disk to ask for before adding ``entry``.

    Args:
        entry: The release's entry in the index.
        first: Whether this is an install's first data (never so in a migrate), also when what
            it held is all gone (see `holds_no_data`). What a later
            add takes on a Mac hasn't been measured (it can reuse room the virtual disk
            already takes), so it is asked for no more than elsewhere.

    Returns:
        The baseline's download plus its disk estimate, which counts more for a first add on
        a Mac.
    """
    factor = MAC_FIRST_ADD_FACTOR if first and _on_mac() else 1
    return entry.baseline_size_bytes + factor * entry.disk_estimate_bytes


def _free_space(folder: Path) -> int:
    """Bytes free on the disk ``folder`` is on, read through its nearest existing parent."""
    path = Path(folder).absolute()
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free


def refuse_foreign_data(qdrant, arango, release: str | None, state_dir) -> None:
    """With no release state, allow only empty stores, or this release's own leftovers. Reads only.

    This is an add's step-1 check for an install with no release state; ``update_releases``
    runs it too, with ``release`` None, before it does anything on such an install.

    ``release`` is None when nothing is being added (an update of an install with no release
    state): then only empty stores pass, and rules 3 and 4 decide what is refused.

    In order:

    1. Empty stores: go on. A restoring marker of any release marks no data here.
    2. This release has a restoring marker and every stored point and entity is tagged with
       it: these are its own leftovers, which step 6 removes. Go on.
    3. Another release X has a restoring marker and some of X's data is stored: an add of X
       stopped part way. Refuse, naming X (the first by name if several); adding X again
       finishes it. This holds even when this release's leftovers are stored too: nothing is
       merged next to another add's partial data. Sequential adds cannot leave two releases'
       data (each refuses here while another's is stored), so that needs two adds run at once;
       then each add names the other and the stores need repair by hand.
    4. Anything else is a single-release install, which must be migrated first; its records
       are never merged with. A marker whose release holds none of the data changes nothing.

    Raises:
        UnfinishedAdd: Another release's unfinished add left data in the stores.
        LegacyInstall: The stores hold data that no unfinished add accounts for.
    """
    points, entities = qdrant.point_count(), arango.entity_count()
    if not points and not entities:
        return

    def holds(name: str) -> tuple[int, int]:
        return (
            qdrant.count_points_in_release(name) if points else 0,
            arango.count_entities_tagged(name) if entities else 0,
        )

    marked = _marked_releases(state_dir)
    if release in marked and holds(release) == (points, entities):
        return
    for other in sorted(marked - {release}):
        if any(holds(other)):
            raise UnfinishedAdd(other)
    raise LegacyInstall()


def _marked_releases(state_dir: Path) -> set[str]:
    """The releases with a restoring marker under ``<state>/releases/``.

    A file whose name is not a valid release name was not written by an add, and is ignored.
    """
    found = set()
    for path in (Path(state_dir) / "releases").glob(f"*{_MARKER_SUFFIX}"):
        name = path.name[: -len(_MARKER_SUFFIX)]
        try:
            if state_mod.restoring_path(state_dir, name) == path:
                found.add(name)
        except ManifestError:
            continue
    return found


def _write_marker(marker: Path, release: str, now: Callable[[], str]) -> None:
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps({"release": release, "started_at": now()}) + "\n", encoding="utf-8"
    )


def _count(n: int, one: str, many: str) -> str:
    return (one if n == 1 else many).format(n=n)


def _only_this_release(edge: dict, release: str) -> bool:
    prov = edge.get("provenance")
    return (
        isinstance(prov, list)
        and bool(prov)
        and all(isinstance(e, dict) and e.get("release") == release for e in prov)
    )


def _check_staged_graph(staged, release: str, names: dict) -> None:
    """Step 4's checks on the staging database. Reads only.

    Every staged document is also put through the merge rule step 7 writes it with
    (``release_ops.merge_entity`` or ``merge_edge_provenance`` against no stored copy), so a
    malformed document is refused here, before any live write, rather than part way through
    the merge.

    Raises:
        ReleaseCheckFailed: Its collections are not the live schema's, it holds no entities,
            an entity's ``releases`` is not exactly ``[release]``, an edge's provenance is
            empty or names another release, or a document is malformed (the merge rules
            refuse it). The detail counts the documents and names no field values.
    """
    expected = {names["entities"], names["relationships"]}
    found = staged.collection_names()
    if found != expected:
        raise ReleaseCheckFailed(
            release,
            f"the staged graph holds the collections {', '.join(sorted(found)) or 'none'}, "
            f"not {names['entities']} and {names['relationships']}",
        )
    total = foreign = 0
    malformed = _Malformed()
    for batch in staged.iter_entities(ARANGO_BATCH):
        for doc in batch:
            total += 1
            if doc.get("releases") != [release]:
                foreign += 1
            else:
                malformed.check(release_ops.merge_entity, doc, release)
    if not total:  # edges may be none; a release with no entities is not a release
        raise ReleaseCheckFailed(release, "the staged graph holds no entities")
    if foreign:
        raise ReleaseCheckFailed(
            release,
            _count(
                foreign,
                "{n} staged entity belongs to another release",
                "{n} staged entities belong to another release",
            ),
        )
    if malformed.count:
        raise ReleaseCheckFailed(
            release,
            _count(
                malformed.count,
                "{n} staged entity is malformed",
                "{n} staged entities are malformed",
            )
            + f" ({malformed.first})",
        )
    bad = 0
    for batch in staged.iter_edges(ARANGO_BATCH):
        for doc in batch:
            if not _only_this_release(doc, release):
                bad += 1
            else:
                malformed.check(release_ops.merge_edge_provenance, doc, release)
    if bad:
        raise ReleaseCheckFailed(
            release,
            _count(
                bad,
                "{n} staged edge carries provenance from another release, or none",
                "{n} staged edges carry provenance from another release, or none",
            ),
        )
    if malformed.count:
        raise ReleaseCheckFailed(
            release,
            _count(
                malformed.count,
                "{n} staged edge is malformed",
                "{n} staged edges are malformed",
            )
            + f" ({malformed.first})",
        )


class _Malformed:
    """Counts staged documents the merge rules refuse, and says why the first one was refused.

    The reason is a ``RecordError``'s own text, which names a field but no value; any other
    failure (a confidence that is not a number, an unhashable list item) is named by its type
    alone, since its text can quote the document.
    """

    def __init__(self):
        self.count = 0
        self.first = ""

    def check(self, merge, doc: dict, release: str) -> None:
        """Run ``merge(None, doc, release)`` and count the document if it is refused."""
        try:
            merge(None, doc, release)
        except RecordError as exc:
            self._note(str(exc))
        except (TypeError, ValueError) as exc:
            self._note(f"a field holds a value of the wrong kind ({type(exc).__name__})")

    def _note(self, why: str) -> None:
        if not self.count:
            self.first = why
        self.count += 1


def _is_point_upsert(rec: dict) -> bool:
    return (
        rec.get("kind") == "point"
        and rec.get("op") == "upsert"
        and all(k in rec for k in ("id", "vector", "payload"))
    )


def _check_points(path: Path, release: str, size: int, live_size: int | None) -> None:
    """Qdrant pass 1: every record is a point of this release with a vector that fits.

    Raises:
        ReleaseCheckFailed: The live collection's vectors are another size; a record is not a
            point upsert; a point's ``payload.release`` is not ``release``; a vector is not
            ``size`` long; the bundle holds no points; or its header counts another number.
    """
    if live_size is not None and live_size != size:
        raise ReleaseCheckFailed(
            release, f"the feed's vectors are {size} long but the collection's are {live_size}"
        )
    other = foreign = wrong_size = total = 0
    claimed = None
    for rec in bundle.read_bundle(path):
        if records.is_header(rec):
            claimed = rec["_hdr"].get("points") if isinstance(rec["_hdr"], dict) else None
            continue
        if not _is_point_upsert(rec):
            other += 1
            continue
        total += 1
        payload = rec["payload"]
        if not isinstance(payload, dict) or payload.get("release") != release:
            foreign += 1
        vector = rec["vector"]
        if not isinstance(vector, list) or len(vector) != size:
            wrong_size += 1
    if other:
        raise ReleaseCheckFailed(
            release,
            _count(
                other,
                "{n} record in the point bundle is not a point upsert",
                "{n} records in the point bundle are not point upserts",
            ),
        )
    if foreign:
        raise ReleaseCheckFailed(
            release,
            _count(
                foreign,
                "{n} point in the bundle belongs to another release",
                "{n} points in the bundle belong to another release",
            ),
        )
    if wrong_size:
        raise ReleaseCheckFailed(
            release,
            _count(
                wrong_size,
                "{n} point has a vector that is not " + str(size) + " long",
                "{n} points have vectors that are not " + str(size) + " long",
            ),
        )
    if not total:
        raise ReleaseCheckFailed(release, "the point bundle holds no points")
    if isinstance(claimed, int) and not isinstance(claimed, bool) and claimed != total:
        raise ReleaseCheckFailed(
            release, f"the point bundle's header counts {claimed} points but it holds {total}"
        )


def _point_tuples(path: Path) -> Iterator[tuple[Any, Any, Any]]:
    """Qdrant pass 2: stream ``(id, vector, payload)`` for every point in the bundle."""
    for rec in bundle.read_bundle(path):
        if not records.is_header(rec) and _is_point_upsert(rec):
            yield rec["id"], rec["vector"], rec["payload"]


def _live_structure_missing(arango, release: str, names: dict) -> bool:
    """Whether the live graph needs its structure restored. Reads only.

    Returns:
        True when neither KG collection exists, False when both do.

    Raises:
        ReleaseCheckFailed: Exactly one exists. A structure restore would recreate it empty,
            losing what it holds.
    """
    wanted = (names["entities"], names["relationships"])
    have = arango.collection_names()
    present = [n for n in wanted if n in have]
    if len(present) == len(wanted):
        return False
    if not present:
        return True
    missing = next(n for n in wanted if n not in have)
    raise ReleaseCheckFailed(
        release,
        f"the live graph has {present[0]} but not {missing}; it needs repair before a "
        "release can be added",
    )


def _remove_leftovers(qdrant, arango, release: str) -> bool:
    """Remove this release's data if any is stored (an unfinished add, or a re-add).

    Returns:
        Whether anything was there to remove.
    """
    found = stores.count_release(qdrant, arango, release)
    if not (found.points or found.entities or found.edges):
        return False
    stores.remove_release_data(release, qdrant=qdrant, arango=arango)
    return True


def _bare(doc: dict) -> dict:
    """A copy of ``doc`` without the store-managed ``_id`` and ``_rev``."""
    return {k: v for k, v in doc.items() if k not in _STORE_MANAGED}


def _merge_entities(staged, arango, release: str) -> None:
    """Merge every staged entity into the live graph, one batch of keys at a time."""
    for batch in staged.iter_entities(ARANGO_BATCH):
        live = arango.get_entities([d["_key"] for d in batch])
        merged = []
        for doc in batch:
            # A new document is written in the canonical form the merge rule gives it.
            merged.append(_bare(release_ops.merge_entity(live.get(doc["_key"]), doc, release)))
        arango.put_entities(merged)


def _merge_edges(staged, arango, release: str) -> None:
    """Merge every staged edge into the live graph, one batch of keys at a time."""
    for batch in staged.iter_edges(ARANGO_BATCH):
        live = arango.get_edges([d["_key"] for d in batch])
        merged = []
        for doc in batch:
            stored = live.get(doc["_key"])  # None: written in the merge rule's canonical form
            merged.append(_bare(release_ops.merge_edge_provenance(stored, doc, release)))
        arango.put_edges(merged)


def _drop_after_failure(ops: AddOps, staging: str, exc: BaseException) -> None:
    """Drop the staging database after a failure without hiding the failure itself."""
    try:
        ops.drop_database(staging)
    except Exception as drop_exc:
        exc.add_note(
            f"the staging database {staging} was not dropped ({type(drop_exc).__name__}); "
            "the next add of this release drops it first"
        )
