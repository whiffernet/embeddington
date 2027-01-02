"""The release Change kinds and the wiring they share.

Six preview-first kinds are registered here (``installer.engine.pending`` imports this module,
so ``embeddington approve`` finds them): ``release-add``, ``release-drop``, ``release-readd``,
``release-migrate``, ``release-migrate-undo`` and ``release-cancel-add``. Each one's ``is_done``
reads the release state alone (``release-cancel-add``'s, the record of releases still to add
too); its ``preview`` reads the stores and the release index and writes nothing; its ``apply``
runs the engine in ``consumer.releases`` and prints what it is doing as it goes, because a large
release takes minutes to add or drop. ``release-cancel-add`` touches no store: it takes a release
off the record an interrupted install left of the releases it still has to add.

Every exception a change raises becomes its card, from the one table in
`installer.engine.release_cards`; a change that finished but whose search defaults weren't
published says so (EMB-93) and names the command that publishes them again.

The production wiring (`connect`) is the one place the local stores' addresses and the feed's
repository are filled in; tests replace it with fakes. Heavy modules (the store clients, zstd,
the HTTP fetcher) are imported inside functions, so importing this module stays cheap.
"""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import installer.handover  # noqa: F401 - first: it ends an older version's update

# isort: split
from consumer.releases import errors as rel
from consumer.releases import state as state_mod
from consumer.releases.index import ReleaseEntry, ReleaseIndex, human_size
from installer import declined, waiting, windows_side
from installer.engine import display, paths
from installer.engine.changes import Preview, register
from installer.engine.levels import Level
from installer.engine.release_cards import as_cards, failure_card, for_migrate

# Baseline bytes added per second of a whole add (download, staging, merge, point upsert,
# chunk_text fill and indexes), which the previews' time estimates assume. Measured on real
# data: the slowest of the three releases' adds took 296 s for its 609 MB baseline (2.05 MB/s),
# rounded down. A slow link makes the download, and so the add, take longer than this says.
BYTES_PER_SECOND = 2_000_000
# Rough on-disk bytes per stored point (a vector plus its payload and text) and per graph
# document, for sizing a migrate's backup and a drop's journal before either is written.
BACKUP_BYTES_PER_POINT = 8_000
BACKUP_BYTES_PER_DOCUMENT = 1_000
FEED_REPO = "whiffernet/embeddington"
FEED_KG_SCHEMA = "v3"  # every per-release feed is a v3 feed
FOLLOW_CURRENT, PINNED = "follow-current", "pinned"
CANCEL_ADD = "release-cancel-add"
_GOOD_OUTCOMES = frozenset({"added", "refilled", "updated", "up-to-date"})


# --- the wiring ---


@dataclass(frozen=True)
class Wiring:
    """Everything a release change reaches outside the state directory.

    Attributes:
        index: The release index, as the feed publishes it now.
        endpoints: The local stores (``consumer.releases.stores.StoreEndpoints``).
        qdrant: The live Qdrant writer.
        arango: The live Arango writer, bound to the feeds' KG schema.
        client_for: Returns a release's feed client for an index entry.
        work_dir: Scratch space for downloads.
        add_ops: The adds' side-effecting ops; the real ones when None.
        migrate_ops: The migrate's and the undo's ops; the real ones when None.
    """

    index: ReleaseIndex
    endpoints: Any
    qdrant: Any
    arango: Any
    client_for: Callable[[ReleaseEntry], Any]
    work_dir: Path
    add_ops: Any = None
    migrate_ops: Any = None


def connect(ctx) -> Wiring:
    """Wire the real stores and feed: this machine's local stack and the published index.

    No store is contacted here; the release index is downloaded.

    Args:
        ctx: The EngineContext.

    Returns:
        The wiring.

    Raises:
        SetupError: EMB-33 when ``consumer/.env`` has no usable Arango password.
        OSError, urllib.error.URLError, ManifestError: The index could not be read.
    """
    from consumer import state_paths
    from consumer.fetcher import HttpFetcher
    from consumer.releases.index import feed_client, fetch_index

    endpoints, qdrant, arango = connect_stores(ctx)
    fetcher = HttpFetcher()
    index = fetch_index(fetcher, FEED_REPO)
    return Wiring(
        index=index,
        endpoints=endpoints,
        qdrant=qdrant,
        arango=arango,
        client_for=lambda entry: feed_client(fetcher, FEED_REPO, entry),
        work_dir=state_paths.default_work_dir(ctx.env, ctx.home),
    )


def connect_stores(ctx, *, timeout: int | None = None) -> tuple[Any, Any, Any]:
    """This machine's local stores alone, without the release index (`connect`'s first half).

    ``embeddington releases list`` uses it when the index can't be read (I6). No store is
    contacted here.

    Args:
        ctx: The EngineContext.
        timeout: Seconds one call may take, for what only reads (default: as long as a change
            to a whole release needs).

    Returns:
        (the ``StoreEndpoints``, the Qdrant writer, the Arango writer bound to the feeds' KG
        schema).

    Raises:
        SetupError: EMB-33 when ``consumer/.env`` has no usable Arango password.
    """
    from consumer import writers
    from consumer.releases.stores import StoreEndpoints
    from embeddington.apply.schema_names import resolve_schema_names
    from installer import import_step, stack

    password = stack.read_password(Path(ctx.repo_root) / "consumer" / ".env")
    endpoints = StoreEndpoints(
        qdrant_url=import_step.QDRANT_URL,
        collection=import_step.COLLECTION,
        arango_url=import_step.ARANGO_URL,
        database=import_step.ARANGO_DB,
        username="root",
        password=password,
        kg_schema=FEED_KG_SCHEMA,
    )
    names = resolve_schema_names(FEED_KG_SCHEMA)
    limit = {} if timeout is None else {"timeout": timeout}
    qdrant = writers.QdrantConsumerWriter.connect(
        endpoints.qdrant_url, endpoints.collection, **limit
    )
    arango = writers.ArangoConsumerWriter.connect(
        endpoints.arango_url,
        endpoints.database,
        endpoints.username,
        password,
        entities=names["entities"],
        relationships=names["relationships"],
        **limit,
    )
    return endpoints, qdrant, arango


