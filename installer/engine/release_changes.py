"""The release Change kinds, the cards for every release-engine error, and the wiring they share.

Five preview-first kinds are registered here (``installer.engine.pending`` imports this module,
so ``embeddington approve`` finds them): ``release-add``, ``release-drop``, ``release-readd``,
``release-migrate`` and ``release-migrate-undo``. Each one's ``is_done`` reads the release state
alone; its ``preview`` reads the stores and the release index and writes nothing; its ``apply``
runs the engine in ``consumer.releases`` and prints what it is doing as it goes, because a large
release takes minutes to add or drop.

Every exception the engine raises becomes a card (`release_error`): each release error class
has its own advice, errors with the same advice share a code, download and checksum errors keep
EMB-41 and EMB-42, and anything nobody expected is EMB-99 naming only its class. When a change
finished but publishing the search defaults after it did not, the card says so (EMB-93) and
names the command that publishes them again.

The production wiring (`connect`) is the one place the local stores' addresses and the feed's
repository are filled in; tests replace it with fakes. Heavy modules (the store clients, zstd,
the HTTP fetcher) are imported inside functions, so importing this module stays cheap.
"""

from __future__ import annotations

import contextlib
import dataclasses
import http.client
import json
import re
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from consumer.releases import errors as rel
from consumer.releases import state as state_mod
from consumer.releases.index import ReleaseEntry, ReleaseIndex, human_size
from embeddington.errors import (
    ChainGapError,
    ChecksumError,
    EmbeddingtonError,
    ManifestError,
    SchemaVersionError,
)
from installer.engine import cards, display
from installer.engine.changes import Preview, register
from installer.engine.levels import Level
from installer.errors import SetupError

# Download speed the previews' time estimates assume. Task 12 replaces it with a measured value.
BYTES_PER_SECOND = 5_000_000
# Rough on-disk bytes per stored point (a vector plus its payload and text) and per graph
# document, for sizing a migrate's backup and a drop's journal before either is written.
BACKUP_BYTES_PER_POINT = 8_000
BACKUP_BYTES_PER_DOCUMENT = 1_000
FEED_REPO = "whiffernet/embeddington"
FEED_KG_SCHEMA = "v3"  # every per-release feed is a v3 feed
FOLLOW_CURRENT, PINNED = "follow-current", "pinned"
_GOOD_OUTCOMES = frozenset({"added", "updated", "up-to-date"})
_BUNDLE_FIX = (
    "Run `embeddington bundle`, then open an issue at "
    "https://github.com/whiffernet/embeddington/issues and attach the file it writes."
)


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
    from consumer import state_paths, writers
    from consumer.fetcher import HttpFetcher
    from consumer.releases.index import feed_client, fetch_index
    from consumer.releases.stores import StoreEndpoints
    from embeddington.apply.schema_names import resolve_schema_names
    from installer import import_step, stack

    password = stack.read_password(Path(ctx.repo_root) / "consumer" / ".env")
    fetcher = HttpFetcher()
    index = fetch_index(fetcher, FEED_REPO)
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
    return Wiring(
        index=index,
        endpoints=endpoints,
        qdrant=writers.QdrantConsumerWriter.connect(endpoints.qdrant_url, endpoints.collection),
        arango=writers.ArangoConsumerWriter.connect(
            endpoints.arango_url,
            endpoints.database,
            endpoints.username,
            password,
            entities=names["entities"],
            relationships=names["relationships"],
        ),
        client_for=lambda entry: feed_client(fetcher, FEED_REPO, entry),
        work_dir=state_paths.default_work_dir(ctx.env, ctx.home),
    )


def legacy_cursor(ctx) -> Path:
    """The single-release install's cursor file: ``<state>/.cursor``."""
    from consumer import state_paths

    return state_paths.default_cursor_path(ctx.env, ctx.home)


# --- the cards ---


def _card(code, friendly, fix, command=None):
    return SetupError(code, friendly, fix, fix_command=command)


def _undo_unfinished(_exc, _work_dir):
    return _card(
        "EMB-96",
        "An undo of this install's migrate began and didn't finish, so only the undo may "
        "change the install now. Nothing was changed.",
        "Run the undo again: embeddington releases migrate --undo",
        "embeddington releases migrate --undo",
    )


