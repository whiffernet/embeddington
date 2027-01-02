"""Install-folder checks: is this a good place to put embeddington?

Everything is read through injected callables, so the checks run against a fake
filesystem in tests and never create, write or delete anything.
"""

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from installer import disk_room, windows_side

GB = 2**30
MAX_PLAIN_PARTS = 8

_MAC_PROTECTED = ("Documents", "Desktop", "Downloads", "Library/Mobile Documents")
MAC_PRIVATE = "a folder macOS keeps private (Documents, Desktop, Downloads, iCloud Drive)"
_CLOUD = ("Library/CloudStorage",)
_CLOUD_NAMES = ("onedrive", "dropbox")


@dataclass(frozen=True)
class PathCheck:
    """The result of one install-folder check.

    Attributes:
        name: Stable name of the check, such as ``disk`` or ``writable``.
        level: ``ok``, ``warn`` or ``refuse``.
        message: One plain sentence for a person.
        suggestion: A folder that would do instead, when the message names one.
    """

    name: str
    level: str
    message: str
    suggestion: str | None = None


def is_embeddington_clone(path, *, exists=Path.exists):
    """True when ``path`` looks like an embeddington clone.

    A clone has ``install.sh``, ``installer/`` and ``consumer/``, plus a ``.git`` that is
    either a directory or (in a worktree) a file.

    Args:
        path: The folder to look at.
        exists: Existence check (injected in tests).

    Returns:
        Whether all four markers are present.
    """
    root = Path(path)
    return all(exists(root / name) for name in ("install.sh", "installer", "consumer", ".git"))


def _under(path, base, *, fold=False):
    """True when ``path`` is ``base`` or inside it (parts compared casefolded when ``fold``)."""
    mine, theirs = Path(path).parts, Path(base).parts
    if fold:
        mine, theirs = tuple(p.casefold() for p in mine), tuple(p.casefold() for p in theirs)
    return mine[: len(theirs)] == theirs


def _expand(text, home, cwd):
    """Expand a leading ``~`` or ``~/`` only, anchor a relative path to ``cwd``, normalize.

    ``..`` segments are folded away, so ``~/x/../Documents`` is checked as
    ``~/Documents`` even when ``x`` doesn't exist.
    """
    if text == "~":
        target = home
    elif text.startswith("~/"):
        target = home / text[2:]
    else:
        target = Path(text)
    target = target if target.is_absolute() else Path(cwd()) / target
    return Path(os.path.normpath(target))


def same_folder(path, other, *, home, platform, realpath=os.path.realpath, cwd=Path.cwd):
    """True when ``path``, as typed, names the folder ``other``. Changes nothing.

    Args:
        path: The folder as typed (a leading ``~`` is expanded against ``home``; a relative
            path is anchored to ``cwd``; ``..`` segments are folded).
        other: The folder to compare with.
        home: The user's home directory.
        platform: ``darwin``, ``linux`` or ``wsl2``; macOS compares without case.
        realpath: ``os.path.realpath``-compatible, so a symlink and its target match.
        cwd: Current-directory callable.

    Returns:
        Whether both resolve to the same folder.
    """
    mine = str(realpath(_expand(str(path), Path(home), cwd)))
    theirs = str(realpath(Path(os.path.normpath(other))))
    if platform == "darwin":
        return mine.casefold() == theirs.casefold()
    return mine == theirs


def nearest_existing(path, exists=Path.exists):
    """The nearest folder at or above ``path`` that is there.

    Args:
        path: A full path.
        exists: Path existence check.

    Returns:
        The Path.
    """
    while not exists(path) and path != path.parent:
        path = path.parent
    return path


def _places(path, home, exists, realpath, cwd):
    """``path`` in full, the same with its symlinks followed, and ``home`` both ways."""
    target = _expand(str(path), home, cwd)
    near = nearest_existing(target, exists)
    resolved = Path(realpath(near)) / target.relative_to(near)
    return target, resolved, [home, Path(realpath(home))]


def protected_folder(
    path, *, home, platform, exists=Path.exists, realpath=os.path.realpath, cwd=Path.cwd
):
    """Where ``path`` lies in a folder macOS keeps from background jobs. Changes nothing.

    Args:
        path: The folder as typed.
        home: The user's home directory.
        platform: ``darwin``, ``linux`` or ``wsl2``.
        exists: Path existence check.
        realpath: ``os.path.realpath``-compatible, so a symlink into such a folder is seen.
        cwd: Current-directory callable, used to anchor a relative path.

    Returns:
        The path in full, or where its symlinks lead when only that is inside; None when
        neither is, and everywhere but on a Mac.
    """
    if platform != "darwin":
        return None
    target, resolved, homes = _places(path, Path(home), exists, realpath, cwd)
    bases = [h / p for h in homes for p in _MAC_PROTECTED]
    for place in (target, resolved):
        if any(_under(place, base, fold=True) for base in bases):
            return place
    return None


