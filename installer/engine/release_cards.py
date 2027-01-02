"""The error cards for every release change, from one table.

`release_error` turns anything a release change raised into its card, and `outcome_code` gives
the code a release's recorded update failure is shown with in ``embeddington releases list``.
Both read the one ordered table `_RULES`, so a live failure and the same failure recorded by an
update always show the same code. Each release-engine error has its own advice; download errors
keep EMB-41 and checksum errors EMB-42; the feed's and the stores' own errors are EMB-45, with
advice for a release command; anything nobody expected is EMB-99, naming only its class.

`failure_card` tells a change that failed apart from one that finished and then failed to
publish the search defaults (EMB-93, whose command publishes them again). `for_migrate` puts the
exact ``embeddington releases migrate --releases ...`` that began a migrate into the cards that
say to run it again: the engine resumes with the releases the new run chooses, so plain
``embeddington releases migrate`` after ``--releases b`` would add every offered release.

Everything here is cheap to import: the store clients' and restore_ops' errors are matched by
class name, not imported.
"""

from __future__ import annotations

import builtins
import contextlib
import errno
import http.client
import json
import re
import shlex
import socket
import ssl
import urllib.error
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import installer.handover  # noqa: F401 - first: it ends an older version's update

# isort: split
from consumer.releases import errors as rel
from consumer.releases import state as state_mod
from consumer.releases.index import ReleaseIndex, human_size
from embeddington import errors as emb_errors
from embeddington.errors import (
    ChainGapError,
    ChecksumError,
    EmbeddingtonError,
    ManifestError,
    RecordError,
    SchemaVersionError,
)
from installer import runner, windows_side
from installer.engine import cards, context, display
from installer.engine.release_health import GET_IT_BACK, MIGRATE_UNDO, SAME_MIGRATE, Trouble
from installer.errors import SetupError

BUNDLE_FIX = (
    "Run `embeddington bundle`, then open an issue at "
    "https://github.com/whiffernet/embeddington/issues and attach the file it writes."
)


def _card(code, friendly, fix, command=None, *, rerun=False):
    return SetupError(code, friendly, fix, fix_command=command, rerun=rerun)


# --- each card's words (the code comes from the table) ---


def _undo_unfinished(code, _exc, _work_dir):
    return _card(
        code,
        "An undo of this install's migrate began and didn't finish, so only the undo may "
        "change the install now. Nothing was changed.",
        f"Run the undo again: {MIGRATE_UNDO}",
        MIGRATE_UNDO,
    )


def _migrate_unfinished(code, _exc, _work_dir):
    return _card(
        code,
        "This install's migrate to per-release feeds didn't finish, so only the migrate or "
        "its undo may change the install now. Nothing was changed.",
        f"Finish it: run {SAME_MIGRATE} again. Or go back to the single-release install: "
        f"{MIGRATE_UNDO}",
    )


def _undo_incomplete(code, exc, _work_dir):
    return _card(
        code,
        f"The undo of the migrate didn't finish: {exc.detail}. The backup {exc.backup} and the "
        "release state are kept.",
        f"Run the undo again: {MIGRATE_UNDO}",
        MIGRATE_UNDO,
    )


def _migrate_incomplete(code, exc, _work_dir):
    step = (
        "removing the single-release data"
        if exc.release is None
        else f"adding release {exc.release!r}"
    )
    cause = exc.__cause__
    why = f" ({type(cause).__name__})" if cause is not None else ""
    done = ", ".join(exc.held) or "none"
    return _card(
        code,
        f"The migrate stopped while {step}{why}. Releases added so far: {done}.",
        f"Finish it (it picks up where it stopped): run {SAME_MIGRATE} again. Or go back to "
        f"the single-release install: {MIGRATE_UNDO}",
    )


def _unfinished_add(code, exc, _work_dir):
    return _card(
        code,
        f"An earlier add of {exc.release!r} stopped part way and left part of its data in your "
        "stores, so nothing else can be added until it is finished.",
        f"Add it again to finish it: embeddington releases add {exc.release}",
        f"embeddington releases add {exc.release}",
    )


def _not_offered(code, exc, _work_dir):
    return _card(
        code,
        f"The release index doesn't offer a release called {exc.release!r}.",
        "See the releases on offer: embeddington releases list",
        "embeddington releases list",
    )