def _migrate_unfinished(_exc, _work_dir):
    return _card(
        "EMB-96",
        "This install's migrate to per-release feeds didn't finish, so only the migrate or "
        "its undo may change the install now. Nothing was changed.",
        "Finish it: embeddington releases migrate. Or go back to the single-release install: "
        "embeddington releases migrate --undo",
        "embeddington releases migrate",
    )


def _undo_incomplete(exc, _work_dir):
    return _card(
        "EMB-96",
        f"The undo of the migrate didn't finish: {exc.detail}. The backup {exc.backup} and the "
        "release state are kept.",
        "Run the undo again: embeddington releases migrate --undo",
        "embeddington releases migrate --undo",
    )


def _migrate_incomplete(exc, _work_dir):
    step = (
        "removing the single-release data"
        if exc.release is None
        else f"adding release {exc.release!r}"
    )
    cause = exc.__cause__
    why = f" ({type(cause).__name__})" if cause is not None else ""
    done = ", ".join(exc.held) or "none"
    return _card(
        "EMB-96",
        f"The migrate stopped while {step}{why}. Releases added so far: {done}.",
        "Run it again to finish it (it picks up where it stopped): embeddington releases "
        "migrate. Or go back to the single-release install: embeddington releases migrate --undo",
        "embeddington releases migrate",
    )


def _unfinished_add(exc, _work_dir):
    return _card(
        "EMB-96",
        f"An earlier add of {exc.release!r} stopped part way and left part of its data in your "
        "stores, so nothing else can be added until it is finished.",
        f"Add it again to finish it: embeddington releases add {exc.release}",
        f"embeddington releases add {exc.release}",
    )


def _not_offered(exc, _work_dir):
    return _card(
        "EMB-46",
        f"The release index doesn't offer a release called {exc.release!r}.",
        "See the releases on offer: embeddington releases list",
        "embeddington releases list",
    )


def _not_held(exc, _work_dir):
    return _card(
        "EMB-46",
        f"This install doesn't hold a release called {exc.release!r}.",
        "See the releases it holds: embeddington releases list",
        "embeddington releases list",
    )


def _last_release(exc, _work_dir):
    return _card(
        "EMB-47",
        f"{exc.release!r} is the only release this install holds, so dropping it would leave "
        "nothing to search. Nothing was changed.",
        f"Add another release first (embeddington releases add <name>), then drop {exc.release}.",
    )


def _check_failed(exc, _work_dir):
    return _card(
        "EMB-48",
        f"Release {exc.release!r} failed a check: {exc.detail}.",
        "Run the same command again. If it fails the same way, " + _BUNDLE_FIX,
    )


def _legacy(_exc, _work_dir):
    return _card(
        "EMB-49",
        "This install holds the single-release corpus, so releases can't be added, dropped or "
        "chosen beside it. Nothing was changed.",
        "Move it to per-release feeds first: embeddington releases migrate (it shows what it "
        "will do before it changes anything)",
        "embeddington releases migrate",
    )


def _not_enough_disk(exc, work_dir):
    where = f"the disk that holds {work_dir}" if work_dir else "the disk your state folder is on"
    return _card(
        "EMB-91",
        f"This needs about {human_size(exc.needed)} of free disk for the download and staging, "
        f"and only {human_size(exc.free)} is free. Nothing was changed.",
        f"Free at least {human_size(max(exc.needed - exc.free, 0))} on {where}, then run the "
        "same command again.",
    )


def _state_damaged(exc, _work_dir):
    return _card(
        "EMB-92",
        f"Your release state file is damaged, so nothing was changed: {exc}.",
        "Leave the file as it is: it records which releases your stores hold. " + _BUNDLE_FIX,
        "embeddington bundle",
    )


def _busy(_exc, _work_dir):
    return _card(
        "EMB-94",
        "Another embeddington change (an update, an add, a drop or a migrate) is running on "
        "this install, so this one didn't start. Nothing was changed.",
        "Wait for it to finish, then run the same command again.",
    )


def _migrate_refused(exc, _work_dir):
    return _card(
        "EMB-95",
        f"The migrate can't run: {exc.detail}. Nothing was changed.",
        "See what this install holds: embeddington releases list",
        "embeddington releases list",
    )


def _undo_refused(exc, _work_dir):
    return _card(
        "EMB-95",
        f"The migrate can't be undone: {exc.detail}. Nothing was changed.",
        "See what this install holds: embeddington releases list",
        "embeddington releases list",
    )


