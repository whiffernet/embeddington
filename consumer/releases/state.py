"""Per-install release state: which releases an install holds, and which one searches default to.

The state lives in ``<state>/releases/state.json``. A missing file means a single-release
(legacy) or not-yet-installed install. An unreadable file, bad JSON, an unknown schema or a
state that fails validation fails closed with ``ReleaseStateError`` (a ``ManifestError``): the
state is never guessed or silently reset.

``set_default`` and ``set_mode`` are the only edits made outside an add, a drop, an update or a
migrate; like those, each holds the install lock and refuses while a migrate or its undo is
unfinished.

``publish_search_defaults`` writes the small files the MCP reads (``current_release``,
``newest_release`` and ``releases/offered.json``).
"""

import errno
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from consumer.releases.errors import (
    MigrateUnfinished,
    ReleaseNotHeld,
    ReleaseStateError,
    UndoUnfinished,
)
from consumer.releases.index import ReleaseIndex
from consumer.releases.lock import install_lock
from embeddington.errors import ManifestError

_SCHEMA = 1
_MODES = frozenset({"follow-current", "pinned"})
_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_CURRENT = "current"


@dataclass
class HeldRelease:
    """One release this install holds.

    Attributes:
        name: Release name.
        mode: ``"follow-current"`` or ``"pinned"``.
        cursor: The release's feed cursor (head sha), or None before its first apply.
        last_update: ``{at, outcome, applied, error_code?, message?}`` of the last update.
    """

    name: str
    mode: str
    cursor: str | None = None
    last_update: dict | None = None


@dataclass
class ReleaseState:
    """The per-install release state.

    Attributes:
        schema: State file schema; only 1 is understood.
        default_release: ``"current"`` or the name of a held release.
        held: Held releases keyed by name.
        migrated_at: When the install was migrated to multi-release, if it was.
        migrate_backup: Where the pre-migrate backup lives, if one was taken.
        undo_started: When an undo of the migrate began, if one began and has not finished.
            The undo sets it before its first destructive step; deleting the state, its last
            step, clears it.
    """

    schema: int = _SCHEMA
    default_release: str = _CURRENT
    held: dict[str, HeldRelease] = field(default_factory=dict)
    migrated_at: str | None = None
    migrate_backup: str | None = None
    undo_started: str | None = None


def migrate_unfinished(state: ReleaseState | None) -> bool:
    """Whether ``state`` is that of a migrate that has not finished.

    A migrate saves a state naming its backup (``migrate_backup``) before it wipes anything, and
    sets ``migrated_at`` only once every chosen release is added. Until then the stores may
    still hold the single-release data, so nothing but the migrate (resumed) or its undo may
    change them.

    Args:
        state: The install's release state, or None when it has none.

    Returns:
        True when a backup is named and ``migrated_at`` is unset.
    """
    return state is not None and bool(state.migrate_backup) and state.migrated_at is None


def undo_unfinished(state: ReleaseState | None) -> bool:
    """Whether ``state`` is that of an undo of a migrate that began and has not finished."""
    return state is not None and state.undo_started is not None


def refuse_unfinished(state: ReleaseState | None, *, during_migrate: bool = False) -> None:
    """Refuse a change while an undo, or a migrate, of this install is unfinished.

    Args:
        state: The install's release state, or None when it has none.
        during_migrate: The change is one of the migrate's own adds, which an unfinished
            migrate allows (an unfinished undo allows nothing but itself).

    Raises:
        UndoUnfinished: An undo began and has not finished.
        MigrateUnfinished: A migrate began and has not finished.
    """
    if undo_unfinished(state):
        raise UndoUnfinished()
    if migrate_unfinished(state) and not during_migrate:
        raise MigrateUnfinished()


def state_path(state_dir: Path) -> Path:
    """Return ``<state>/releases/state.json``."""
    return Path(state_dir) / "releases" / "state.json"