def legacy_cursor(ctx) -> Path:
    """The single-release install's cursor file: ``<state>/.cursor``."""
    from consumer import state_paths

    return state_paths.default_cursor_path(ctx.env, ctx.home)


# --- the cards (installer.engine.release_cards) ---


def wired(ctx) -> Wiring:
    """`connect`, with any failure turned into its card.

    Raises:
        SetupError: EMB-24 when the stores answering on localhost aren't this install's (every
            release change writes to them) or can't be checked, or the card of what
            `connect` raised.
    """
    from installer import port_owner

    port_owner.require_ours(ctx.run, ctx.http_get, ctx.repo_root)
    with as_cards():
        return connect(ctx)


def load_state(ctx):
    """The install's release state, or None when it has none; a damaged file is EMB-92."""
    with as_cards():
        return state_mod.load(ctx.state_dir())


# --- what the previews say ---


def backup_estimate(*, points: int, documents: int) -> int:
    """Rough bytes on disk for a copy of ``points`` stored points and ``documents`` graph docs."""
    return points * BACKUP_BYTES_PER_POINT + documents * BACKUP_BYTES_PER_DOCUMENT


def duration(seconds: float) -> str:
    """Say a duration the way a person would: "under a minute", "about 2 minutes"."""
    minutes = round(seconds / 60)
    if minutes < 1:
        return "under a minute"
    if minutes == 1:
        return "about 1 minute"
    if minutes < 90:
        return f"about {minutes} minutes"
    return f"about {seconds / 3600:.1f} hours"


def add_seconds(n: int) -> float:
    """The seconds a whole add of ``n`` bytes is estimated to take, as `download_words` says."""
    return n / BYTES_PER_SECOND


def download_words(n: int, *, adds: str = "in all") -> str:
    """``"609 MB to download, about 5 minutes in all (longer if slow)"``.

    The minutes come from ``BYTES_PER_SECOND``, a whole add's measured rate, not a link
    speed, so the words say what they cover (I7).

    Args:
        n: The bytes to download.
        adds: What the minutes cover: ``"in all"`` for one add, or ``"for all the adds"`` for
            several.

    Returns:
        The words.
    """
    return f"{human_size(n)} to download, {duration(add_seconds(n))} {adds} (longer if slow)"


def entry_words(entry: ReleaseEntry) -> str:
    """One offered release: its status (and frozen date) and its sizes."""
    status = f"frozen since {entry.frozen_on}" if entry.frozen_on else entry.status
    return (
        f"{status}, {human_size(entry.baseline_size_bytes)} download, about "
        f"{human_size(entry.disk_estimate_bytes)} on disk"
    )


def holds_line(names) -> str:
    """``"This install holds: a, b"`` (or "no release")."""
    names = sorted(names)
    return "This install holds: " + (", ".join(names) if names else "no release")


def _name(params: dict) -> str:
    return str(params.get("release", ""))


def _entry(index: ReleaseIndex, name: str) -> ReleaseEntry:
    entry = index.get(name)
    if entry is None:
        raise rel.ReleaseNotOffered(name)
    return entry


def _iso(ctx) -> Callable[[], str]:
    return lambda: ctx.now().isoformat(timespec="seconds")


def _say(ctx, text: str) -> None:
    display.say(ctx.console, text)


def add_phases(console, estimate: float | None = None) -> waiting.Phases:
    """The phases of one add, said on ``console``; use it with ``with``.

    Args:
        console: The Rich console.
        estimate: The seconds the person was told the add takes (`add_seconds`), if any.

    Returns:
        The `waiting.Phases` for `narrated_add_ops`.
    """
    return waiting.Phases(lambda text: display.say(console, text), estimate=estimate)


def _held(state) -> dict:
    return state.held if state is not None else {}


def _marked(ctx, name: str) -> bool:
    return state_mod.restoring_path(ctx.state_dir(), name).exists()


def _refuse_legacy(ctx, state, name: str) -> None:
    """With no release state: a single-release install is EMB-49, anything else not held."""
    if state is None:
        if legacy_cursor(ctx).exists():
            raise rel.LegacyInstall()
        raise rel.ReleaseNotHeld(name)


def check_held(ctx, name: str):
    """Refuse a release this install doesn't hold, with the card that says why.

    Returns:
        The release state.

    Raises:
        SetupError: EMB-49 on a single-release install, EMB-46 when the release isn't held,
            EMB-92 when the state file is damaged.
    """
    with as_cards():
        current = state_mod.load(ctx.state_dir())
        _refuse_legacy(ctx, current, name)
        if name not in current.held:
            raise rel.ReleaseNotHeld(name)
        return current


def _disk(ops, wiring: Wiring, entry: ReleaseEntry, current) -> tuple[int, int]:
    """(needed, free) for adding ``entry`` to ``current``; NotEnoughDisk when it doesn't fit."""
    from consumer.releases.add import disk_needed, holds_no_data

    first = holds_no_data(_held(current), wiring.qdrant, wiring.arango)
    needed = disk_needed(entry, first=first)
    free = ops.free_space(Path(wiring.work_dir))
    if free < needed:
        raise rel.NotEnoughDisk(needed, free)
    return needed, free


def add_ops(wiring: Wiring, *, run, platform, env):
    """The adds' ops: the wiring's own, else the real ones, which count the Windows drive in WSL2.

    Args:
        wiring: The `Wiring`.
        run: runner.run-compatible callable, which asks Windows.
        platform: What `context.this_platform` says.
        env: Environment mapping.

    Returns:
        The ``consumer.releases.add.AddOps``.
    """
    from consumer.releases.add import AddOps

    if wiring.add_ops:
        return wiring.add_ops
    usage = windows_side.disk_usage(run, platform=platform, env=env)

    def free_space(folder):
        return usage(paths.nearest_existing(Path(folder).absolute())).free

    return dataclasses.replace(AddOps.real(wiring.endpoints), free_space=free_space)