def _backup_failed(exc, _work_dir):
    return _card(
        "EMB-95",
        f"The backup taken before the migrate didn't check out ({exc.detail}), so the migrate "
        "stopped. Nothing was changed, and the unfinished backup was removed.",
        "Make sure the disk your state folder is on has room for a copy of your stores, then "
        "run embeddington releases migrate again.",
        "embeddington releases migrate",
    )


def _migrated(_exc, _work_dir):
    return _card(
        "EMB-97",
        "This install holds per-release data, so the single-release updater won't touch it.",
        "Use embeddington update: it updates each release this install holds.",
        "embeddington update",
    )


# Checked in order: a subclass comes before its base (UndoUnfinished before MigrateUnfinished).
_ENGINE_CARDS: tuple[tuple[type, Callable[[Any, Any], SetupError]], ...] = (
    (rel.UndoUnfinished, _undo_unfinished),
    (rel.MigrateUnfinished, _migrate_unfinished),
    (rel.UndoIncomplete, _undo_incomplete),
    (rel.MigrateIncomplete, _migrate_incomplete),
    (rel.UnfinishedAdd, _unfinished_add),
    (rel.ReleaseNotOffered, _not_offered),
    (rel.ReleaseNotHeld, _not_held),
    (rel.LastReleaseRefused, _last_release),
    (rel.ReleaseCheckFailed, _check_failed),
    (rel.LegacyInstall, _legacy),
    (rel.NotEnoughDisk, _not_enough_disk),
    (rel.ReleaseStateError, _state_damaged),
    (rel.InstallBusy, _busy),
    (rel.MigrateRefused, _migrate_refused),
    (rel.UndoRefused, _undo_refused),
    (rel.BackupCheckFailed, _backup_failed),
    (rel.MigratedInstall, _migrated),
)
# What the feed's fetcher (urllib) raises. Matched by type, never by name: the store clients
# have their own errors named HTTPError and ConnectionError, and a store that is down is not a
# failed download.
_DOWNLOAD_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException)
# The same errors by class name, for an update's recorded outcome, which keeps only the name.
_DOWNLOAD_NAMES = frozenset(
    {
        "URLError",
        "HTTPError",
        "TimeoutError",
        "timeout",
        "ConnectionError",
        "ConnectionResetError",
        "ConnectionRefusedError",
        "ConnectionAbortedError",
        "BrokenPipeError",
        "RemoteDisconnected",
        "IncompleteRead",
        "HTTPException",
    }
)
_CHECKSUM_NAMES = frozenset({"ChecksumError", "SnapshotChecksumError"})
_FEED_ERRORS = (ManifestError, SchemaVersionError, ChainGapError)


def _named(exc: BaseException, names: frozenset[str]) -> bool:
    """Whether ``exc``'s class, or a class it derives from, has one of ``names``."""
    return any(cls.__name__ in names for cls in type(exc).__mro__)


def _missing_from_feed(exc: BaseException) -> bool:
    """The fetcher's 404: a FileNotFoundError naming the URL it asked for."""
    return (
        isinstance(exc, FileNotFoundError)
        and bool(exc.args)
        and str(exc.args[0]).startswith(("https://", "http://"))
    )


def release_error(exc: BaseException, *, work_dir: Path | None = None) -> SetupError:
    """Turn anything a release change raised into its card.

    A SetupError is returned unchanged. Each release-engine error has its own advice; download
    and HTTP errors are EMB-41, checksum errors EMB-42, the feed's and the stores' own errors
    EMB-45, and anything else EMB-99, which names only the exception's class (its message can
    carry secrets). A note the engine added to the exception (a drop's rollback says how it
    went) is kept at the end of the card's text.

    Args:
        exc: The exception.
        work_dir: Where downloads go, named by the not-enough-disk card.

    Returns:
        The card.
    """
    if isinstance(exc, SetupError):
        return exc
    err = _classify(exc, work_dir)
    notes = " ".join(str(n) for n in getattr(exc, "__notes__", ()) if n)
    if notes:
        err = SetupError(err.code, f"{err.friendly} {notes}", err.fix, fix_command=err.fix_command)
    return err