def _not_held(code, exc, _work_dir):
    return _card(
        code,
        f"This install doesn't hold a release called {exc.release!r}.",
        "See the releases it holds: embeddington releases list",
        "embeddington releases list",
    )


def _last_release(code, exc, _work_dir):
    return _card(
        code,
        f"{exc.release!r} is the only release this install holds, so dropping it would leave "
        "nothing to search. Nothing was changed.",
        f"Add another release first (embeddington releases add <name>), then drop {exc.release}.",
    )


def _check_failed(code, exc, _work_dir):
    return _card(
        code,
        f"Release {exc.release!r} failed a check: {exc.detail}.",
        "Run the same command again. If it fails the same way, " + BUNDLE_FIX,
        rerun=True,
    )


def _legacy(code, _exc, _work_dir):
    return _card(
        code,
        "This install holds the single-release corpus, so releases can't be added, dropped or "
        "chosen beside it. Nothing was changed.",
        "Move it to per-release feeds first: embeddington releases migrate (it shows what it "
        "will do before it changes anything)",
        "embeddington releases migrate",
    )


def _not_enough_disk(code, exc, work_dir):
    drive = windows_side.on_drive(exc.free)
    linux = f"the disk that holds {work_dir}" if work_dir else "the disk your state folder is on"
    return _card(
        code,
        f"This needs about {human_size(exc.needed)} of free disk for the download and staging, "
        f"and only {human_size(exc.free)} is free{drive}. Nothing was changed.",
        f"Free at least {human_size(max(exc.needed - exc.free, 0))}{drive or f' on {linux}'}, then "
        "run the same command again.",
        rerun=True,
    )


def _disk_full(code, exc, _work_dir):
    """The disk filled up while a file was written (Minor 2): free space, then run it again."""
    return _card(
        code,
        f"The disk filled up while writing {exc.what}, so it stopped before changing anything. "
        "Nothing was changed.",
        f"Free some space on the disk that holds {exc.folder}, then run the same command again.",
        rerun=True,
    )


def _state_damaged(code, exc, _work_dir):
    return _card(
        code,
        f"Your release state file is damaged, so nothing was changed: {exc}.",
        "Leave the file as it is: it records which releases your stores hold. " + BUNDLE_FIX,
        "embeddington bundle",
    )


def _busy(code, _exc, _work_dir):
    return _card(
        code,
        "Another embeddington change (an update, an add, a drop or a migrate) is running on "
        "this install, so this one didn't start. Nothing was changed.",
        "Wait for it to finish, then run the same command again.",
        rerun=True,
    )


def _migrate_refused(code, exc, _work_dir):
    return _card(
        code,
        f"The migrate can't run: {exc.detail}. Nothing was changed.",
        "See what this install holds: embeddington releases list",
        "embeddington releases list",
    )


def _undo_refused(code, exc, _work_dir):
    return _card(
        code,
        f"The migrate can't be undone: {exc.detail}. Nothing was changed.",
        "See what this install holds: embeddington releases list",
        "embeddington releases list",
    )


def _backup_failed(code, exc, _work_dir):
    return _card(
        code,
        f"The backup taken before the migrate didn't check out ({exc.detail}), so the migrate "
        "stopped. Nothing was changed, and the unfinished backup was removed.",
        "Make sure the disk your state folder is on has room for a copy of your stores, then "
        f"run {SAME_MIGRATE} again.",
    )


def _migrated(code, _exc, _work_dir):
    return _card(
        code,
        "This install holds per-release data, so the single-release updater won't touch it.",
        "Use embeddington update: it updates each release this install holds.",
        "embeddington update",
    )


def _checksum(code, _exc, _work_dir):
    return _card(
        code,
        "A downloaded file didn't match its checksum, so nothing from it was used.",
        "Run the same command again: it downloads the file afresh. If it repeats, " + BUNDLE_FIX,
        rerun=True,
    )