def restoring_path(state_dir: Path, name: str) -> Path:
    """Return the marker path ``<state>/releases/<name>.restoring``.

    Raises:
        ManifestError: If ``name`` is not a valid release name (guards path traversal).
    """
    _check_name(name)
    return Path(state_dir) / "releases" / f"{name}.restoring"


def restoring_op(state_dir: Path, name: str) -> str | None:
    """Say what left ``name``'s restoring marker: ``"add"``, ``"drop"``, or None for no marker.

    A drop writes ``{"op": "drop", ...}`` before it removes anything. An add writes no ``op``,
    so a marker without ``"op": "drop"`` (an unreadable one too) is an add's: either way the
    release's data is incomplete until it is added again (or, after a drop, dropped again).
    Whichever began last says it: each writes its own marker over the other's
    (`write_restoring`).

    Args:
        state_dir: The install's state directory.
        name: The release.

    Returns:
        ``"drop"``, ``"add"``, or None when the release has no marker.

    Raises:
        ManifestError: If ``name`` is not a valid release name.
    """
    path = restoring_path(state_dir, name)
    if not path.exists():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "add"
    return "drop" if isinstance(doc, dict) and doc.get("op") == "drop" else "add"


def write_restoring(state_dir: Path, name: str, op: str, started_at: str) -> None:
    """Mark ``name``'s data as incomplete, or change what an earlier marker says left it so.

    The marker is replaced in one step: whatever stops this, the old marker or the new one is
    there, whole. An unreadable one would read as an add's, and an update that may download
    would then bring back a release that somebody was dropping.

    Args:
        state_dir: The install's state directory.
        name: The release.
        op: ``"add"`` or ``"drop"``: what is about to change its data.
        started_at: When that began, as an ISO string.

    Raises:
        ManifestError: If ``name`` is not a valid release name.
    """
    doc = {"op": "drop"} if op == "drop" else {}
    doc |= {"release": name, "started_at": started_at}
    _atomic_write(restoring_path(state_dir, name), json.dumps(doc) + "\n")


def partial_releases_not_held(state_dir: Path, state: ReleaseState | None) -> list[str]:
    """The releases ``state`` does not hold whose add left its restoring marker.

    Such a release can have partial data in the stores: an add of it stopped part way (or
    stopped during its download, with nothing stored yet). Adding it again removes whatever of
    it is stored first. A drop's marker (``restoring_op`` says ``"drop"``) on a release the
    state does not hold is never listed: a drop saves the state only after its checks found
    the release gone from both stores, so such a marker means only that the drop failed after
    that save, and nothing of the release is left (R67). A held release's marker is not listed
    either: the update reports that release itself (``needs-readd``, incomplete).

    Args:
        state_dir: The install's state directory.
        state: The install's release state, or None when it has none (nothing is held).

    Returns:
        The names, sorted; a marker whose name is not a valid release name is left out.
    """
    held = state.held if state is not None else {}
    return [
        name
        for name in restoring_releases(state_dir)
        if name not in held and restoring_op(state_dir, name) == "add"
    ]


def restoring_releases(state_dir: Path) -> list[str]:
    """The releases with a restoring marker, by name: adds or drops that did not finish.

    Args:
        state_dir: The install's state directory.

    Returns:
        The names, sorted; a marker whose name is not a valid release name is left out.
    """
    folder = Path(state_dir) / "releases"
    if not folder.is_dir():
        return []
    suffix = ".restoring"  # as restoring_path names a marker
    names = (p.name[: -len(suffix)] for p in folder.glob("*" + suffix) if p.is_file())
    return sorted(n for n in names if _NAME_RE.match(n))


def _check_name(name: object) -> None:
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ManifestError(f"release name {name!r} is not a valid release name")