def _add_ops(ctx, wiring: Wiring):
    return add_ops(wiring, run=ctx.run, platform=ctx.platform, env=ctx.env)


def _add_steps(entry: ReleaseEntry, needed: int, free: int, *, readd: bool) -> list[str]:
    steps = [
        f"Check the disk: it needs about {human_size(needed)} free for the download and "
        f"staging (it has {human_size(free)})",
        f"Download it: {download_words(entry.baseline_size_bytes)}",
        "Restore its graph into a staging database and check it, then check every point",
    ]
    if readd:
        steps.append("Remove whatever your stores hold of it now")
    steps += [
        f"Merge it into your stores (about {human_size(entry.disk_estimate_bytes)} on disk) "
        "and check every other release still holds what it held",
        "Record it, publish the search defaults, then apply any newer updates of it",
    ]
    return steps


def _mode_words(mode: str) -> str:
    if mode == FOLLOW_CURRENT:
        return "follows the current release"
    return "is pinned: it stays on this release"


# --- narrating long runs ---


def _before(say, fn, text):
    """``fn``, saying ``text`` first."""

    def inner(*args, **kwargs):
        say(text)
        return fn(*args, **kwargs)

    return inner


def _once(say, fn, text):
    """``fn``, saying ``text`` the first time it is called only."""
    said: list[bool] = []

    def inner(*args, **kwargs):
        if not said:
            said.append(True)
            say(text)
        return fn(*args, **kwargs)

    return inner


def _phase(phases, fn, words, then=None):
    """``fn``, starting a phase first, which goes on after ``fn`` returned.

    Args:
        phases: The add's `waiting.Phases`.
        fn: The op that opens the phase.
        words: The phase's line and what still runs, or a function of the op's arguments that
            returns both.
        then: What runs once ``fn`` is over, when that is no longer the phase's own work.
    """

    def inner(*args, **kwargs):
        phases.start(*(words(*args, **kwargs) if callable(words) else words))
        try:
            result = fn(*args, **kwargs)
        except Exception:
            phases.now(then)  # a failed index step is only a warning: the add goes on
            raise
        except BaseException:
            phases.now(None)
            raise
        if then is not None:
            phases.now(then)
        return result

    return inner


def _only_while(phases, fn, line, still):
    """``fn``, as a phase that ends when ``fn`` does: what follows is other, quiet work."""

    def inner(*args, **kwargs):
        phases.start(line, still)
        try:
            return fn(*args, **kwargs)
        finally:
            phases.now(None)

    return inner


def _quiet(phases, fn):
    """``fn``, with no phase running: a failed add drops its staging database this way too."""

    def inner(*args, **kwargs):
        phases.now(None)
        return fn(*args, **kwargs)

    return inner


def narrated_add_ops(phases, ops):
    """``ops`` (an AddOps), saying each phase of the add as it starts and while it runs.

    A phase lasts until the next one starts, so the checks and the merges the add does between
    two ops belong to the phase they are in.

    Args:
        phases: The add's `waiting.Phases`, entered.
        ops: The AddOps.

    Returns:
        The AddOps that speaks.
    """

    def ensure_named_graph():
        ops.ensure_named_graph()
        phases.check()  # next, a re-add removes what the stores hold of the release

    return dataclasses.replace(
        ops,
        download=_phase(
            phases,
            ops.download,
            lambda _c, _t, asset, *_a, **_k: (f"Downloading {asset}...", f"downloading {asset}"),
        ),
        decompress=_phase(
            phases, ops.decompress, ("Unpacking the graph...", "unpacking the graph")
        ),
        drop_database=_quiet(phases, ops.drop_database),
        restore_arango_dump=_phase(
            phases,
            ops.restore_arango_dump,
            lambda _db, _dump, import_data=True: (
                (
                    "Restoring the graph into a staging database and checking it...",
                    "restoring and checking the graph",
                )
                if import_data
                else ("Creating the graph's structure...", "creating the graph's structure")
            ),
        ),
        ensure_named_graph=_phase(
            phases,
            ensure_named_graph,
            (
                "Merging it into your stores and checking every other release...",
                "merging it into your stores",
            ),
        ),
        ensure_payload_indexes=_phase(
            phases,
            ops.ensure_payload_indexes,
            (
                "Recorded. Making sure the search indexes exist...",
                "making sure the search indexes exist",
            ),
        ),
        ensure_lexical_index=_phase(
            phases,
            ops.ensure_lexical_index,
            ("Filling the keyword search lane...", "filling the keyword search lane"),
            then="applying the newer data updates",  # they say nothing themselves
        ),
    )


class Narrated:
    """A store writer that says a phase's words the first time one of its methods is called.

    Attributes:
        inner: The writer every call goes to.
    """

    def __init__(self, inner, say, phases: dict[str, str]):
        self.inner = inner
        self._say = say
        self._phases = phases
        self._said: set[str] = set()

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        text = self._phases.get(name)
        if text is None or not callable(attr):
            return attr

        def call(*args, **kwargs):
            if text not in self._said:
                self._said.add(text)
                self._say(text)
            return attr(*args, **kwargs)

        return call


_DROP_QDRANT = {
    "scroll_points_in_release": "Writing the drop's journal (a copy of everything it changes)...",
    "delete_points_in_release": "Removing its points...",
}
_DROP_ARANGO = {
    "put_edges": "Removing or trimming its edges...",
    "delete_edges": "Removing or trimming its edges...",
    "put_entities": "Untagging or removing its entities...",
    "delete_entities": "Untagging or removing its entities...",
}