def _download(code, exc, _work_dir):
    if isinstance(getattr(exc, "reason", None), ssl.SSLCertVerificationError):
        return _card(
            code,
            "A download from the release feed was stopped: the certificate this network "
            "answers with isn't one Python trusts. Company networks that inspect secure "
            "traffic do this.",
            "Run the same command again on another network, such as a phone hotspot. Or, if you "
            "have a file with the public certificates and your company's, point SSL_CERT_FILE "
            "at it.",
            rerun=True,
        )
    return _card(
        code,
        f"A download from the release feed failed ({type(exc).__name__}).",
        "Check your internet connection, then run the same command again; downloads start afresh.",
        rerun=True,
    )


def _missing(code, _exc, _work_dir):
    return _card(
        code,
        "A file the release feed should have isn't there (HTTP 404).",
        "Run the same command again in a few minutes; if it repeats, " + BUNDLE_FIX,
        rerun=True,
    )


def _feed(code, exc, _work_dir):
    return _card(
        code,
        f"The release feed couldn't be used ({type(exc).__name__}: "
        f"{display.one_line(str(exc), limit=300)}).",
        "Run the same command again later; if it repeats, " + BUNDLE_FIX,
        rerun=True,
    )


def _stores(code, exc, _work_dir):
    return _card(
        code,
        f"A step that reads or writes your stores failed ({type(exc).__name__}: "
        f"{display.one_line(str(exc), limit=300)}).",
        "Run the same command again; if it repeats, " + BUNDLE_FIX,
        "embeddington bundle",
        rerun=True,
    )


def not_whole(troubles: Sequence[Trouble], code: str = "EMB-44") -> SetupError:
    """The one card of held releases whose data is gone or incomplete.

    Args:
        troubles: What is wrong with each, at least one.
        code: The card's code.

    Returns:
        The card. It says whether a repair helps: one downloads again what the feed still
        offers, and leaves a drop that stopped to the person who wanted the release gone.
    """
    said, fixes, commands = [], [], []
    mended = [t for t in troubles if t.repair_helps]
    gone = [t.release for t in mended if t.kind == "emptied"]
    if gone:
        said.append(
            f"The data of {', '.join(gone)} is gone from your stores: Qdrant, ArangoDB or both "
            "hold nothing of it."
        )
    said += [f"{t.release} is incomplete: {t.what}." for t in mended if t.kind != "emptied"]
    if mended:
        fixes.append(
            "Choose Repair, in the app or in the menu of `embeddington-setup`, or run "
            f"`{GET_IT_BACK}` in a terminal: it downloads what is missing again. The nightly "
            "update doesn't, because of the size."
        )
        commands.append(GET_IT_BACK)
    for t in troubles:
        if t.repair_helps:
            continue
        said.append(_lost(t))
        fixes.append(f"For {t.release}: {t.way_out}." if len(troubles) > 1 else _alone(t))
        commands += _COMMANDS.findall(t.way_out) if "NAME" not in t.way_out else [None, None]
    return SetupError(
        code,
        " ".join(said),
        " ".join(fixes),
        fix_command=commands[0] if len(commands) == 1 else None,
        repair=bool(mended),
    )


_COMMANDS = re.compile(r"\((embeddington [^)]+)\)")


def _lost(t: Trouble) -> str:
    """What is wrong with a release that a repair doesn't bring back."""
    if t.offered:
        return f"{t.release} is incomplete: {t.what}."
    start = (
        f"The data of {t.release} is gone from your stores"
        if t.kind == "emptied"
        else f"{t.release} is incomplete (its last {t.kind} didn't finish)"
    )
    return f"{start}, and it can't be downloaded again: the release feed no longer offers it."


def _alone(t: Trouble) -> str:
    """The fix of a card about one release that a repair doesn't bring back."""
    if not t.offered and t.only:
        return (
            "It is the only release this install holds, so add another release first: "
            "`embeddington releases list` shows what you can add, and `embeddington releases add "
            f"NAME` adds it. Then drop this one: embeddington releases drop {t.release}"
        )
    return f"{t.way_out[0].upper()}{t.way_out[1:]}."


def _emptied(code, exc, _work_dir):
    return not_whole([Trouble(exc.release, "emptied", exc.offered, exc.only)], code)


def _not_ready(code, exc, _work_dir):
    return SetupError(
        code,
        "Your stores couldn't be queried, so nothing was downloaded or changed for it "
        f"({display.one_line(str(exc), limit=300)}).",
        "Give the containers a few seconds to settle, then run the same command again; if it "
        "persists, check `docker compose logs` in consumer/.",
        rerun=True,
        repair=True,
    )