def _validate(state: ReleaseState) -> None:
    """Fail closed on a state that would misdirect searches or updates."""
    if state.schema != _SCHEMA:
        raise ManifestError(f"release state schema {state.schema!r} is not supported")
    for key, held in state.held.items():
        _check_name(key)
        if held.name != key:
            raise ManifestError(f"held release {key!r} is recorded under the name {held.name!r}")
        if held.mode not in _MODES:
            raise ManifestError(
                f"held release {key!r}: mode {held.mode!r} is not one of {sorted(_MODES)}"
            )
    if state.default_release != _CURRENT and state.default_release not in state.held:
        raise ManifestError(f"default release {state.default_release!r} is not a held release")
    if state.undo_started is not None and not isinstance(state.undo_started, str):
        raise ManifestError("release state: undo_started must be a time or null")


def _atomic_write(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically and durably, mode 0600.

    The temporary file is synced to disk before it is renamed over ``path``, and the folder is
    synced after, so a crash leaves either the old file or the new one, never an empty one.
    The migrate and its undo rely on that: a state saved before a destructive step must still
    be there after a power loss.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _sync_folder(path.parent)


def _sync_folder(folder: Path) -> None:
    """fsync a folder so a rename in it is durable; a filesystem that cannot is left as is."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
            raise
    finally:
        os.close(fd)


def load(state_dir: Path) -> ReleaseState | None:
    """Read the release state.

    Args:
        state_dir: The install's state directory.

    Returns:
        The state, or None when no state file exists (legacy or not-yet-installed install).

    Raises:
        ReleaseStateError: If the file is unreadable, not valid JSON, has an unknown schema or
            fails validation. It is a ``ManifestError``.
    """
    path = state_path(state_dir)
    if not path.exists():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReleaseStateError(f"release state at {path} is unreadable: {exc}") from exc
    if not isinstance(doc, dict):
        raise ReleaseStateError(f"release state at {path} must be a JSON object")
    if doc.get("schema") != _SCHEMA or isinstance(doc.get("schema"), bool):
        raise ReleaseStateError(f"release state schema {doc.get('schema')!r} is not supported")
    raw_held = doc.get("held", {})
    if not isinstance(raw_held, dict):
        raise ReleaseStateError("release state: held must be an object")
    held: dict[str, HeldRelease] = {}
    for key, raw in raw_held.items():
        if not isinstance(raw, dict):
            raise ReleaseStateError(f"release state: held release {key!r} must be an object")
        try:
            held[key] = HeldRelease(
                name=raw["name"],
                mode=raw["mode"],
                cursor=raw.get("cursor"),
                last_update=raw.get("last_update"),
            )
        except KeyError as exc:
            raise ReleaseStateError(f"release state: held release {key!r} lacks {exc}") from exc
    state = ReleaseState(
        schema=doc["schema"],
        default_release=doc.get("default_release", _CURRENT),
        held=held,
        migrated_at=doc.get("migrated_at"),
        migrate_backup=doc.get("migrate_backup"),
        undo_started=doc.get("undo_started"),
    )
    try:
        _validate(state)
    except ManifestError as exc:
        raise ReleaseStateError(str(exc)) from exc
    return state


def save(state_dir: Path, state: ReleaseState) -> None:
    """Atomically write the release state (mode 0600, sorted keys).

    Raises:
        ManifestError: If the state is invalid, for example a named default that is not held.
    """
    _validate(state)
    _atomic_write(state_path(state_dir), json.dumps(asdict(state), indent=2, sort_keys=True) + "\n")


def set_default(state_dir: Path, name: str, *, index: ReleaseIndex) -> ReleaseState:
    """Make ``name`` the release searches default to, or ``"current"`` to follow the index.

    Holds the install lock, refuses while a migrate or its undo is unfinished, saves the state
    and publishes the search defaults.

    Args:
        state_dir: The install's state directory.
        name: A held release, or ``"current"``.
        index: The release index, for publishing the search defaults.

    Returns:
        The saved state.

    Raises:
        InstallBusy: Another change holds the install lock; nothing was read or written.
        MigrateUnfinished: A migrate (or, as ``UndoUnfinished``, its undo) is unfinished.
        ReleaseNotHeld: The install holds no such release, or has no release state.
        ManifestError: ``name`` is not a valid release name; ``ReleaseStateError`` when the
            state file is damaged.
    """
    with install_lock(state_dir):
        state = load(state_dir)
        refuse_unfinished(state)
        if name != _CURRENT:
            _check_name(name)
        if state is None or (name != _CURRENT and name not in state.held):
            raise ReleaseNotHeld(name)
        state.default_release = name
        save(state_dir, state)
        publish_search_defaults(state_dir, state, index)
        return state


def set_mode(state_dir: Path, name: str, mode: str) -> ReleaseState:
    """Set whether held release ``name`` follows the current release or stays pinned.

    Holds the install lock, refuses while a migrate or its undo is unfinished, and saves the
    state. The search defaults do not depend on a mode, so nothing is published.

    Args:
        state_dir: The install's state directory.
        name: A held release.
        mode: ``"follow-current"`` or ``"pinned"``.

    Returns:
        The saved state.

    Raises:
        InstallBusy: Another change holds the install lock; nothing was read or written.
        MigrateUnfinished: A migrate (or, as ``UndoUnfinished``, its undo) is unfinished.
        ValueError: ``mode`` is not a mode.
        ReleaseNotHeld: The install does not hold ``name``, or has no release state.
        ReleaseStateError: The state file is damaged.
    """
    with install_lock(state_dir):
        state = load(state_dir)
        refuse_unfinished(state)
        if mode not in _MODES:
            raise ValueError(f"mode {mode!r} is not one of {sorted(_MODES)}")
        if state is None or name not in state.held:
            raise ReleaseNotHeld(name)
        state.held[name].mode = mode
        save(state_dir, state)
        return state


def resolve_default(state: ReleaseState, index: ReleaseIndex) -> tuple[str, str | None]:
    """Work out which release searches default to.

    Args:
        state: The install's state.
        index: The current release index.

    Returns:
        ``(release, note)``. ``note`` explains a fallback or an unlisted release, else None.

    Raises:
        ManifestError: If the install holds no release at all.
    """
    if not state.held:
        raise ManifestError("this install holds no release")
    default = state.default_release
    if default != _CURRENT:
        if index.get(default) is None:
            return default, f"{default} is no longer offered; its data is kept"
        return default, None
    if index.current in state.held:
        return index.current, None
    for name in index.names():
        if name in state.held:
            return name, f"{index.current} is the newest release; this install does not hold it"
    name = sorted(state.held)[0]
    return name, f"no held release is offered any more; using {name}"


def publish_search_defaults(state_dir: Path, state: ReleaseState, index: ReleaseIndex) -> None:
    """Write the files the MCP and status read.

    Writes ``<state>/current_release`` (the resolved default, one line, the format the MCP
    already reads), ``<state>/newest_release`` (the index's current release, one line) and
    ``<state>/releases/offered.json`` (every offered release in index order, with whether
    this install holds it).

    Each file is written atomically, but the set is not. The files go in the order
    ``offered.json``, ``newest_release``, ``current_release`` so that a crash part way
    never leaves the default the MCP acts on beside a stale offered list.

    Raises:
        ManifestError: If the state is invalid or holds no release.
    """
    _validate(state)
    resolved, _ = resolve_default(state, index)
    root = Path(state_dir)
    offered = [
        {
            "name": e.name,
            "label": e.label,
            "status": e.status,
            "frozen_on": e.frozen_on,
            "held": e.name in state.held,
        }
        for e in index.releases
    ]
    _atomic_write(root / "releases" / "offered.json", json.dumps(offered, indent=2) + "\n")
    _atomic_write(root / "newest_release", index.current + "\n")
    _atomic_write(root / "current_release", resolved + "\n")