def _classify(exc: BaseException, work_dir: Path | None) -> SetupError:
    for cls, build in _ENGINE_CARDS:
        if isinstance(exc, cls):
            return build(exc, work_dir)
    if isinstance(exc, ChecksumError) or _named(exc, _CHECKSUM_NAMES):
        return _card(
            "EMB-42",
            "A downloaded file didn't match its checksum, so nothing from it was used.",
            "Run the same command again: it downloads the file afresh. If it repeats, "
            + _BUNDLE_FIX,
        )
    if isinstance(exc, _DOWNLOAD_ERRORS):
        return _card(
            "EMB-41",
            f"A download from the release feed failed ({type(exc).__name__}).",
            "Check your internet connection, then run the same command again; downloads start "
            "afresh.",
        )
    if _missing_from_feed(exc):
        return _card(
            "EMB-41",
            "A file the release feed should have isn't there (HTTP 404).",
            "Run the same command again in a few minutes; if it repeats, " + _BUNDLE_FIX,
        )
    if isinstance(exc, _FEED_ERRORS):
        return _card(
            "EMB-45",
            f"The release feed couldn't be used ({type(exc).__name__}: "
            f"{display.one_line(str(exc), limit=300)}).",
            "Run the same command again later; if it repeats, " + _BUNDLE_FIX,
        )
    if isinstance(exc, EmbeddingtonError):
        return _card(
            "EMB-45",
            f"A step that reads or writes your stores failed "
            f"({type(exc).__name__}: {display.one_line(str(exc), limit=300)}).",
            "Run the same command again; if it repeats, " + _BUNDLE_FIX,
            "embeddington bundle",
        )
    return cards.unexpected_error(exc)


# The code each release-engine error's card has, by class name: an update records only the name.
_OUTCOME_CODES = {
    "ReleaseNotOffered": "EMB-46",
    "ReleaseNotHeld": "EMB-46",
    "LastReleaseRefused": "EMB-47",
    "ReleaseCheckFailed": "EMB-48",
    "LegacyInstall": "EMB-49",
    "NotEnoughDisk": "EMB-91",
    "ReleaseStateError": "EMB-92",
    "InstallBusy": "EMB-94",
    "MigrateRefused": "EMB-95",
    "UndoRefused": "EMB-95",
    "BackupCheckFailed": "EMB-95",
    "UnfinishedAdd": "EMB-96",
    "MigrateIncomplete": "EMB-96",
    "MigrateUnfinished": "EMB-96",
    "UndoIncomplete": "EMB-96",
    "UndoUnfinished": "EMB-96",
    "MigratedInstall": "EMB-97",
}


def outcome_code(error_class: str) -> str:
    """The card code for a release whose last update failed, from its error's class name.

    The update records only the class name (``last_update.error_code``). Download and HTTP
    errors are EMB-41 and checksum errors EMB-42; a release-engine error has its own code;
    anything else is EMB-99, shown with the class name (R31).

    Args:
        error_class: The recorded class name, for example ``"URLError"``.

    Returns:
        The code, for example ``"EMB-41"``.
    """
    if error_class in _CHECKSUM_NAMES:
        return "EMB-42"
    if error_class in _DOWNLOAD_NAMES or error_class == "FileNotFoundError":
        return "EMB-41"
    return _OUTCOME_CODES.get(error_class, "EMB-99")


@contextlib.contextmanager
def _as_cards(work_dir: Path | None = None):
    """Raise whatever the block raises as its card; ``hold.work_dir`` may be set inside."""
    hold = SimpleNamespace(work_dir=work_dir)
    try:
        yield hold
    except SetupError:
        raise
    except Exception as exc:  # noqa: BLE001 - every engine failure becomes a card
        raise release_error(exc, work_dir=hold.work_dir) from exc


def wired(ctx) -> Wiring:
    """`connect`, with any failure turned into its card."""
    with _as_cards():
        return connect(ctx)


def load_state(ctx):
    """The install's release state, or None when it has none; a damaged file is EMB-92."""
    with _as_cards():
        return state_mod.load(ctx.state_dir())