def _persist_schema(ctx, schema: str, *, releases_held: bool = True) -> None:
    """Record the KG schema the stores now hold, and whether they hold releases.

    Both go where the next run and the MCP read them: the schema in ``consumer/.env`` and
    ``mcp/.env``, and ``EMBEDDINGTON_LEGACY_RELEASES`` in ``mcp/.env``
    (``import_step.persist_legacy_releases``).
    """
    from installer import import_step

    import_step._persist_kg_schema(ctx.repo_root, schema)
    import_step.persist_legacy_releases(ctx.repo_root, releases_held)


def journals_of(folder: Path, name: str) -> list[Path]:
    """Every journal of release ``name`` in ``folder``, kept or rolled back, oldest first.

    A journal is ``drop-<name>-<stamp>...jsonl.zst``, where the stamp is the drop's time with
    its colons made dashes (``2026-12-05T12-00-00+00-00``). The pattern requires that whole
    shape straight after ``<name>-``: a release name has no capital ``T``, so another release
    whose name starts with ``<name>-`` (``au-2027`` beside ``au``) is never matched.
    """
    stamp = r"\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d"
    pattern = re.compile(rf"^drop-{re.escape(name)}-{stamp}[^/]*\.jsonl\.zst$")
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and pattern.match(p.name))


def _not_wanted(ctx, *names: str) -> None:
    """Keep a person's "no" to these releases, so that no update offers them again (#246)."""
    declined.said_no(ctx.state_dir(), "release-add", *({"release": n} for n in names))


# --- the Change kinds ---


class ReleaseAdd:
    """Add a release the install does not hold: a download, then a merge into the stores.

    Params: ``release``. Done when the install holds it.

    Attributes:
        warnings: The last apply's warnings (an index step that failed after the save).
    """

    kind = "release-add"
    level = Level.PREVIEW_FIRST

    def __init__(self):
        self.warnings: list[str] = []

    def is_done(self, ctx, params):
        """True when the install holds the release."""
        return _name(params) in _held(load_state(ctx))

    def preview(self, ctx, params):
        """Sizes, time and disk for the add; refuses what the add would refuse first."""
        name = _name(params)
        wiring = wired(ctx)
        with as_cards(wiring.work_dir):
            from consumer.releases import add as add_mod

            entry = _entry(wiring.index, name)
            current = state_mod.load(ctx.state_dir())
            state_mod.refuse_unfinished(current)
            if current is None:
                add_mod.refuse_foreign_data(wiring.qdrant, wiring.arango, name, ctx.state_dir())
            needed, free = _disk(_add_ops(ctx, wiring), wiring, entry, current)
        mode = FOLLOW_CURRENT if name == wiring.index.current else PINNED
        held = set(_held(current))
        return Preview(
            title=f"Add release {entry.label} ({name})",
            before=[holds_line(held), f"{name} ({entry.label}): {entry_words(entry)}"],
            after=[holds_line(held | {name}), f"{name} {_mode_words(mode)}"],
            steps=_add_steps(entry, needed, free, readd=False),
            backup=None,
            undo=f"embeddington releases drop {name}",
        )

    def apply(self, ctx, params):
        """Add the release; returns one line, with any warnings after it."""
        from consumer.releases import add as add_mod

        self.warnings = []
        name = _name(params)
        wiring = wired(ctx)
        with as_cards(wiring.work_dir):
            entry = _entry(wiring.index, name)
        mode = FOLLOW_CURRENT if name == wiring.index.current else PINNED
        _say(ctx, f"Adding {name}: {download_words(entry.baseline_size_bytes)}.")
        try:
            with add_phases(ctx.console, add_seconds(entry.baseline_size_bytes)) as phases:
                result = add_mod.add_release(
                    entry,
                    client=wiring.client_for(entry),
                    endpoints=wiring.endpoints,
                    qdrant=wiring.qdrant,
                    arango=wiring.arango,
                    state_dir=ctx.state_dir(),
                    work_dir=wiring.work_dir,
                    mode=mode,
                    now=_iso(ctx),
                    index=wiring.index,
                    ops=narrated_add_ops(phases, _add_ops(ctx, wiring)),
                )
        except Exception as exc:
            raise failure_card(
                ctx,
                wiring,
                exc,
                what=f"the add of {name}",
                in_place=lambda: self.is_done(ctx, params),
            ) from exc
        _persist_schema(ctx, wiring.endpoints.kg_schema)
        self.warnings = list(result.warnings)
        return _added_line(result, mode)


def _added_line(result, mode: str) -> str:
    counts = result.counts
    line = (
        f"Added {result.release}: {counts.points} points, {counts.entities} entities and "
        f"{counts.edges} edges; it {_mode_words(mode)}."
    )
    for warning in result.warnings:
        line += f" Warning: {warning}"
    return line


