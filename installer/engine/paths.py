"""Install-folder checks: is this a good place to put embeddington?

Everything is read through injected callables, so the checks run against a fake
filesystem in tests and never create, write or delete anything.
"""

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

GB = 2**30
REFUSE_FREE_GB = 3
WARN_FREE_GB = 12
MAX_PLAIN_PARTS = 8

_MAC_PROTECTED = ("Documents", "Desktop", "Downloads", "Library/Mobile Documents")
_CLOUD = ("Library/CloudStorage",)
_CLOUD_NAMES = ("onedrive", "dropbox")


@dataclass(frozen=True)
class PathCheck:
    """The result of one install-folder check.

    Attributes:
        name: Stable name of the check, such as ``disk`` or ``writable``.
        level: ``ok``, ``warn`` or ``refuse``.
        message: One plain sentence for a person.
    """

    name: str
    level: str
    message: str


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


def _under(path, base):
    return path == base or base in path.parents


def _nearest_existing(path, exists):
    while not exists(path) and path != path.parent:
        path = path.parent
    return path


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
):
    """Check a folder as a place to install embeddington. Changes nothing.

    Args:
        path: The proposed folder (``~`` is expanded against ``home``).
        home: The user's home directory.
        platform: ``darwin``, ``linux`` or ``wsl2``.
        exists: Path existence check.
        is_dir: Directory check.
        listdir: Directory listing.
        access: ``os.access``-compatible check; called as ``access(path, os.W_OK)``.
        disk_usage: ``shutil.disk_usage``-compatible callable.

    Returns:
        A list of PathCheck: a warning or refusal for each problem, a ``depth`` note for a
        very long path, and ``ok`` rows for the checks that passed.
    """
    home = Path(home)
    text = str(path)
    target = home / text[2:] if text.startswith("~/") else Path(text.replace("~", str(home), 1))
    checks = []

    protected = platform == "darwin" and any(_under(target, home / p) for p in _MAC_PROTECTED)
    if protected:
        checks.append(
            PathCheck(
                "protected-folder",
                "warn",
                "macOS keeps Documents, Desktop, Downloads and iCloud Drive private, so "
                "background updates can't read them. A folder like ~/embeddington works better.",
            )
        )
    relative = target.relative_to(home).parts if _under(target, home) else target.parts
    cloud = any(_under(target, home / p) for p in _CLOUD) or any(
        part.lower().startswith(_CLOUD_NAMES) for part in relative
    )
    if cloud:
        checks.append(
            PathCheck(
                "cloud-synced",
                "warn",
                "This folder is synced to the cloud. Syncing can slow the data folders down "
                "or conflict with them; a plain local folder is safer.",
            )
        )

    anchor = _nearest_existing(target, exists)
    if access(anchor, os.W_OK):
        checks.append(PathCheck("writable", "ok", "You can write here."))
    else:
        checks.append(PathCheck("writable", "refuse", f"You can't write to {anchor}."))

    if exists(target) and is_dir(target) and listdir(target):
        if is_embeddington_clone(target, exists=exists):
            checks.append(PathCheck("empty", "ok", "This is already an embeddington folder."))
        else:
            checks.append(
                PathCheck(
                    "empty",
                    "refuse",
                    f"{target} already has other files in it. "
                    f"Use {target / 'embeddington'} instead.",
                )
            )
    else:
        checks.append(PathCheck("empty", "ok", "The folder is empty or doesn't exist yet."))

    free = disk_usage(anchor).free
    shown = f"{free / GB:.0f} GB free"
    if free < REFUSE_FREE_GB * GB:
        checks.append(
            PathCheck("disk", "refuse", f"Only {shown}; embeddington needs at least 3 GB.")
        )
    elif free < WARN_FREE_GB * GB:
        checks.append(PathCheck("disk", "warn", f"Only {shown}; 12 GB or more is comfortable."))
    else:
        checks.append(PathCheck("disk", "ok", shown))

    if len(target.parts) - (1 if target.anchor else 0) > MAX_PLAIN_PARTS:
        checks.append(
            PathCheck("depth", "ok", "This path is quite long; a shorter one is easier to type.")
        )
    return checks