def stale_defaults(state_dir: Path, index: ReleaseIndex) -> bool:
    """Whether the published search defaults differ from what the state and index say now.

    Reads ``current_release``, ``newest_release`` and ``releases/offered.json`` and compares
    them with what ``state.publish_search_defaults`` would write. An install that holds no
    release publishes nothing, so its defaults are never stale.

    Args:
        state_dir: The install's state directory.
        index: The release index.

    Returns:
        True when a publish is owed.
    """
    current = state_mod.load(state_dir)
    if current is None or not current.held:
        return False
    resolved, _note = state_mod.resolve_default(current, index)
    root = Path(state_dir)

    def read(path: Path) -> str | None:
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return None

    if read(root / "current_release") != resolved + "\n":
        return True
    if read(root / "newest_release") != index.current + "\n":
        return True
    want = [
        {
            "name": e.name,
            "label": e.label,
            "status": e.status,
            "frozen_on": e.frozen_on,
            "held": e.name in current.held,
        }
        for e in index.releases
    ]
    try:
        return json.loads(read(root / "releases" / "offered.json") or "null") != want
    except ValueError:
        return True


def failure_card(ctx, wiring: Wiring, exc: BaseException, *, what: str, in_place) -> SetupError:
    """The card for a change that raised, told apart by whether the change itself finished.

    When the change is in place and the published search defaults are stale, publishing after
    it failed: EMB-93, whose command publishes them again. When it is in place and the defaults
    are current, a step after it failed: the failure's own card, saying the change finished.
    Otherwise the failure's own card.

    Args:
        ctx: The EngineContext.
        wiring: The wiring the change ran with.
        exc: What it raised.
        what: The change, in words ("the drop of b").
        in_place: Callable returning whether the change is in place now.

    Returns:
        The card.
    """
    card = release_error(exc, work_dir=wiring.work_dir)
    if isinstance(exc, SetupError):
        return card
    try:
        done = bool(in_place())
        stale = done and stale_defaults(ctx.state_dir(), wiring.index)
        default = state_mod.load(ctx.state_dir()).default_release if stale else None
    except Exception:  # noqa: BLE001 - the original failure is the one to report
        return card
    if stale:
        command = f"embeddington releases default {default}"
        why = display.one_line(f"{type(exc).__name__}: {exc}", limit=200)
        return _card(
            "EMB-93",
            f"{_upper(what)} itself finished, but the search defaults weren't updated ({why}), "
            "so searches can still use the old default release.",
            f"Publish them again: {command} (the next embeddington update publishes them too).",
            command,
        )
    if done:
        return SetupError(
            card.code,
            f"{_upper(what)} itself finished, but a step after it failed. {card.friendly}",
            card.fix,
            fix_command=card.fix_command,
        )
    return card


def _upper(text: str) -> str:
    return text[:1].upper() + text[1:]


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


def download_words(n: int) -> str:
    """``"628 MB to download, about 2 minutes at 5 MB/s"``."""
    return (
        f"{human_size(n)} to download, {duration(n / BYTES_PER_SECOND)} at "
        f"{human_size(BYTES_PER_SECOND)}/s"
    )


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
    with _as_cards():
        current = state_mod.load(ctx.state_dir())
        _refuse_legacy(ctx, current, name)
        if name not in current.held:
            raise rel.ReleaseNotHeld(name)
        return current


def _disk(ops, wiring: Wiring, entry: ReleaseEntry) -> tuple[int, int]:
    """(needed, free) for adding ``entry``; NotEnoughDisk when it doesn't fit."""
    needed = entry.baseline_size_bytes + entry.disk_estimate_bytes
    free = ops.free_space(Path(wiring.work_dir))
    if free < needed:
        raise rel.NotEnoughDisk(needed, free)
    return needed, free


def _add_ops(wiring: Wiring):
    from consumer.releases.add import AddOps

    return wiring.add_ops or AddOps.real(wiring.endpoints)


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
    """``fn``, saying ``text`` (or ``text(*args)``) first."""

    def inner(*args, **kwargs):
        say(text(*args, **kwargs) if callable(text) else text)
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


