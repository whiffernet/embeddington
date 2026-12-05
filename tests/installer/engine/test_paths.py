"""check_install_dir: one case per rule, with the filesystem injected."""

from collections import namedtuple
from pathlib import Path

from installer.engine import paths

HOME = Path("/Users/pat")
GB = 2**30
Usage = namedtuple("Usage", "total used free")


def _check(
    path,
    *,
    platform="darwin",
    existing=(),
    contents=None,
    writable=True,
    free_gb=100,
    clone=False,
):
    """Run check_install_dir on a fake filesystem; returns {name: PathCheck}."""
    existing = {Path(p) for p in existing}
    contents = {Path(k): v for k, v in (contents or {}).items()}
    markers = {"install.sh", "installer", "consumer", ".git"} if clone else set()

    def exists(p):
        p = Path(p)
        return p in existing or p in contents or (p.name in markers and p.parent == Path(path))

    result = paths.check_install_dir(
        path,
        home=HOME,
        platform=platform,
        exists=exists,
        is_dir=lambda p: Path(p) in existing or Path(p) in contents,
        listdir=lambda p: contents.get(Path(p), []),
        access=lambda _p, _mode: writable,
        disk_usage=lambda _p: Usage(500 * GB, 0, free_gb * GB),
    )
    return {c.name: c for c in result}


def test_check_install_dir_fine_folder_is_ok():
    got = _check(HOME / "embeddington", existing=[HOME])
    assert {c.level for c in got.values()} == {"ok"}


def test_check_install_dir_warns_for_macos_documents_desktop_downloads_icloud():
    for rel in ("Documents/embeddington", "Desktop/x", "Downloads/x", "Library/Mobile Documents/x"):
        got = _check(HOME / rel, existing=[HOME])
        assert got["protected-folder"].level == "warn", rel
        assert "background" in got["protected-folder"].message


def test_check_install_dir_documents_is_fine_off_macos():
    got = _check(HOME / "Documents/embeddington", platform="linux", existing=[HOME])
    assert "protected-folder" not in got


def test_check_install_dir_warns_for_cloud_synced_folders():
    for rel in ("Library/CloudStorage/GoogleDrive/x", "OneDrive/x", "Dropbox/x"):
        got = _check(HOME / rel, existing=[HOME])
        assert got["cloud-synced"].level == "warn", rel


def test_check_install_dir_refuses_when_not_writable():
    got = _check(HOME / "embeddington", existing=[HOME], writable=False)
    assert got["writable"].level == "refuse"


def test_check_install_dir_refuses_non_empty_non_clone_and_offers_subfolder():
    target = HOME / "stuff"
    got = _check(target, contents={target: ["photo.jpg"]}, existing=[HOME])
    assert got["empty"].level == "refuse"
    assert str(target / "embeddington") in got["empty"].message


def test_check_install_dir_accepts_non_empty_clone():
    target = HOME / "embeddington"
    got = _check(target, contents={target: ["install.sh"]}, existing=[HOME], clone=True)
    assert "empty" not in got or got["empty"].level == "ok"


def test_check_install_dir_accepts_empty_existing_folder():
    target = HOME / "embeddington"
    got = _check(target, contents={target: []}, existing=[HOME])
    assert got["empty"].level == "ok"


def test_check_install_dir_refuses_under_3_gb_free():
    got = _check(HOME / "e", existing=[HOME], free_gb=2)
    assert got["disk"].level == "refuse"


def test_check_install_dir_warns_under_12_gb_free():
    got = _check(HOME / "e", existing=[HOME], free_gb=11)
    assert got["disk"].level == "warn"
    assert _check(HOME / "e", existing=[HOME], free_gb=12)["disk"].level == "ok"


def test_check_install_dir_notes_more_than_8_parts():
    deep = HOME / "a/b/c/d/e/f/g/embeddington"
    got = _check(deep, existing=[HOME])
    assert got["depth"].level == "ok"
    assert "long" in got["depth"].message
    assert "depth" not in _check(HOME / "embeddington", existing=[HOME])


def test_check_install_dir_expands_tilde_and_measures_nearest_existing_parent():
    seen = []
    paths.check_install_dir(
        "~/a/b",
        home=HOME,
        platform="linux",
        exists=lambda p: Path(p) == HOME,
        is_dir=lambda p: Path(p) == HOME,
        listdir=lambda _p: [],
        access=lambda p, _m: seen.append(("access", Path(p))) or True,
        disk_usage=lambda p: seen.append(("du", Path(p))) or Usage(1, 0, 100 * GB),
    )
    assert ("du", HOME) in seen and ("access", HOME) in seen


def test_is_embeddington_clone_needs_markers(tmp_path):
    assert not paths.is_embeddington_clone(tmp_path)
    (tmp_path / "install.sh").write_text("")
    (tmp_path / "installer").mkdir()
    (tmp_path / "consumer").mkdir()
    assert not paths.is_embeddington_clone(tmp_path)  # no .git yet
    (tmp_path / ".git").write_text("gitdir: elsewhere")  # a worktree's .git is a file
    assert paths.is_embeddington_clone(tmp_path)
    (tmp_path / ".git").unlink()
    (tmp_path / ".git").mkdir()
    assert paths.is_embeddington_clone(tmp_path)