def _missing_from_feed(exc: BaseException) -> bool:
    """The fetcher's 404: a FileNotFoundError naming the URL it asked for."""
    return bool(exc.args) and str(exc.args[0]).startswith(("https://", "http://"))


# --- the one table ---


@dataclass(frozen=True)
class _Rule:
    """One row: which errors it covers, their code, and the card's words.

    Attributes:
        code: The card's code.
        build: ``(code, exc, work_dir) -> SetupError``.
        classes: Errors covered with their subclasses.
        names: Class names covered anywhere in an error's MRO: the engine's own errors from
            modules too heavy to import here (the store writers', restore_ops'). A name counts
            only on an ``EmbeddingtonError``: another library's class that happens to share
            the name is not the engine's.
        test: A live error must also pass it. An update records only the class and its
            module, so a recorded error is not tested (the updater's FileNotFoundError is the
            fetcher's 404).
    """

    code: str
    build: Callable[[str, Any, Path | None], SetupError]
    classes: tuple[type, ...] = ()
    names: frozenset[str] = frozenset()
    test: Callable[[BaseException], bool] | None = None

    def covers(self, cls: type) -> bool:
        if issubclass(cls, self.classes):
            return True
        mro = cls.__mro__
        return EmbeddingtonError in mro and any(c.__name__ in self.names for c in mro)


# Checked in order: a subclass comes before its base (UndoUnfinished before MigrateUnfinished,
# ReleaseStateError before the feed's ManifestError, SnapshotChecksumError before SnapshotError).
_RULES: tuple[_Rule, ...] = (
    _Rule("EMB-96", _undo_unfinished, (rel.UndoUnfinished,)),
    _Rule("EMB-96", _undo_incomplete, (rel.UndoIncomplete,)),
    _Rule("EMB-96", _migrate_unfinished, (rel.MigrateUnfinished,)),
    _Rule("EMB-96", _migrate_incomplete, (rel.MigrateIncomplete,)),
    _Rule("EMB-96", _unfinished_add, (rel.UnfinishedAdd,)),
    _Rule("EMB-44", _emptied, (rel.ReleaseEmptied,)),
    _Rule("EMB-44", _not_ready, (rel.StoreNotReady,)),
    _Rule("EMB-46", _not_offered, (rel.ReleaseNotOffered,)),
    _Rule("EMB-46", _not_held, (rel.ReleaseNotHeld,)),
    _Rule("EMB-47", _last_release, (rel.LastReleaseRefused,)),
    _Rule("EMB-48", _check_failed, (rel.ReleaseCheckFailed,)),
    _Rule("EMB-49", _legacy, (rel.LegacyInstall,)),
    _Rule("EMB-91", _not_enough_disk, (rel.NotEnoughDisk,)),
    _Rule("EMB-91", _disk_full, (rel.DiskFull,)),
    _Rule("EMB-92", _state_damaged, (rel.ReleaseStateError,)),
    _Rule("EMB-94", _busy, (rel.InstallBusy,)),
    _Rule("EMB-95", _migrate_refused, (rel.MigrateRefused,)),
    _Rule("EMB-95", _undo_refused, (rel.UndoRefused,)),
    _Rule("EMB-95", _backup_failed, (rel.BackupCheckFailed,)),
    _Rule("EMB-97", _migrated, (rel.MigratedInstall,)),
    _Rule("EMB-42", _checksum, (ChecksumError,), frozenset({"SnapshotChecksumError"})),
    # What the feed's fetcher (urllib) raises. Matched by type, never by name: the store
    # clients have their own errors named HTTPError and ConnectionError, and a store that is
    # down is not a failed download.
    _Rule(
        "EMB-41",
        _download,
        (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException),
    ),
    _Rule("EMB-41", _missing, (FileNotFoundError,), test=_missing_from_feed),
    _Rule("EMB-45", _feed, (ManifestError, SchemaVersionError, ChainGapError)),
    _Rule(
        "EMB-45",
        _stores,
        (RecordError,),
        frozenset({"StoreWriteError", "LexicalIndexError", "SnapshotError"}),
    ),
)
# Where a recorded class name is looked up, in order, to find the class it names.
_NAMESPACES = (rel, emb_errors, urllib.error, http.client, socket, builtins)
# The packages whose errors the table may match by name.
_OWN_PACKAGES = frozenset({"consumer", "embeddington"})