class ReleaseReadd:
    """Add a release again from a fresh download, replacing whatever of it the stores hold.

    Params: ``release``. Done when the install holds it whole (no restoring marker) and its
    last update went through.

    Attributes:
        warnings: The last apply's warnings.
    """

    kind = "release-readd"
    level = Level.PREVIEW_FIRST
    rivals = ("release-drop",)  # keeping it whole and dropping it are its two choices (R36)

    def __init__(self):
        self.warnings: list[str] = []

    def is_done(self, ctx, params):
        """True when the release is held whole and its last update went through."""
        name = _name(params)
        held = _held(load_state(ctx)).get(name)
        if held is None or _marked(ctx, name):
            return False
        return (held.last_update or {}).get("outcome") in _GOOD_OUTCOMES

    def preview(self, ctx, params):
        """What adding it again replaces, downloads and needs."""
        name = _name(params)
        wiring = wired(ctx)
        with as_cards(wiring.work_dir):
            from consumer.releases import add as add_mod

            entry = _entry(wiring.index, name)
            current = state_mod.load(ctx.state_dir())
            state_mod.refuse_unfinished(current)
            if current is None:
                add_mod.refuse_foreign_data(wiring.qdrant, wiring.arango, name, ctx.state_dir())
            needed, free = _disk(_add_ops(ctx, wiring), wiring, entry, current)
            marked = _marked(ctx, name)
        held = _held(current)
        mode = _readd_mode(wiring.index, held, name)
        if name not in held:
            why = f"{name} is not held"
        elif marked:
            why = f"{name}'s data is incomplete: its last add or drop didn't finish"
        else:
            outcome = (held[name].last_update or {}).get("outcome", "never updated")
            why = f"{name} is held; its last update: {outcome}"
        return Preview(
            title=f"Add release {entry.label} ({name}) again",
            before=[holds_line(held), why, f"{name} ({entry.label}): {entry_words(entry)}"],
            after=[
                holds_line(set(held) | {name}),
                f"{name} holds exactly its newest baseline and updates; it {_mode_words(mode)}",
            ],
            steps=_add_steps(entry, needed, free, readd=True),
            backup=None,
            undo=f"None: its old data is replaced. To remove it instead: embeddington releases "
            f"drop {name}",
        )

    def apply(self, ctx, params):
        """Add it again; returns one line, with any warnings after it."""
        from consumer.releases import drop as drop_mod

        self.warnings = []
        name = _name(params)
        wiring = wired(ctx)
        with as_cards(wiring.work_dir):
            entry = _entry(wiring.index, name)
            mode = _readd_mode(wiring.index, _held(state_mod.load(ctx.state_dir())), name)
        _say(ctx, f"Adding {name} again: {download_words(entry.baseline_size_bytes)}.")
        try:
            with add_phases(ctx.console, add_seconds(entry.baseline_size_bytes)) as phases:
                result = drop_mod.readd_release(
                    entry,
                    client=wiring.client_for(entry),
                    endpoints=wiring.endpoints,
                    qdrant=wiring.qdrant,
                    arango=wiring.arango,
                    state_dir=ctx.state_dir(),
                    work_dir=wiring.work_dir,
                    mode=mode,
                    now=_iso(ctx),
                    index=wiring.index,
                    ops=narrated_add_ops(phases, _add_ops(ctx, wiring)),
                )
        except Exception as exc:
            raise failure_card(
                ctx,
                wiring,
                exc,
                what=f"the re-add of {name}",
                in_place=lambda: self.is_done(ctx, params),
            ) from exc
        _persist_schema(ctx, wiring.endpoints.kg_schema)
        self.warnings = list(result.warnings)
        return _added_line(result, mode)


def _readd_mode(index: ReleaseIndex, held: dict, name: str) -> str:
    """A held release keeps its mode (R55); a new one follows if it is the current release."""
    if name in held:
        return held[name].mode
    return FOLLOW_CURRENT if name == index.current else PINNED


class ReleaseDrop:
    """Drop one held release, checking every other one, with a journal to roll back from.

    Params: ``release``. Done when the install no longer holds it.
    """

    kind = "release-drop"
    level = Level.PREVIEW_FIRST
    rivals = ("release-readd",)  # see ReleaseReadd.rivals

    def __init__(self):
        self.warnings: list[str] = []

    def is_done(self, ctx, params):
        """True when the install has a release state that no longer holds the release."""
        current = load_state(ctx)
        return current is not None and _name(params) not in current.held

    def preview(self, ctx, params):
        """The drop's counts, its journal and the temporary disk it needs; writes nothing."""
        from consumer.releases import drop as drop_mod

        name = _name(params)
        wiring = wired(ctx)
        with as_cards(wiring.work_dir):
            current = state_mod.load(ctx.state_dir())
            state_mod.refuse_unfinished(current)
            _refuse_legacy(ctx, current, name)
            p = drop_mod.preview_drop(
                name, state=current, qdrant=wiring.qdrant, arango=wiring.arango, index=wiring.index
            )
            folder = drop_mod.backups_dir(ctx.state_dir())
            journal = drop_mod._journal_path(folder, name, _iso(ctx)())
        edges = p.edges_trimmed + p.edges_deleted
        entities = p.entities_untagged + p.entities_deleted
        size = human_size(backup_estimate(points=p.points, documents=edges + entities))
        rest = set(current.held) - {name}
        before = [holds_line(current.held)]
        before.append(
            f"{name}: {p.points} points; {edges} edges ({p.edges_deleted} only it asserts); "
            f"{entities} entities ({p.entities_deleted} kept by nothing else)"
        )
        before += [
            f"{other}: {c.points} points, {c.entities} entities, {c.edges} edges"
            for other, c in sorted(p.others.items())
        ]
        after = [
            holds_line(rest),
            f"{name}'s {p.points} points, {p.edges_deleted} edges and {p.entities_deleted} "
            f"entities are gone; {p.edges_trimmed} edges and {p.entities_untagged} entities "
            f"only lose {name}'s part",
            "Every other release holds exactly what it holds now",
        ]
        if p.default_reset:
            after.append(f"Searches default to the current release again ({name} was the default)")
        last = (
            "Delete its journals: the feed can download it again"
            if p.offered
            else f"Keep its journals: the feed no longer offers {name}"
        )
        return Preview(
            title=f"Drop release {name}",
            before=before,
            after=after,
            steps=[
                f"Write a journal of everything the drop changes to {journal} (it needs about "
                f"{size} of temporary disk)",
                "Remove its points, then its edges, then its entities",
                "Check the removal matches this preview and every other release is unchanged; "
                "if anything differs, put everything back from the journal",
                "Record the drop and publish the search defaults",
                last,
            ],
            backup=(
                f"{journal}: deleted once the drop checks out"
                if p.offered
                else f"{journal}: kept, because the feed no longer offers {name}"
            ),
            undo=(
                f"embeddington releases add {name} (a fresh download)"
                if p.offered
                else f"None: the drop can't be undone, because the feed no longer offers {name} "
                f"to add it back. Its journals stay in {folder}."
            ),
        )

    def apply(self, ctx, params):
        """Drop the release, saying each phase; returns one line naming every kept journal."""
        from consumer.releases import drop as drop_mod

        self.warnings = []
        name = _name(params)
        wiring = wired(ctx)

        def say(text):
            _say(ctx, text)

        say(
            f"Dropping {name}. This writes a journal, removes its data and checks every other "
            "release; a large release takes several minutes."
        )
        try:
            result = drop_mod.drop_release(
                name,
                state_dir=ctx.state_dir(),
                qdrant=Narrated(wiring.qdrant, say, _DROP_QDRANT),
                arango=Narrated(wiring.arango, say, _DROP_ARANGO),
                now=_iso(ctx),
                index=wiring.index,
            )
        except Exception as exc:
            raise failure_card(
                ctx,
                wiring,
                exc,
                what=f"the drop of {name}",
                in_place=lambda: self.is_done(ctx, params),
            ) from exc
        _not_wanted(ctx, name)
        say("Checked: every other release holds what it held.")
        line = (
            f"Dropped {name}: {result.points} points, {result.edges_deleted} edges and "
            f"{result.entities_deleted} entities removed; {result.edges_trimmed} edges and "
            f"{result.entities_untagged} entities kept for the other releases."
        )
        if result.default_reset:
            line += " Searches default to the current release again."
        if result.journal is not None:
            folder = drop_mod.backups_dir(ctx.state_dir())
            names = ", ".join(p.name for p in journals_of(folder, name))
            line += (
                f" The feed no longer offers {name}, so its journals are kept in {folder}: {names}."
            )
        return line


