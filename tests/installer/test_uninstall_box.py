"""The guards of the tests that go through an uninstall: they refuse, and they remember.

Everything tried here would do nothing without the guard either: no such program, no such file.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from installer import cli, runner
from tests.installer.uninstall_box import Box

NOWHERE = "/no/such/place/for-a-test"


@pytest.mark.parametrize(
    "reach",
    [
        lambda: subprocess.run([NOWHERE]),
        lambda: runner.run([NOWHERE]),
        lambda: os.execv(NOWHERE, [NOWHERE]),
        lambda: shutil.rmtree(NOWHERE),
        lambda: Path(NOWHERE).unlink(),
        lambda: Path(NOWHERE).rmdir(),
        lambda: os.remove(NOWHERE),
        lambda: os.replace(NOWHERE, NOWHERE),
        lambda: cli._production_deps(None, None),
    ],
)
def test_what_would_be_real_is_refused_and_remembered(nothing_real, reach):
    with pytest.raises(AssertionError, match="a test reached the real"):
        reach()
    assert len(nothing_real) == 1
    nothing_real.clear()  # or the fixture fails this test, as it should any other


def test_files_in_the_tests_own_folder_can_go(tmp_path, nothing_real):
    (tmp_path / "file").write_text("x")
    (tmp_path / "file").unlink()
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder").rmdir()
    assert not list(tmp_path.iterdir())


def test_the_made_up_machine_fails_on_a_command_it_wasnt_told_about(tmp_path):
    box = Box(tmp_path / "box")
    with pytest.raises(AssertionError, match="docker compose down"):
        box.run(["docker", "compose", "down"])
    assert box.run.strangers == ["docker compose down"]