def narrated_add_ops(say, ops):
    """``ops`` (an AddOps), saying each phase of the add as it starts."""
    return dataclasses.replace(
        ops,
        download=_before(
            say, ops.download, lambda _c, _t, asset, *_a, **_k: f"Downloading {asset}..."
        ),
        decompress=_before(say, ops.decompress, "Unpacking the graph..."),
        restore_arango_dump=_before(
            say,
            ops.restore_arango_dump,
            lambda _db, _dump, import_data=True: (
                "Restoring the graph into a staging database and checking it..."
                if import_data
                else "Creating the graph's structure..."
            ),
        ),
        ensure_named_graph=_before(
            say,
            ops.ensure_named_graph,
            "Merging it into your stores and checking every other release...",
        ),
        ensure_payload_indexes=_before(
            say, ops.ensure_payload_indexes, "Recorded. Making sure the search indexes exist..."
        ),
        ensure_lexical_index=_before(
            say, ops.ensure_lexical_index, "Filling the keyword search lane..."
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


def _persist_schema(ctx, schema: str) -> None:
    """Record the KG schema the stores now hold where the next run and the MCP read it."""
    from installer import import_step

    import_step._persist_kg_schema(ctx.repo_root, schema)


def journals_of(folder: Path, name: str) -> list[Path]:
    """Every journal of release ``name`` in ``folder``, kept or rolled back, oldest first.

    A journal is ``drop-<name>-<stamp>...``; the stamp starts with a digit, so another
    release whose name starts with ``<name>-`` is not matched.
    """
    pattern = re.compile(rf"^drop-{re.escape(name)}-\d.*\.jsonl\.zst$")
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and pattern.match(p.name))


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
        with _as_cards(wiring.work_dir):
            from consumer.releases import add as add_mod

            entry = _entry(wiring.index, name)
            current = state_mod.load(ctx.state_dir())
            state_mod.refuse_unfinished(current)
            if current is None:
                add_mod.refuse_foreign_data(wiring.qdrant, wiring.arango, name, ctx.state_dir())
            needed, free = _disk(_add_ops(wiring), wiring, entry)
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
        with _as_cards(wiring.work_dir):
            entry = _entry(wiring.index, name)
        mode = FOLLOW_CURRENT if name == wiring.index.current else PINNED
        _say(ctx, f"Adding {name}: {download_words(entry.baseline_size_bytes)}.")
        try:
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
                ops=narrated_add_ops(lambda t: _say(ctx, t), _add_ops(wiring)),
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
        with _as_cards(wiring.work_dir):
            from consumer.releases import add as add_mod

            entry = _entry(wiring.index, name)
            current = state_mod.load(ctx.state_dir())
            state_mod.refuse_unfinished(current)
            if current is None:
                add_mod.refuse_foreign_data(wiring.qdrant, wiring.arango, name, ctx.state_dir())
            needed, free = _disk(_add_ops(wiring), wiring, entry)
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
        with _as_cards(wiring.work_dir):
            entry = _entry(wiring.index, name)
            mode = _readd_mode(wiring.index, _held(state_mod.load(ctx.state_dir())), name)
        _say(ctx, f"Adding {name} again: {download_words(entry.baseline_size_bytes)}.")
        try:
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
                ops=narrated_add_ops(lambda t: _say(ctx, t), _add_ops(wiring)),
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
        with _as_cards(wiring.work_dir):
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
        with _as_cards(wiring.work_dir):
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
                f"Download and add {sizes}: {download_words(p.download_bytes)} in all",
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
        with _as_cards(wiring.work_dir):
            choices = choose(params.get("releases", "all"), wiring.index)

        def say(text):
            _say(ctx, text)

        def client_for(entry):
            say(f"Adding {entry.name} ({choices.index(entry.name) + 1} of {len(choices)})...")
            return wiring.client_for(entry)

        ops = wiring.migrate_ops or migrate_mod.MigrateOps.real(wiring.endpoints)
        ops = dataclasses.replace(
            ops,
            snapshot_qdrant=_before(
                say, ops.snapshot_qdrant, "Backing up the Qdrant collection..."
            ),
            dump_arango=_before(say, ops.dump_arango, "Backing up the graph..."),
            drop_kg=_once(say, ops.drop_kg, "Removing the single-release data..."),
            add=narrated_add_ops(say, ops.add or _add_ops(wiring)),
        )
        say(
            "Moving this install to per-release feeds. Nothing is removed until the backup "
            "checks out."
        )
        try:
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
            )
        except Exception as exc:
            raise failure_card(
                ctx, wiring, exc, what="the migrate", in_place=lambda: self.is_done(ctx, params)
            ) from exc
        _persist_schema(ctx, wiring.endpoints.kg_schema)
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
        with _as_cards(wiring.work_dir):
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
        with _as_cards(wiring.work_dir):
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
            _persist_schema(ctx, schema)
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
):
    register(_change)