def _emptiness(target, exists, is_dir, listdir):
    """The ``empty`` check: a file, an unreadable folder or a non-clone with files refuses."""
    if not exists(target):
        return PathCheck("empty", "ok", "The folder doesn't exist yet.")
    if not is_dir(target):
        return PathCheck("empty", "refuse", f"{target} is a file, not a folder.")
    try:
        entries = listdir(target)
    except OSError:
        return PathCheck("empty", "refuse", f"I can't read the folder {target}.")
    if not entries:
        return PathCheck("empty", "ok", "The folder is empty.")
    if is_embeddington_clone(target, exists=exists):
        return PathCheck("empty", "ok", "This is already an embeddington folder.")
    inside = target / "embeddington"
    return PathCheck(
        "empty",
        "refuse",
        f"{target} already has other files in it. Use {inside} instead.",
        str(inside),
    )


def check_install_dir(
    path,
    *,
    home,
    platform,
    exists=Path.exists,
    is_dir=Path.is_dir,
    listdir=os.listdir,
    access=os.access,
    disk_usage=shutil.disk_usage,
    realpath=os.path.realpath,
    cwd=Path.cwd,
    holds_data=False,
):
    """Check a folder as a place to install embeddington. Changes nothing.

    Args:
        path: The proposed folder (a leading ``~`` is expanded against ``home``; a
            relative path is anchored to ``cwd``).
        home: The user's home directory.
        platform: ``darwin``, ``linux`` or ``wsl2``.
        exists: Path existence check.
        is_dir: Directory check.
        listdir: Directory listing.
        access: ``os.access``-compatible check; called as ``access(path, os.W_OK)``.
        disk_usage: ``shutil.disk_usage``-compatible callable. In WSL2 it is
            `windows_side.disk_usage`, which counts the Windows drive too.
        realpath: ``os.path.realpath``-compatible; the nearest existing ancestor is resolved
            so a symlink into a protected or synced folder is seen.
        cwd: Current-directory callable, used to anchor a relative path.
        holds_data: Whether this install already holds data (`disk_room.holds_data`); a first
            install on a Mac needs more free disk.

    Returns:
        A list of PathCheck: a warning or refusal for each problem, a ``depth`` note for a
        very long path, and ``ok`` rows for the checks that passed.
    """
    target, resolved, homes = _places(path, Path(home), exists, realpath, cwd)
    fold = platform == "darwin"
    checks = []

    def where(place):
        return f"{target}" if place == target else f"{place} (where {target} points)"

    def hit(bases, names):
        """The first of target/resolved that lies in one of ``bases``, else None."""
        for place in dict.fromkeys([target, resolved]):
            # Sliced, not relative_to: on macOS "/users/pat/x" is under "/Users/pat".
            rel = [place.parts[len(h.parts) :] for h in homes if _under(place, h, fold=fold)]
            rel = rel or [place.parts]
            if any(_under(place, b, fold=fold) for b in bases) or any(
                part.casefold().startswith(names) for parts in rel for part in parts
            ):
                return place
        return None

    place = protected_folder(
        path, home=home, platform=platform, exists=exists, realpath=realpath, cwd=cwd
    )
    if place:
        checks.append(
            PathCheck(
                "protected-folder",
                "warn",
                f"{where(place)} is in {MAC_PRIVATE}, so background updates can't read it. "
                "A folder like ~/embeddington works better.",
            )
        )
    place = hit([h / p for h in homes for p in _CLOUD], _CLOUD_NAMES)
    if place:
        checks.append(
            PathCheck(
                "cloud-synced",
                "warn",
                f"{where(place)} is synced to the cloud. Syncing can slow the data folders "
                "down or conflict with them; a plain local folder is safer.",
            )
        )

    anchor = nearest_existing(target, exists)
    if access(anchor, os.W_OK):
        checks.append(PathCheck("writable", "ok", "You can write here."))
    else:
        checks.append(PathCheck("writable", "refuse", f"You can't write to {anchor}."))

    checks.append(_emptiness(target, exists, is_dir, listdir))

    usage = disk_usage(anchor)
    free = usage.free
    room = disk_room.limits(platform, holds_data=holds_data)
    shown = f"{free // GB} GB free{windows_side.on_drive(usage)}"
    takes = f"a first install can take {room.can_take_gb} GB, so " if room.can_take_gb else ""
    if free < room.refuse_gb * GB:
        checks.append(
            PathCheck(
                "disk", "refuse", f"Only {shown}; embeddington needs at least {room.refuse_gb} GB."
            )
        )
    elif free < room.want_gb * GB:
        checks.append(
            PathCheck(
                "disk", "warn", f"Only {shown}; {takes}{room.want_gb} GB or more is comfortable."
            )
        )
    else:
        checks.append(PathCheck("disk", "ok", shown))

    if len(target.parts) - (1 if target.anchor else 0) > MAX_PLAIN_PARTS:
        checks.append(
            PathCheck("depth", "ok", "This path is quite long; a shorter one is easier to type.")
        )
    return checks
