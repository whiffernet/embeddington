"""The one lock every writer to an install holds.

The nightly update, the release verbs and the legacy updater all change the same stores and
state files. ``install_lock`` serialises them with an exclusive, non-blocking ``flock`` on
``<state_dir>/install.lock``. A second writer is refused at once with ``InstallBusy``; nothing
here waits or retries, so the caller decides what to do next.

The lock is re-entrant within a process: a nested ``install_lock`` for the same directory
succeeds without locking again, and only the outermost exit unlocks. The kernel drops a flock
when its process dies, so there is no stale lock to clean up. The lock file is left in place
after release, because deleting it races with another process opening it.
"""

from __future__ import annotations

import fcntl
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from consumer.releases.errors import InstallBusy

_LOCK_NAME = "install.lock"

# resolved lock path -> [fd, depth]; guarded by _guard.
_held: dict[Path, list[int]] = {}
_guard = threading.Lock()


def install_lock_path(state_dir: Path) -> Path:
    """Return where an install's lock file lives.

    Args:
        state_dir: The install's state directory.

    Returns:
        ``<state_dir>/install.lock``, at the top level so a legacy install shares it.
    """
    return Path(state_dir) / _LOCK_NAME


def install_lock_taken(state_dir: Path, *, here: bool = False) -> bool:
    """Say whether another process is changing the install right now.

    Looking takes the lock for an instant, so ask only before something a person started, or
    when there is a sign that a change is running or has stopped.

    Args:
        state_dir: The install's state directory. Nothing is created in it.
        here: Count a change that this process is making too.

    Returns:
        True while another process holds the lock; False when none does, or this one (unless
        ``here``).

    Raises:
        OSError: When that can't be told: the lock file is there and can't be looked at.
    """
    path = install_lock_path(state_dir)
    try:
        fd = os.open(path, os.O_RDONLY)
    except (FileNotFoundError, NotADirectoryError):
        return False  # nothing ever took it
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        with _guard:
            return here or path.resolve() not in _held
    finally:
        os.close(fd)
    return False


@contextmanager
def install_lock(state_dir: Path) -> Iterator[None]:
    """Hold the install's exclusive lock for the duration of the block.

    Args:
        state_dir: The install's state directory; created if missing.

    Yields:
        Nothing; the lock is held until the block exits, normally or by exception.

    Raises:
        InstallBusy: Another process holds the lock. Raised at once, never after a wait.
    """
    path = install_lock_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = path.resolve()
    with _guard:
        slot = _held.get(key)
        if slot is not None:
            slot[1] += 1
        else:
            fd = os.open(key, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                os.fchmod(fd, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise InstallBusy() from None
            except BaseException:
                os.close(fd)
                raise
            _held[key] = [fd, 1]
    try:
        yield
    finally:
        with _guard:
            slot = _held[key]
            slot[1] -= 1
            if slot[1] == 0:
                del _held[key]
                try:
                    fcntl.flock(slot[0], fcntl.LOCK_UN)
                finally:
                    os.close(slot[0])