def _rule_for(exc: BaseException) -> _Rule | None:
    for rule in _RULES:
        if rule.covers(type(exc)) and (rule.test is None or rule.test(exc)):
            return rule
    return None


# With less than this left, a store that failed to write most likely had no room.
_ALMOST_FULL_BYTES = 5_000_000_000
# The packages of the store clients, whose own errors no rule covers.
_STORE_CLIENTS = ("qdrant_client.", "arango.")
_NO_SPACE = frozenset({errno.ENOSPC, errno.EDQUOT})


def _filled_up(exc: BaseException, rule: _Rule | None, work_dir: Path | None) -> SetupError | None:
    """EMB-91 when a write failed because the disk filled up, else None.

    "No space left" says so itself. A store whose container runtime's virtual disk can't grow
    says it in other ways: a 500 from the store, or an input/output error (#224). Those count
    only with the disk almost full.
    """
    if isinstance(exc, rel.StoreNotReady):  # a full disk is one reason for it
        exc = exc.cause
    code = exc.errno if isinstance(exc, OSError) else None
    store_failed = (
        code == errno.EIO
        or f"{type(exc).__module__}.".startswith(_STORE_CLIENTS)
        or (rule is not None and rule.build is _stores and not isinstance(exc, RecordError))
    )
    if work_dir is None or not (store_failed or code in _NO_SPACE):
        return None
    folder = Path(work_dir)
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    try:
        usage = windows_side.disk_usage(runner.run, platform=context.this_platform())
        free = usage(folder).free
    except OSError:
        return None
    drive = windows_side.on_drive(free)
    if free >= _ALMOST_FULL_BYTES and code not in _NO_SPACE:
        return None
    sure = "the disk filled up" if code in _NO_SPACE else "the disk most likely filled up"
    return _card(
        "EMB-91",
        f"A step that writes your data failed ({type(exc).__name__}): {sure}. "
        f"{human_size(free)} {'is free' + drive if drive else 'of disk is free'} now.",
        f"Free some space{drive or f' on the disk that holds {work_dir}'}, then run the same "
        "command again. If it repeats, " + BUNDLE_FIX[0].lower() + BUNDLE_FIX[1:],
        rerun=True,
    )


def release_error(exc: BaseException, *, work_dir: Path | None = None) -> SetupError:
    """Turn anything a release change raised into its card.

    A SetupError is returned unchanged. Otherwise the first row of the table that covers the
    error gives its code and words. A write that failed for want of disk is EMB-91
    (see `_filled_up`); any other error no row covers is EMB-99, which names only the
    exception's class (its message can carry secrets). A note the engine added to the exception
    (a drop's rollback says how it went) is kept at the end of the card's text.

    Args:
        exc: The exception.
        work_dir: Where downloads go, named by the disk cards.

    Returns:
        The card.
    """
    if isinstance(exc, SetupError):
        return exc
    rule = _rule_for(exc)
    err = _filled_up(exc, rule, work_dir)
    if err is None:
        err = rule.build(rule.code, exc, work_dir) if rule else cards.unexpected_error(exc)
    notes = " ".join(str(n) for n in getattr(exc, "__notes__", ()) if n)
    if notes:
        err = SetupError(
            err.code,
            f"{err.friendly} {notes}",
            err.fix,
            fix_command=err.fix_command,
            rerun=err.rerun,
            repair=err.repair,
        )
    return err