class ReleaseMigrate:
    """Move a single-release install onto per-release feeds, or finish a move that stopped.

    Params: ``releases``, ``"all"`` or names joined by commas. Done once the state records a
    finished migrate.

    Attributes:
        warnings: The last apply's warnings, from every add.
    """

    kind = "release-migrate"
    level = Level.PREVIEW_FIRST

    def __init__(self):
        self.warnings: list[str] = []

    def is_done(self, ctx, params):
        """True when the install was migrated and no undo of it is under way."""
        current = load_state(ctx)
        return (
            current is not None
            and current.migrated_at is not None
            and not state_mod.undo_unfinished(current)
        )

    def preview(self, ctx, params):
        """The backup it takes, what it removes, and the total download and disk."""
        from consumer.releases import drop as drop_mod
        from consumer.releases import migrate as migrate_mod

        wiring = wired(ctx)
        with as_cards(wiring.work_dir):
            choices = choose(params.get("releases", "all"), wiring.index)
            current = state_mod.load(ctx.state_dir())
            if state_mod.undo_unfinished(current):
                raise rel.UndoUnfinished()
            resume = state_mod.migrate_unfinished(current)
            if current is not None and not resume:
                raise rel.MigrateRefused(_why_not_single(current))
            p = migrate_mod.preview_migrate(
                choices, wiring.index, qdrant=wiring.qdrant, arango=wiring.arango
            )
            legacy = p.legacy_counts
            if not resume and not (legacy.points or legacy.entities or legacy.edges):
                raise rel.MigrateRefused(
                    "its stores hold no single-release data to migrate; add releases instead"
                )
            folder = drop_mod.backups_dir(ctx.state_dir())
            if resume:
                name = str(current.migrate_backup)
            else:
                name = migrate_mod._backup_name(folder, _iso(ctx)())
        backup = backup_estimate(points=legacy.points, documents=legacy.entities + legacy.edges)
        modes = {n: FOLLOW_CURRENT if n == wiring.index.current else PINNED for n in p.releases}
        sizes = ", ".join(
            f"{n} ({human_size(wiring.index.get(n).baseline_size_bytes)})" for n in p.releases
        )
        if resume:
            before = [
                f"A migrate began and didn't finish: its backup is {name}",
                holds_line(current.held),
            ]
            first = f"Use the backup the migrate took when it began: {folder / name}"
        else:
            before = [
                f"This install holds the single-release corpus: {legacy.points} points, "
                f"{legacy.entities} entities, {legacy.edges} edges",
                f"Its cursor: {legacy_cursor(ctx)}",
            ]
            first = (
                f"Back up the single-release stores to {folder / name} (a Qdrant snapshot and a "
                f"graph dump, about {human_size(backup)}) and check the backup before anything "
                "changes"
            )
        return Preview(
            title=(
                "Finish moving this install to per-release feeds"
                if resume
                else "Move this install to per-release feeds"
            ),
            before=before,
            after=[
                "This install holds: " + ", ".join(f"{n} ({modes[n]})" for n in p.releases),
                "Each release updates from its own feed",
            ],
            steps=[
                first,
                "Remove the single-release data",
                f"Download and add {sizes}: "
                f"{download_words(p.download_bytes, adds='for all the adds')}",
                f"It needs about {human_size(p.disk_estimate_bytes + backup)} on disk: "
                f"{human_size(p.disk_estimate_bytes)} for the releases and about "
                f"{human_size(backup)} for the backup",
                "Delete the single-release cursor once every release is added",
            ],
            backup=(
                f"{folder / name}: the single-release stores, their cursor and current_release "
                f"file, kept for {migrate_mod.PRUNE_AFTER.days} days after the migrate finishes"
            ),
            undo="embeddington releases migrate --undo",
        )

    def apply(self, ctx, params):
        """Run (or resume) the migrate, saying each phase; returns one line."""
        from consumer.releases import migrate as migrate_mod

        self.warnings = []
        wiring = wired(ctx)
        with as_cards(wiring.work_dir):
            choices = choose(params.get("releases", "all"), wiring.index)

        def say(text):
            _say(ctx, text)

        phases = add_phases(ctx.console)

        def client_for(entry):  # the migrate asks for it as each release's add begins
            phases.begin(estimate=add_seconds(entry.baseline_size_bytes))
            say(f"Adding {entry.name} ({choices.index(entry.name) + 1} of {len(choices)})...")
            return wiring.client_for(entry)

        given = wiring.migrate_ops  # the real ones bring ops for the adds that only see Linux
        ops = given or migrate_mod.MigrateOps.real(wiring.endpoints)
        ops = dataclasses.replace(
            ops,
            snapshot_qdrant=_only_while(
                phases,
                ops.snapshot_qdrant,
                "Backing up the Qdrant collection...",
                "backing up the Qdrant collection",
            ),
            dump_arango=_only_while(
                phases, ops.dump_arango, "Backing up the graph...", "backing up the graph"
            ),
            # A phase, so that it lasts until the first add begins, and so that a pipe that
            # closed during the backup stops the migrate here, with the live data in place.
            drop_kg=_once(
                lambda line: phases.start(line, "removing the single-release data"),
                ops.drop_kg,
                "Removing the single-release data...",
            ),
            add=narrated_add_ops(phases, (given and given.add) or _add_ops(ctx, wiring)),
        )
        say(
            "Moving this install to per-release feeds. Nothing is removed until the backup "
            "checks out."
        )
        try:
            with phases:
                results = migrate_mod.migrate(
                    choices,
                    index=wiring.index,
                    client_for=client_for,
                    endpoints=wiring.endpoints,
                    qdrant=wiring.qdrant,
                    arango=wiring.arango,
                    state_dir=ctx.state_dir(),
                    work_dir=wiring.work_dir,
                    legacy_cursor=legacy_cursor(ctx),
                    now=_iso(ctx),
                    ops=ops,
                    # As a fresh install does after each add (R91): a migrate that stops after
                    # one already left stores of tagged, v3 data (Minor 4).
                    on_added=lambda _added: _persist_schema(ctx, wiring.endpoints.kg_schema),
                )
        except Exception as exc:
            card = failure_card(
                ctx, wiring, exc, what="the migrate", in_place=lambda: self.is_done(ctx, params)
            )
            raise for_migrate(card, params.get("releases", "all")) from exc
        _persist_schema(ctx, wiring.endpoints.kg_schema)
        # An older no to one it chose needs no ending: an update never offers what is held.
        _not_wanted(ctx, *(n for n in wiring.index.names() if n not in choices))
        self.warnings = [w for result in results for w in result.warnings]
        done = load_state(ctx)
        line = (
            f"Moved this install to per-release feeds: it holds {', '.join(sorted(done.held))}. "
            f"The backup {done.migrate_backup} is kept for {migrate_mod.PRUNE_AFTER.days} days; "
            "until then embeddington releases migrate --undo puts the single-release install back."
        )
        for warning in self.warnings:
            line += f" Warning: {warning}"
        return line


