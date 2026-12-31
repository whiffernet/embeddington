"""Tests for the one install lock every writer holds."""

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from consumer.releases import errors
from consumer.releases.lock import install_lock, install_lock_path, install_lock_taken

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_lock_path_is_top_level_in_the_state_dir(tmp_path):
    assert install_lock_path(tmp_path) == tmp_path / "install.lock"


def test_lock_is_exclusive_across_processes(tmp_path):
    from tests.releases import fixtures as fx

    with fx.lock_held_by_another_process(tmp_path) as child:
        started = time.monotonic()
        with pytest.raises(errors.InstallBusy) as raised:
            with install_lock(tmp_path):
                pytest.fail("the lock was granted while a child held it")
        assert time.monotonic() - started < 1.0
        message = str(raised.value)
        assert "another embeddington change is running on this install" in message
        assert str(tmp_path) not in message
        child.stdin.close()
        assert child.wait(timeout=10) == 0
    with install_lock(tmp_path):  # free again once the holder is gone
        pass


def test_lock_is_reentrant_in_one_process(tmp_path):
    with install_lock(tmp_path):
        with install_lock(tmp_path):
            with install_lock(tmp_path / "sub" / ".."):  # same resolved path
                pass
        # still held after an inner exit: a second process would be refused
        assert _held_elsewhere(tmp_path)
    assert not _held_elsewhere(tmp_path)


def _held_elsewhere(state_dir):
    """True when a fresh process cannot take the lock."""
    code = (
        "import sys\nfrom pathlib import Path\n"
        "from consumer.releases.lock import install_lock\n"
        "from consumer.releases.errors import InstallBusy\n"
        "try:\n"
        "    with install_lock(Path(sys.argv[1])): pass\n"
        "except InstallBusy:\n"
        "    sys.exit(7)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, str(state_dir)],
        env=dict(os.environ, PYTHONPATH=str(REPO_ROOT)),
        cwd=REPO_ROOT,
        timeout=30,
    )
    return done.returncode == 7


def test_lock_released_on_exception(tmp_path):
    with pytest.raises(RuntimeError):
        with install_lock(tmp_path):
            raise RuntimeError("boom")
    assert not _held_elsewhere(tmp_path)
    with install_lock(tmp_path):
        pass


def test_lock_file_mode_is_0600(tmp_path):
    state_dir = tmp_path / "fresh" / "state"  # parent is created
    with install_lock(state_dir):
        pass
    assert stat.S_IMODE(install_lock_path(state_dir).stat().st_mode) == 0o600


def test_lock_file_with_looser_mode_is_tightened(tmp_path):
    path = install_lock_path(tmp_path)
    path.write_text("")
    path.chmod(0o644)
    with install_lock(tmp_path):
        pass
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.exists()  # left in place after release


def test_whether_another_process_holds_it_can_be_told_without_taking_it(tmp_path):
    from tests.releases import fixtures as fx

    assert not install_lock_taken(tmp_path / "never-installed")
    assert not install_lock_taken(tmp_path)
    assert list(tmp_path.iterdir()) == []
    with fx.lock_held_by_another_process(tmp_path):
        assert install_lock_taken(tmp_path)
    assert not install_lock_taken(tmp_path)
    with install_lock(tmp_path):
        assert not install_lock_taken(tmp_path)  # this process isn't in its own way


def test_a_lock_that_cannot_be_looked_at_is_not_a_free_one(tmp_path):
    install_lock_path(tmp_path).symlink_to(install_lock_path(tmp_path))
    with pytest.raises(OSError):
        install_lock_taken(tmp_path)