def outcome_code(error_class: str, module: str | None = None) -> str:
    """The code a release's recorded update failure is shown with, from its class and module.

    The update records the class name (``last_update.error_code``) and, unless it is a
    builtin, the class's module (``last_update.error_module``). The name is looked up in the
    engine's, the format's and the standard library's errors; with a module, only a class from
    that module counts. The same table as `release_error` then gives the code, so ``releases
    list`` and a live card agree (R71). A class found nowhere is matched against the table's
    names when it is one of the engine's own (its module is under ``consumer`` or
    ``embeddington``), else EMB-99 (R31). So a store client's ``ConnectionError`` is EMB-99,
    as its live card is, not a failed download. A record without a module (an older one) is
    read by its name alone, as before.

    Args:
        error_class: The recorded class name, for example ``"URLError"``.
        module: The recorded module, for example ``"urllib.error"``; None when the record has
            none (a builtin, or an older record).

    Returns:
        The code, for example ``"EMB-41"``.
    """
    cls = None
    for space in _NAMESPACES:
        found = getattr(space, error_class, None)
        if isinstance(found, type) and issubclass(found, BaseException):
            if module is None or found.__module__ == module:
                cls = found
            break
    ours = module is None or module.split(".", 1)[0] in _OWN_PACKAGES
    for rule in _RULES:
        if cls is not None and rule.covers(cls):
            return rule.code
        if cls is None and ours and error_class in rule.names:
            return rule.code
    return "EMB-99"


@contextlib.contextmanager
def as_cards(work_dir: Path | None = None):
    """Raise whatever the block raises as its card; ``hold.work_dir`` may be set inside."""
    hold = SimpleNamespace(work_dir=work_dir)
    try:
        yield hold
    except SetupError:
        raise
    except Exception as exc:  # noqa: BLE001 - every engine failure becomes a card
        raise release_error(exc, work_dir=hold.work_dir) from exc


# --- the migrate's own command ---


def force_baseline_refused() -> SetupError:
    """``--force-baseline`` on an install that holds releases: refused, naming what works (R86).

    The flag re-restores a single-release install's baseline; a releases install restores one
    release at a time, by dropping it and adding it again. Two installs can't take that route
    (NB3): the only release held can't be dropped (EMB-47), and a release the feed no longer
    offers can't be added back, so dropping it would remove its only copy.

    Returns:
        The EMB-97 card.
    """
    return _card(
        "EMB-97",
        "--force-baseline re-restores a single-release install, and this install holds "
        "per-release data, so nothing was done.",
        "To restore one release from a fresh download, drop it and add it again: "
        "embeddington releases drop <name>, then embeddington releases add <name> (a release "
        "whose add didn't finish needs only the add). On a one-release install, add another "
        "release first: the only release can't be dropped. A release the feed no longer "
        "offers can't be added again, so don't drop it. For an ordinary update, run the same "
        "command without --force-baseline.",
    )


def migrate_command(releases: str | None) -> str:
    """``embeddington releases migrate``, with ``--releases`` unless every release was chosen."""
    if releases is None or releases.strip() in ("", "all"):
        return "embeddington releases migrate"
    # As it was given: names with a space after each comma are fine, and are one word.
    return f"embeddington releases migrate --releases {shlex.quote(releases.strip())}"


def for_migrate(err: SetupError, releases: str | None) -> SetupError:
    """``err`` with the exact migrate command in place of "the same command that began it".

    Args:
        err: A card. One that doesn't say to run the migrate again is returned unchanged.
        releases: The ``--releases`` the migrate ran with (``"all"`` or names joined by commas).

    Returns:
        The card, naming ``embeddington releases migrate [--releases ...]`` as its command.
    """
    if SAME_MIGRATE not in err.fix:
        return err
    command = migrate_command(releases)
    return SetupError(
        err.code,
        err.friendly,
        err.fix.replace(SAME_MIGRATE, command),
        fix_command=command,
        evidence=err.evidence,
        repair=err.repair,
    )


# --- after a change: did it finish? ---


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


def failure_card(ctx, wiring, exc: BaseException, *, what: str, in_place) -> SetupError:
    """The card for a change that raised, told apart by whether the change itself finished.

    When the change is in place and the published search defaults are stale, publishing after
    it failed: EMB-93, whose command publishes them again. When it is in place and the defaults
    are current, a step after it failed: the failure's own card, saying the change finished.
    Otherwise the failure's own card.

    Args:
        ctx: The EngineContext.
        wiring: What the change ran with: its ``work_dir`` and ``index`` are read.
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
            rerun=card.rerun,
        )
    return card


def _upper(text: str) -> str:
    return text[:1].upper() + text[1:]


# A release name, as the index and the state accept one.
_NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


def is_release_name(name: str) -> bool:
    """Whether ``name`` could name a release (so a path like ``../x`` never reaches a file)."""
    return _NAME.fullmatch(name) is not None