class ReleaseCancelAdd:
    """Take a release off the ones an interrupted install still has to add (R84, NB1).

    The record (``<state>/releases/install-pending.json``) is the install-time choice of a
    fresh install that stopped part way; the next run adds what it names, unasked. Taking a
    name off it changes nothing in the stores: the release isn't held, so there is nothing
    to drop. A person at a terminal does it at once (`release_verbs`); anyone else's waits in
    Pending, as every release change does.

    A release an add left part of can't be taken off: the next run finishes it first,
    because nothing else can be added beside its data (R85), so the change is refused with a
    card that says so and the record is left as it is.

    Params: ``release``. Done when the record doesn't name it and it isn't held.
    """

    kind = CANCEL_ADD
    level = Level.PREVIEW_FIRST

    def __init__(self):
        self.warnings: list[str] = []

    def is_done(self, ctx, params):
        """True when the record doesn't name the release and the install doesn't hold it."""
        from installer import pending_adds

        name = _name(params)
        return name not in pending_adds.read(ctx.state_dir()) and name not in _held(load_state(ctx))

    def preview(self, ctx, params):
        """The record before and after; refuses what the apply would refuse. Writes nothing."""
        from installer import pending_adds

        name = _name(params)
        current = load_state(ctx)
        _refuse_cancel(ctx, current, name)
        names = pending_adds.read(ctx.state_dir())
        rest = [n for n in names if n != name]
        held = _held(current)
        return Preview(
            title=f"Don't add release {name}",
            before=[
                f"Still to add, from an install that stopped part way: {', '.join(names)}",
                holds_line(held),
            ],
            after=[f"Still to add: {', '.join(rest) or 'nothing'}", holds_line(held)],
            steps=[
                f"Take {name} off the releases still to add, so the next run doesn't add it. "
                f"Nothing in your stores changes: {name} isn't held."
            ],
            backup=None,
            undo=f"embeddington releases add {name}",
        )

    def apply(self, ctx, params):
        """Rewrite the record without the release, under the install lock; returns one line."""
        from consumer.releases.lock import install_lock
        from installer import pending_adds

        self.warnings = []
        name = _name(params)
        with as_cards():
            with install_lock(ctx.state_dir()):  # a running install can't put it back
                _refuse_cancel(ctx, state_mod.load(ctx.state_dir()), name)
                pending_adds.remove(ctx.state_dir(), name)
        _not_wanted(ctx, name)
        return (
            f"{name} won't be added: it was still waiting from an install that stopped part "
            "way, and isn't held, so there was nothing else to drop."
        )


def _refuse_cancel(ctx, current, name: str) -> None:
    """Refuse taking ``name`` off the record when that can't stop it being added.

    Raises:
        SetupError: EMB-46 when an add of it left part of its data (the next run finishes it
            first, whatever the record says), or when it is held by now (only a drop removes
            it).
    """
    from installer.errors import SetupError

    drop, add = f"embeddington releases drop {name}", f"embeddington releases add {name}"
    if name in _held(current):
        raise SetupError(
            "EMB-46",
            f"{name} was added since this was asked, so it is held now. Nothing was changed.",
            f"To remove it, drop it: {drop}",
            fix_command=drop,
        )
    with as_cards():
        partial = state_mod.partial_releases_not_held(ctx.state_dir(), current)
    if name in partial:
        raise SetupError(
            "EMB-46",
            f"{name} isn't held yet, so there is nothing to drop: an add of it stopped part way "
            "and left part of its data in your stores, and the next run finishes it, because "
            "nothing else can be added beside its data. Nothing was changed.",
            f"Let the next run finish it (or finish it now: {add}), then drop it after that "
            f"with {drop}",
            fix_command=add,
        )


