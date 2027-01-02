"""check_install_dir: one case per rule, with the filesystem injected."""

from collections import namedtuple
from pathlib import Path

from installer import windows_side
from installer.engine import paths

HOME = Path("/Users/pat")
GB = 2**30
Usage = namedtuple("Usage", "total used free")


def _listdir(p, contents, unreadable):
    if p in {Path(u) for u in unreadable}:
        raise PermissionError(13, "denied")
    return contents.get(p, [])


def _check(
    path,
    *,
    platform="darwin",
    existing=(),
    contents=None,
    writable=True,
    free_gb=100,
    clone=False,
    realpath=None,
    cwd="/work",
    files=(),
    unreadable=(),
    holds_data=False,
):
    """Run check_install_dir on a fake filesystem; returns {name: PathCheck}."""
    existing = {Path(p) for p in existing}
    files = {Path(p) for p in files}
    contents = {Path(k): v for k, v in (contents or {}).items()}
    markers = {"install.sh", "installer", "consumer", ".git"} if clone else set()

    def exists(p):
        p = Path(p)
        return (
            p in existing
            or p in files
            or p in contents
            or (p.name in markers and p.parent == Path(path))
        )

    result = paths.check_install_dir(
        path,
        home=HOME,
        platform=platform,
        exists=exists,
        is_dir=lambda p: (Path(p) in existing or Path(p) in contents) and Path(p) not in files,
        listdir=lambda p: _listdir(Path(p), contents, unreadable),
        access=lambda _p, _mode: writable,
        disk_usage=lambda _p: Usage(500 * GB, 0, free_gb * GB),
        realpath=realpath or (lambda p: str(p)),
        cwd=lambda: Path(cwd),
        holds_data=holds_data,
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


def test_protected_folder_names_the_place_or_nothing(tmp_path):
    home = tmp_path / "home"
    (home / "Documents/code").mkdir(parents=True)
    (home / "code").symlink_to(home / "Documents/code")

    def ask(path, platform="darwin"):
        return paths.protected_folder(path, home=home, platform=platform)

    assert ask(home / "Documents/embeddington") == home / "Documents/embeddington"
    assert ask(home / "library/mobile documents/x") == home / "library/mobile documents/x"
    assert ask(home / "code/embeddington") == home / "Documents/code/embeddington"
    assert ask(home / "embeddington") is None and ask(home / "Documents2/x") is None
    assert ask(home / "Documents/embeddington", platform="linux") is None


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
    assert got["empty"].suggestion == str(target / "embeddington")


def test_only_a_folder_with_other_files_has_a_suggestion():
    target = HOME / "stuff"
    busy = _check(target, contents={target: ["photo.jpg"]}, existing=[HOME], writable=False)
    assert [n for n, check in busy.items() if check.suggestion] == ["empty"]
    for got in (
        _check(target, existing=[HOME]),
        _check(target, contents={target: []}, existing=[HOME]),
        _check(HOME / "Documents" / "e", existing=[HOME], platform="darwin", writable=False),
    ):
        assert [check.suggestion for check in got.values()] == [None] * len(got)


def test_check_install_dir_accepts_non_empty_clone():
    target = HOME / "embeddington"
    got = _check(target, contents={target: ["install.sh"]}, existing=[HOME], clone=True)
    assert "empty" not in got or got["empty"].level == "ok"


def test_check_install_dir_accepts_empty_existing_folder():
    target = HOME / "embeddington"
    got = _check(target, contents={target: []}, existing=[HOME])
    assert got["empty"].level == "ok"


def test_check_install_dir_refuses_under_3_gb_free():
    got = _check(HOME / "e", existing=[HOME], free_gb=2, platform="linux")
    assert got["disk"].level == "refuse" and "at least 3 GB" in got["disk"].message


def test_check_install_dir_warns_under_12_gb_free():
    linux = {"existing": [HOME], "platform": "linux"}
    got = _check(HOME / "e", free_gb=11, **linux)
    assert got["disk"].level == "warn"
    assert _check(HOME / "e", free_gb=12, **linux)["disk"].level == "ok"


def test_check_install_dir_asks_a_first_mac_install_for_more():
    """One release ran out of disk with 14 GB free on a Mac, and took 30 (#224)."""
    got = _check(HOME / "e", existing=[HOME], free_gb=14)["disk"]
    assert got.level == "refuse" and "at least 15 GB" in got.message
    got = _check(HOME / "e", existing=[HOME], free_gb=34)["disk"]
    assert got.level == "warn"
    assert "can take 30 GB" in got.message and "35 GB or more" in got.message
    assert _check(HOME / "e", existing=[HOME], free_gb=35)["disk"].level == "ok"


def test_check_install_dir_keeps_the_old_limits_for_a_mac_that_holds_data():
    assert _check(HOME / "e", existing=[HOME], free_gb=12, holds_data=True)["disk"].level == "ok"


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


def test_check_install_dir_macos_paths_are_case_insensitive():
    for rel in ("documents/x", "DOCUMENTS/x", "library/mobile documents/x", "downloads"):
        assert _check(HOME / rel, existing=[HOME])["protected-folder"].level == "warn", rel
    assert _check(HOME / "library/cloudstorage/x", existing=[HOME])["cloud-synced"].level == "warn"


def test_check_install_dir_lowercase_documents_is_fine_on_linux():
    assert "protected-folder" not in _check(HOME / "documents/x", platform="linux", existing=[HOME])


def test_check_install_dir_sees_a_symlink_into_documents_and_names_the_target():
    real = lambda p: str(HOME / "Documents/code") if str(p) == str(HOME / "code") else str(p)  # noqa: E731
    got = _check(HOME / "code", existing=[HOME, HOME / "code"], realpath=real)
    assert got["protected-folder"].level == "warn"
    assert str(HOME / "Documents/code") in got["protected-folder"].message


def test_check_install_dir_sees_a_symlink_into_cloud_storage():
    real = lambda p: str(HOME / "Library/CloudStorage/Box") if str(p) == str(HOME / "b") else str(p)  # noqa: E731
    got = _check(HOME / "b/new", existing=[HOME, HOME / "b"], realpath=real)
    assert got["cloud-synced"].level == "warn"
    assert "Library/CloudStorage/Box/new" in got["cloud-synced"].message


def test_check_install_dir_expands_only_a_leading_tilde():
    odd = _check("foo~bar", existing=["/work"], cwd="/work")
    assert odd["writable"].level == "ok"
    for text, shown in (("~user/x", "/work/~user/x"), ("foo~bar", "/work/foo~bar")):
        got = _check(text, existing=["/work"], contents={shown: ["f"]})
        assert shown in got["empty"].message, text


def test_check_install_dir_refuses_a_regular_file():
    target = HOME / "afile"
    got = _check(target, existing=[HOME], files=[target])
    assert got["empty"].level == "refuse" and "file" in got["empty"].message


def test_check_install_dir_refuses_an_unreadable_folder_without_crashing():
    target = HOME / "locked"
    got = _check(target, existing=[HOME], contents={target: ["x"]}, unreadable=[target])
    assert got["empty"].level == "refuse"
    assert "can't read" in got["empty"].message


def test_check_install_dir_anchors_a_relative_path_to_the_current_directory():
    got = _check("sub/dir", existing=["/work"], cwd=str(HOME / "Documents"))
    assert got["protected-folder"].level == "warn"
    deep = _check("a/b/c/d/e/f/g/h", existing=["/work"], cwd="/work")
    assert deep["depth"].level == "ok"


def test_check_install_dir_macos_typed_case_can_differ_from_home():
    got = _check("/users/pat/Documents/x", existing=["/"])
    assert got["protected-folder"].level == "warn"
    got = _check("/users/pat/OneDrive/x", existing=["/"])
    assert got["cloud-synced"].level == "warn"


def test_check_install_dir_sees_through_dot_dot_segments():
    got = _check("~/x/../Documents/y", existing=[HOME])
    assert got["protected-folder"].level == "warn"
    assert str(HOME / "Documents/y") in got["protected-folder"].message


def test_same_folder_expands_a_typed_path_and_folds_case_on_macos_only():
    def same(typed, platform):
        return paths.same_folder(
            typed, HOME / "embeddington", home=HOME, platform=platform, realpath=str
        )

    assert same("/users/PAT/embeddington", "darwin")
    assert not same("/users/PAT/embeddington", "linux")
    assert same("~/embeddington", "linux")
    assert same("~/x/../embeddington", "linux")
    assert not same("~/other", "darwin")


def test_the_disk_check_names_the_windows_drive(tmp_path):
    def check(free_gb):
        drive = Usage(1000 * GB, 1, windows_side.DriveBytes(free_gb * GB))
        rows = paths.check_install_dir(
            tmp_path / "new", home=tmp_path, platform="wsl2", disk_usage=lambda _path: drive
        )
        return next(c.message for c in rows if c.name == "disk")

    assert check(2) == "Only 2 GB free on the Windows drive; embeddington needs at least 3 GB."
    assert check(5) == "Only 5 GB free on the Windows drive; 12 GB or more is comfortable."
    assert check(50) == "50 GB free on the Windows drive"
