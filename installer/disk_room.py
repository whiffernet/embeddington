"""How much free disk an install is asked for.

On a Mac the container runtime runs in a virtual machine whose disk is one growing file on
the Mac's own disk: images, the search model, the stores and everything written on the way
all land there, and what is freed inside isn't given back by itself. So a first install
needs far more room than its data does. Measured on Apple silicon with Colima and one
release (#224): from nothing, it took 30 GB at its fullest (35 GB free down to 5); and with
the runtime already set up, 14 GB free wasn't enough. So under 15 GB it can't work, and from
there the add checks again, before it loads anything (`consumer.releases.add.disk_needed`).

Elsewhere the runtime keeps its data where the doctor can measure it (its ``store disk``
row), often on another disk than the home folder, so the home folder's limits stay low. An
install that already holds data keeps them too: an update must never be held up by what a
first install needs.
"""

import sys
from dataclasses import dataclass

from consumer import state_paths


@dataclass(frozen=True)
class DiskLimits:
    """Free space in GB (2**30 bytes).

    Attributes:
        refuse_gb: With less than this, an install doesn't start.
        want_gb: With less than this, it starts with a warning.
        can_take_gb: What an install was measured to take, when that was measured.
    """

    refuse_gb: int
    want_gb: int
    can_take_gb: int | None = None


USUAL = DiskLimits(refuse_gb=3, want_gb=12)
FIRST_ON_A_MAC = DiskLimits(refuse_gb=15, want_gb=35, can_take_gb=30)


def this_platform() -> str:
    """``darwin`` on a Mac; any other name means the usual limits."""
    return sys.platform


def limits(platform: str, *, holds_data: bool) -> DiskLimits:
    """The limits for an install on ``platform``.

    Args:
        platform: ``darwin``, ``linux`` or ``wsl2``.
        holds_data: Whether this install already holds data (see `holds_data`).

    Returns:
        The limits.
    """
    return FIRST_ON_A_MAC if platform == "darwin" and not holds_data else USUAL


def holds_data(env=None, home=None) -> bool:
    """Whether this install finished loading data before. Reads only the state folder.

    A state file that can't be read counts as yes: it has its own error, and a disk limit
    meant for first installs shouldn't come before it.

    Args:
        env: Environment mapping (default: the process's).
        home: Home folder (default: the user's).

    Returns:
        True with a single-release cursor or at least one held release.
    """
    # Imported on use, as in installer.state: it brings in the release engine.
    from consumer.releases import state as release_state
    from consumer.releases.errors import ReleaseStateError

    if state_paths.default_cursor_path(env, home).exists():
        return True
    try:
        loaded = release_state.load(state_paths.resolve_state_dir(env, home))
    except (ReleaseStateError, OSError):
        return True
    return bool(loaded is not None and loaded.held)