def choose(releases: str, index: ReleaseIndex) -> list[str]:
    """The release names ``releases`` means: ``"all"`` is every offered release, in index order.

    Raises:
        ReleaseNotOffered: A name the index doesn't offer.
    """
    if releases.strip() == "all":
        return index.names()
    names = list(dict.fromkeys(n.strip() for n in releases.split(",") if n.strip()))
    for name in names:
        _entry(index, name)
    return names


def _why_not_single(current) -> str:
    if current.migrated_at is not None:
        return f"it was already migrated to per-release feeds, at {current.migrated_at}"
    if current.held:
        return "it already holds releases, so it is not a single-release install"
    return "it has a release state that holds no release; add releases instead"


class ReleaseMigrateUndo:
    """Put the single-release install back from the backup the migrate took.

    Params: none. Done when the install has no release state.
    """

    kind = "release-migrate-undo"
    level = Level.PREVIEW_FIRST

    def __init__(self):
        self.warnings: list[str] = []

    def is_done(self, ctx, params):
        """True when the install has no release state (nothing migrated to undo)."""
        return load_state(ctx) is None

    def preview(self, ctx, params):
        """What the undo restores from which backup; refuses what the undo would refuse."""
        wiring = wired(ctx)
        with as_cards(wiring.work_dir):
            current = state_mod.load(ctx.state_dir())
            folder, meta = _backup_of(ctx, current)
        counts = meta.get("counts", {})
        held = sorted(_held(current))
        when = (
            f"migrated at {current.migrated_at}"
            if current.migrated_at
            else "its migrate didn't finish"
        )
        again = f" --releases {','.join(held)}" if held else ""
        return Preview(
            title=f"Undo the migrate: put the single-release install back from {folder.name}",
            before=[f"{holds_line(held)} ({when})", f"The backup: {folder}"],
            after=[
                "This install holds the single-release corpus again, as the backup holds it: "
                f"{counts.get('points', '?')} points, {counts.get('entities', '?')} entities, "
                f"{counts.get('edges', '?')} edges",
                "Its single-release cursor and current_release file are back; the release state "
                "is gone",
            ],
            steps=[
                "Check the backup is whole",
                "Remove every release's data",
                "Restore the Qdrant snapshot and the graph dump from the backup",
                "Check the restored counts against the backup",
                "Put the cursor and current_release file back, then delete the release state",
            ],
            backup=f"None new: {folder} is kept",
            undo=f"embeddington releases migrate{again} (a fresh download)",
        )

    def apply(self, ctx, params):
        """Run the undo, saying each phase; returns one line."""
        from consumer.releases import migrate as migrate_mod

        self.warnings = []
        wiring = wired(ctx)
        with as_cards(wiring.work_dir):
            folder, meta = _backup_of(ctx, state_mod.load(ctx.state_dir()))

        def say(text):
            _say(ctx, text)

        ops = wiring.migrate_ops or migrate_mod.MigrateOps.real(wiring.endpoints)
        ops = dataclasses.replace(
            ops,
            restore_qdrant=_before(
                say, ops.restore_qdrant, "Restoring the Qdrant collection from the backup..."
            ),
            restore_arango=_before(
                say, ops.restore_arango, "Restoring the graph from the backup..."
            ),
        )
        say(f"Putting the single-release install back from {folder.name}...")
        try:
            migrate_mod.undo_migrate(
                state_dir=ctx.state_dir(),
                endpoints=wiring.endpoints,
                ops=ops,
                index=wiring.index,
                now=_iso(ctx),
            )
        except Exception as exc:
            raise failure_card(
                ctx, wiring, exc, what="the undo", in_place=lambda: self.is_done(ctx, params)
            ) from exc
        schema = _schema_of(meta)
        if schema is not None:
            _persist_schema(ctx, schema, releases_held=False)
        else:
            from installer import import_step

            import_step.persist_legacy_releases(ctx.repo_root, False)
        return (
            f"Put the single-release install back from {folder.name}. The backup is kept in "
            f"{folder.parent}."
        )


def _backup_of(ctx, current) -> tuple[Path, dict]:
    """The migrate's backup folder and its ``backup.json``.

    Raises:
        UndoRefused: There is no migrate, or its backup is gone or unreadable.
    """
    from consumer.releases import drop as drop_mod

    if current is None or (current.migrated_at is None and not current.migrate_backup):
        raise rel.UndoRefused("this install was never migrated")
    if not current.migrate_backup:
        raise rel.UndoRefused("its backup was pruned, so there is no backup to undo it from")
    folder = drop_mod.backups_dir(ctx.state_dir()) / str(current.migrate_backup)
    if not folder.is_dir():
        raise rel.UndoRefused(
            f"its backup {folder.name} is gone, so the migrate can no longer be undone"
        )
    try:
        meta = json.loads((folder / "backup.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise rel.UndoRefused(
            f"the backup {folder.name} is damaged (its backup.json cannot be read)"
        ) from None
    if not isinstance(meta, dict):
        raise rel.UndoRefused(
            f"the backup {folder.name} is damaged (its backup.json is not an object)"
        )
    return folder, meta


def _schema_of(meta: dict) -> str | None:
    """The KG schema a backup's graph is in, from the collections it holds."""
    from embeddington.apply.schema_names import KNOWN_KG_SCHEMAS, resolve_schema_names

    held = meta.get("collections") or {}
    for schema in sorted(KNOWN_KG_SCHEMAS, reverse=True):  # the newest generation wins
        if resolve_schema_names(schema)["entities"] in held:
            return schema
    return None


for _change in (
    ReleaseAdd(),
    ReleaseDrop(),
    ReleaseReadd(),
    ReleaseMigrate(),
    ReleaseMigrateUndo(),
    ReleaseCancelAdd(),
):
    register(_change)
