"""The guards of the tests that go through an uninstall: they refuse, and they remember.

Everything tried here would do no harm without the guard either: no such program, no such file,
or a file these tests made themselves.
"""

import gc
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from installer import cli, path_shim, runner
from tests.installer.uninstall_box import Box

NOWHERE = "/no/such/place/for-a-test"
PROFILE = f"mine\n{path_shim.PROFILE_MARKER}\n{path_shim.PROFILE_EXPORT}\n"


@pytest.fixture
def elsewhere(tmp_path_factory):
    """A shell profile in a folder that isn't the test's own, made before the guard is there."""
    file = tmp_path_factory.mktemp("elsewhere") / ".zshrc"
    file.write_text(PROFILE)
    return file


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


@pytest.mark.parametrize(
    "write",
    [
        lambda file: path_shim.remove_shim_and_profile_block(file.parent),
        lambda file: open(file, "a").close(),
        lambda file: open(file, mode="r+b").close(),
        lambda file: file.write_text("x"),
        lambda file: file.with_name("new").touch(),
        lambda file: os.close(os.open(file, os.O_WRONLY | os.O_TRUNC)),
        lambda file: os.truncate(file, 0),
        lambda file: tempfile.mkstemp(dir=file.parent),
        lambda file: shutil.copy2(file, file.with_name("new")),
        lambda file: file.with_name("new").mkdir(),
        lambda file: file.with_name("new").symlink_to(file),
        lambda file: os.link(file, file.with_name("new")),
        lambda file: file.chmod(0o600),
    ],
)
def test_a_write_outside_the_tests_own_folder_is_refused(elsewhere, nothing_real, write):
    before = elsewhere.stat().st_mode
    with pytest.raises(AssertionError, match="a test reached the real"):
        write(elsewhere)
    assert len(nothing_real) == 1
    nothing_real.clear()
    assert list(elsewhere.parent.iterdir()) == [elsewhere]
    assert elsewhere.read_text() == PROFILE and elsewhere.stat().st_mode == before


def test_what_harms_nothing_stays_possible(tmp_path, elsewhere, nothing_real):
    """Reading anywhere, writing in the test's own folder, and what Python keeps for itself."""
    assert open(elsewhere).read() == PROFILE
    os.close(os.open(elsewhere, os.O_RDONLY))
    open(os.devnull, "w").close()
    compiled = elsewhere.with_name("__pycache__")
    compiled.mkdir()
    (compiled / "module.pyc").write_bytes(b"")
    copy = shutil.copy2(elsewhere, tmp_path / "copy")
    copy.chmod(0o600)
    os.truncate(copy, 4)
    (tmp_path / "link").symlink_to(copy)
    assert (tmp_path / "link").read_text() == "mine"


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


@pytest.fixture
def left_by_another_test(tmp_path_factory):
    """A temporary folder nobody holds any more, that Python hasn't cleaned up yet."""
    gc.disable()
    holder = {"folder": tempfile.TemporaryDirectory(dir=tmp_path_factory.mktemp("another_test"))}
    holder["itself"] = holder  # a circle, as an app and its screens are: only `gc` frees it
    place = Path(holder["folder"].name)
    del holder
    yield place
    gc.enable()


@pytest.mark.filterwarnings("ignore::ResourceWarning")
def test_what_an_earlier_test_left_is_not_this_tests_doing(left_by_another_test, request):
    reached = request.getfixturevalue("nothing_real")
    gc.collect()
    assert reached == []
    assert not left_by_another_test.exists()
