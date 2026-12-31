"""Pulls that really stop halfway in real git repositories, and the update that finishes them.

A limit on the size of a file acts like a disk that fills: git writes the small files and cuts off
the big one. A folder nobody may write in stops it in another place. Nothing here uses a network
or the clone the tests run from.
"""

import contextlib
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from installer import cli, path_shim, status
from installer.engine import code_news, edits_change, halfway, pending
from installer.engine.edits_change import KIND
from installer.errors import SetupError
from installer.runner import RunResult, run
from tests.installer.engine.test_edits_change import Clone, updater, watched

UPDATE = path_shim.person_command("update", env={"PATH": ""})
FINISHED = "An earlier update stopped halfway. It is finished now."
NOT_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
LATIN = b"caf\xe9".decode("utf-8", "surrogateescape")
NAMES = ["with space", 'it\'s "quoted"', "two\nlines", "a\rreturn", "*", ":(top)a", "-m", LATIN]


def big(word):
    """More than the limit lets through, and another text from the first line on."""
    return "".join(f"{word} {n}\n" for n in range(4000))


class World(Clone):
    """A published repository and its clone, whose pulls can be made to stop."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.version({"big": big("old"), "gone": "1\n", "same": "1\n", "sub/one": "1\n"})
        self.pull()

    def version(self, files, *, fetch=False):
        """Publish one: a text or bytes per file, None to delete it, a Path for a link to it."""
        for name, what in files.items():
            path = self.origin / name
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)
            if what is None:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(what, os.PathLike):
                path.symlink_to(what)
            else:
                path.write_bytes(what if isinstance(what, bytes) else what.encode())
        self.commit(self.origin)
        if fetch:
            self.git(self.clone, "fetch", "-q")
        return self.git(self.origin, "rev-parse", "HEAD")

    def limited(self, *command):
        """Run a command that can write no file of more than 8 KB (4 KB where blocks are 512)."""
        script = f"trap '' XFSZ; ulimit -f 8; {shlex.join(command)}"
        return subprocess.run(["bash", "-c", script], env=self.env, capture_output=True, text=True)

    def stop(self, files=None):
        """Publish a version with a big file, and pull it with too little room."""
        files = {"a": "2\n", "new": "2\n", "gone": None, "big": big("new")} | (files or {})
        self.version(files, fetch=True)  # what git packs has room; the files don't
        head = self.head()
        done = self.limited("git", "-C", str(self.clone), "pull", "--ff-only", "--no-rebase")
        assert done.returncode != 0 and self.head() == head
        cut = (self.clone / "big").read_bytes().replace(b"\r\n", b"\n").rstrip(b"\r")
        assert cut and big("new").encode().startswith(cut) and len(cut) < len(big("new"))

    def head(self, where=None):
        return self.git(where or self.clone, "rev-parse", "HEAD")

    def as_published(self):
        """True when the clone is at the newest version, and git sees no change in it."""
        return self.head() == self.head(self.origin) and self.status() == []

    def text(self, name):
        return (self.clone / name).read_text()


@contextlib.contextmanager
def locked(folder):
    """Nobody can make or delete a file in ``folder``."""
    folder.chmod(0o555)
    try:
        yield
    finally:
        folder.chmod(0o755)


@pytest.fixture
def repos(tmp_path):
    return World(tmp_path)


@pytest.fixture
def ctx(repos, ctx_factory):
    return ctx_factory(run=run, env=repos.bare, interactive=True)


@pytest.fixture
def update(ctx, monkeypatch):
    return updater(ctx, monkeypatch)


def finished(ctx, repos):
    """Finish, and pull once more as the update does."""
    count = halfway.finish(ctx)
    repos.pull()
    return count


# --- what a stopped pull leaves ------------------------------------------------------------


def test_a_disk_that_fills(ctx, repos):
    repos.stop()
    assert repos.status() == ["M a", "M big", "D gone", "?? new"]
    assert halfway.left_behind(ctx) == ["a", "big", "gone", "new"]
    assert edits_change.looked(ctx) == ([], None)
    assert finished(ctx, repos) == 4
    assert repos.as_published() and repos.text("big") == big("new")
    assert halfway.left_behind(ctx) == [] and halfway.finish(ctx) == 0


@NOT_ROOT
def test_a_folder_nobody_can_write_in(ctx, repos):
    repos.version({"a": "2\n", "new": "2\n", "sub/one": "2\n", "sub/two": "2\n"}, fetch=True)
    with locked(repos.clone / "sub"):
        done = run(["git", "-C", str(repos.clone), "pull", "--ff-only"], env=repos.env)
        assert done.rc != 0
        left = halfway.left_behind(ctx)
        assert left == ["a", "new"]
    assert finished(ctx, repos) == 2 and repos.as_published()


def test_nothing_stopped(ctx, repos):
    assert halfway.left_behind(ctx) == [] and halfway.finish(ctx) == 0
    repos.version({"a": "2\n"}, fetch=True)
    assert halfway.left_behind(ctx) == [] and halfway.finish(ctx) == 0
    repos.write(repos.clone, {"b": "mine\n", "mine": "mine\n"})
    assert halfway.left_behind(ctx) == [] and halfway.finish(ctx) == 0


def test_every_kind_of_name_and_an_executable_and_a_link(ctx, repos):
    (repos.origin / "same").chmod(0o755)
    repos.stop({name: "2\n" for name in NAMES} | {"link": repos.clone / "a", "link2": big_path()})
    assert set(halfway.left_behind(ctx)) == {
        *("a", "big", "gone", "new", "same", "link", "link2"),
        *NAMES,
    }
    finished(ctx, repos)
    assert repos.as_published() and os.access(repos.clone / "same", os.X_OK)
    assert (repos.clone / "link2").is_symlink()


def big_path():
    return SimpleLink("a\rb")


class SimpleLink:
    """A link's target, as it is."""

    def __init__(self, target):
        self._target = target

    def __fspath__(self):
        return self._target


def test_files_that_became_folders_links_and_the_reverse(ctx, repos):
    first = {
        "file": "1\n",
        "fold/x": "1\n",
        "fold/y": "1\n",
        "to-link/x": "1\n",
        "link": big_path(),
    }
    repos.version(first)
    repos.pull()
    second = {"file": None, "file/in": "2\n", "fold": "2\n", "to-link": big_path(), "link": "2\n"}
    repos.stop(second)
    left = halfway.left_behind(ctx)
    assert {"file", "file/in", "fold", "fold/x", "fold/y", "to-link", "to-link/x", "link"} <= {
        *left
    }
    finished(ctx, repos)
    assert repos.as_published() and (repos.clone / "to-link").is_symlink()


@NOT_ROOT
def test_two_hundred_files(ctx, repos):
    many = {f"many/{n} it's": f"{n}\n" for n in range(200)}
    repos.version(many | {"sub/one": "2\n"}, fetch=True)
    with locked(repos.clone / "sub"):
        assert run(["git", "-C", str(repos.clone), "pull", "--ff-only"], env=repos.env).rc != 0
    assert halfway.left_behind(ctx) == sorted(many)
    assert finished(ctx, repos) == 200 and repos.as_published()


def test_the_clones_own_line_endings_count(ctx, repos):
    """git compares a file after it has put the line endings back, and so does this."""
    repos.git(repos.clone, "config", "core.autocrlf", "true")
    repos.stop()
    assert (repos.clone / "a").read_bytes() == b"2\r\n"
    assert halfway.left_behind(ctx) == ["a", "big", "gone", "new"]
    finished(ctx, repos)
    assert repos.as_published()


def test_a_clone_that_does_not_track_the_executable_bit(ctx, repos):
    repos.git(repos.clone, "config", "core.fileMode", "false")
    repos.stop()
    (repos.clone / "a").chmod(0o755)
    (repos.clone / "new").chmod(0o755)
    assert halfway.left_behind(ctx) == ["a", "big", "gone", "new"]


# --- the published branch moved on ---------------------------------------------------------


def test_a_newer_version_came_out_since(ctx, repos):
    repos.stop({"b": "2\n", "back": "2\n", "short": "2\n", "deep/x": "2\n", "c": None})
    repos.version(
        {"a": "3\n", "big": big("newer"), "back": None, "short": None, "short/x": "3\n"}
        | {"b": "1\n2\n3\n", "deep/x": None, "deep": "3\n", "c": "3\n", "late": "3\n"},
        fetch=True,
    )
    left = halfway.left_behind(ctx)
    assert left == ["a", "b", "back", "big", "c", "deep/x", "gone", "new", "short"]
    assert finished(ctx, repos) == len(left)
    assert repos.as_published()
    assert not (repos.clone / "back").exists() and repos.text("short/x") == "3\n"


def test_the_news_found_the_newer_version(ctx, repos):
    repos.stop()
    repos.version({"a": "3\n"})
    news = code_news.look(ctx)
    assert (news.waiting, news.reason, news.edits) == (True, code_news.HALFWAY, 0)
    assert finished(ctx, repos) == 4 and repos.as_published()


def test_what_no_update_needs_moved_stays(ctx, repos):
    """The newest version has this file as the installed one has it."""
    repos.version({"a": "2\n"})
    repos.version({"a": "1\n2\n3\n", "b": "2\n"}, fetch=True)
    repos.write(repos.clone, {"a": "2\n"})
    assert halfway.left_behind(ctx) == [] and halfway.finish(ctx) == 0
    assert repos.text("a") == "2\n"


def test_an_older_version_is_not_one_an_update_was_bringing(ctx, repos):
    repos.version({"a": "2\n"})
    repos.pull()
    repos.version({"a": "3\n"}, fetch=True)
    repos.write(repos.clone, {"a": "1\n2\n3\n"})
    assert halfway.left_behind(ctx) == []
    assert edits_change.looked(ctx) == (["a"], None)


# --- what is a person's --------------------------------------------------------------------


def snapshot(repos):
    """Every file of the clone, and what git's index has."""
    files = {
        path: os.readlink(path) if path.is_symlink() else path.read_bytes()
        for path in repos.clone.rglob("*")
        if ".git" not in path.parts and (path.is_symlink() or path.is_file())
    }
    return files, repos.git(repos.clone, "ls-files", "-s")


def refused(ctx, repos):
    """Nothing is finished, and the clone stays as it is."""
    before = snapshot(repos)
    assert halfway.finish(ctx) == 0
    assert snapshot(repos) == before
    return edits_change.looked(ctx)


@pytest.mark.parametrize(
    ("name", "text"),
    [("a", "2\nmine\n"), ("a", "1\n2\nmine\n"), ("big", None), ("a", "2"), ("a", "2 \n")],
    ids=["added to", "changed", "added to a cut-off one", "shortened by hand", "a space"],
)
def test_a_left_behind_file_that_a_person_changed(ctx, repos, name, text):
    repos.stop({"a": "2\nlast\n"} if text == "2\nmine\n" else None)
    with (repos.clone / name).open("a" if text is None else "w") as file:
        file.write(text or "mine")
    if text == "2":  # what is cut off from the published text has nothing of a person's
        assert "a" in halfway.left_behind(ctx)
        return
    assert name not in halfway.left_behind(ctx)
    assert refused(ctx, repos) == ([name], None)


def test_a_new_file_that_a_person_changed(ctx, repos):
    repos.stop()
    repos.write(repos.clone, {"new": "mine\n"})
    files, (said, _fix) = refused(ctx, repos)
    assert files == [] and "that git doesn't track: new." in said


def test_an_edit_that_was_there_before(ctx, repos):
    """git refuses that pull at once, so it was made after the stop, or the disk filled first."""
    repos.stop()
    repos.edit("b")
    repos.version({"b": "2\n"}, fetch=True)
    assert refused(ctx, repos) == (["b"], None)
    # Set aside, the rest is finished, and the edit is still there.
    asked = pending.propose(ctx, KIND, {}, why="")
    pending.apply_prepared(ctx, pending.prepare_approval(ctx, asked.id))
    finished(ctx, repos)
    assert repos.as_published() and len(repos.stashes()) == 1
    assert "+mine" in repos.git(repos.clone, "stash", "show", "-p")


def test_an_edit_that_no_version_touches_stays(ctx, repos):
    repos.stop()
    repos.edit("c")
    repos.write(repos.clone, {"mine": "mine\n"})
    assert finished(ctx, repos) == 4
    assert repos.status() == ["M c", "?? mine"] and repos.text("c").startswith("mine\n")


def test_a_staged_edit_under_a_whole_file(ctx, repos):
    """git's index has something that the folder doesn't."""
    repos.stop()
    repos.write(repos.clone, {"a": "mine\n"})
    repos.git(repos.clone, "add", "a")
    repos.write(repos.clone, {"a": "2\n"})
    assert "a" not in halfway.left_behind(ctx)
    files, (said, _fix) = refused(ctx, repos)
    assert files == [] and "the staged version of a differs" in said


@pytest.mark.parametrize("fate", ["there", "moved"])
def test_a_new_file_that_a_person_staged_where_a_file_becomes_a_folder(ctx, repos, fate):
    """`git pull` itself deletes such a file, once nothing else stops it."""
    repos.version({"turned/x": "1\n"})
    repos.pull()
    repos.version({"turned/x": None, "turned": "2\n", "a": "2\n"}, fetch=True)
    (repos.clone / "turned" / "x").unlink()
    repos.write(repos.clone, {"a": "2\n", "turned/mine": "mine\n"})
    repos.git(repos.clone, "add", "turned/mine")
    files, (said, fix) = refused(ctx, repos)
    assert files == [] and said.endswith("that you staged: turned/mine.")
    if fate == "moved":
        (repos.clone / "turned" / "mine").rename(repos.clone / "mine")
        assert "rm --cached -- turned/mine`" in fix
        repos.git(repos.clone, "rm", "-q", "--cached", "--", "turned/mine")
        finished(ctx, repos)
        assert repos.status() == ["?? mine"] and repos.text("turned") == "2\n"


def test_a_file_that_only_the_stopped_version_had_is_in_the_way(ctx, repos):
    repos.version({"k": "2\n", "e/f": big("new")}, fetch=True)
    repos.write(repos.clone, {"k": "2\n", "e/f": "new 0\n"})
    repos.version({"k": None, "k/z": "3\n", "e/f": None, "e/f/g": "3\n"}, fetch=True)
    assert halfway.left_behind(ctx) == ["e/f", "k"]
    finished(ctx, repos)
    assert repos.as_published()


def test_files_that_a_person_staged_as_the_pull_left_them(ctx, repos):
    repos.stop()
    repos.git(repos.clone, "add", "a", "new", "gone")
    assert finished(ctx, repos) == 4 and repos.as_published()


@pytest.mark.parametrize("what", ["cut", "empty", "missing"])
def test_alone_it_is_an_edit(ctx, repos, what):
    repos.version({"big": big("new")}, fetch=True)
    if what == "missing":
        (repos.clone / "big").unlink()
    else:
        repos.write(repos.clone, {"big": big("new")[:5000] if what == "cut" else ""})
    assert halfway.left_behind(ctx) == []
    assert refused(ctx, repos) == (["big"], None)
    # Beside a whole one of the same version it counts.
    repos.version({"a": "2\n"}, fetch=True)
    repos.write(repos.clone, {"a": "2\n"})
    assert halfway.left_behind(ctx) == ["a", "big"]


def test_a_whole_file_of_another_version_is_no_proof(ctx, repos):
    repos.version({"a": "2\n"})
    repos.version({"a": "3\n", "big": big("new")}, fetch=True)
    repos.write(repos.clone, {"a": "2\n", "big": big("new")[:5000]})
    assert halfway.left_behind(ctx) == ["a"]
    assert refused(ctx, repos) == (["big"], None)


def test_a_deleted_file_that_only_a_later_version_changes(ctx, repos):
    """The pull that stopped had nothing to do with it, so the person deleted it."""
    repos.version({"a": "2\n"}, fetch=True)
    repos.write(repos.clone, {"a": "2\n"})
    (repos.clone / "b").unlink()
    repos.version({"a": "3\n", "b": "3\n"}, fetch=True)
    assert halfway.left_behind(ctx) == ["a"]
    assert refused(ctx, repos) == (["b"], None)


def test_a_branch_that_was_merged_later_is_no_version_an_update_was_bringing(ctx, repos):
    """It began before the installed version, and still has what that one replaced."""
    repos.git(repos.origin, "checkout", "-q", "-b", "side")
    repos.version({"side": "1\n", "a": "1\n2\n3\nside\n"})
    repos.version({"a": "older\n"})
    repos.git(repos.origin, "checkout", "-q", "main")
    repos.version({"a": "2\n"})
    repos.pull()
    repos.git(repos.origin, "merge", "-q", "-s", "ours", "side")
    repos.version({"a": "3\n"}, fetch=True)
    repos.write(repos.clone, {"a": "older\n"})
    assert halfway.left_behind(ctx) == []
    assert edits_change.looked(ctx) == (["a"], None)


def test_a_deleted_file_that_no_version_of_the_stop_touches(ctx, repos):
    repos.stop()
    (repos.clone / "c").unlink()
    assert "c" not in halfway.left_behind(ctx)
    finished(ctx, repos)
    assert repos.status() == ["D c"]


def test_one_published_file_that_a_person_took(ctx, repos):
    repos.version({"a": "2\n", "b": "2\n"}, fetch=True)
    repos.git(repos.clone, "restore", "--source=@{upstream}", "--", "a")
    assert finished(ctx, repos) == 1 and repos.as_published()


def test_a_deletion_in_the_index_alone(ctx, repos):
    """`git rm --cached`: the person keeps the file, which the new version deletes."""
    repos.stop()
    repos.write(repos.clone, {"gone": "1\n"})
    repos.git(repos.clone, "rm", "-q", "--cached", "gone")
    assert "gone" not in halfway.left_behind(ctx)
    refused(ctx, repos)


@pytest.mark.parametrize("kind", ["folder", "link", "ignored folder"])
def test_something_else_where_a_file_goes(ctx, repos, kind, tmp_path):
    """Writing the file would delete it."""
    repos.stop({"sub/one": "2\n"})
    theirs = tmp_path / "elsewhere"
    theirs.mkdir()
    (theirs / "one").write_text("mine\n")
    if kind == "link":
        shutil.rmtree(repos.clone / "sub")
        (repos.clone / "sub").symlink_to(theirs)
        (repos.clone / ".git" / "info" / "exclude").write_text("/sub\n")
    else:
        (repos.clone / "a").unlink()
        repos.write(repos.clone, {"a/mine.log": "mine\n"})
        if kind == "ignored folder":
            (repos.clone / ".git" / "info" / "exclude").write_text("*.log\n")
    files, why_not = refused(ctx, repos)
    assert files == [] and why_not
    assert (theirs / "one").read_text() == "mine\n"


def test_an_unreadable_file_is_theirs(ctx, repos):
    repos.stop()
    os.unlink(repos.clone / "a")
    os.mkfifo(repos.clone / "a")
    assert "a" not in halfway.left_behind(ctx)


def test_a_merge_or_commits_of_their_own(ctx, repos):
    repos.stop()
    (repos.clone / ".git" / "MERGE_HEAD").write_text(repos.head() + "\n")
    assert halfway.left_behind(ctx) == []
    (repos.clone / ".git" / "MERGE_HEAD").unlink()
    repos.edit("c")
    repos.git(repos.clone, "commit", "-q", "-m", "mine", "c")
    assert halfway.left_behind(ctx) == []
    refused(ctx, repos)


# --- how it finishes -----------------------------------------------------------------------


@NOT_ROOT
def test_the_cause_is_still_there(ctx, repos):
    repos.stop({"sub/one": "2\n", "sub/two": "2\n"})
    (repos.clone / "sub" / "one").write_text("")  # as if this one had been cut off
    with locked(repos.clone / "sub"):
        for _again in range(2):
            with pytest.raises(SetupError) as raised:
                halfway.finish(ctx)
            assert (
                "sub/one" in raised.value.friendly and "ermission denied" in raised.value.friendly
            )
            assert "sub/one" in halfway.left_behind(ctx)
            assert edits_change.looked(ctx) == ([], None)
    halfway.finish(ctx)
    repos.pull()
    assert repos.as_published()


def test_a_disk_that_is_full_when_a_newer_version_is_out(ctx, repos, ctx_factory):
    """Every file has to be written again: none may become a person's edit when that fails."""
    repos.stop()
    repos.version({"a": big("three"), "big": big("newer"), "new": big("n"), "gone": big("g")})
    repos.git(repos.clone, "fetch", "-q")

    def full(cmd, **how):
        if "--worktree" not in cmd:
            return run(cmd, **how)
        done = repos.limited(*cmd)
        return RunResult(done.returncode, done.stdout, done.stderr)

    for _again in range(2):
        with pytest.raises(SetupError):
            halfway.finish(ctx_factory(run=full, env=repos.bare))
        assert halfway.left_behind(ctx) == ["a", "big", "gone", "new"]
        assert edits_change.looked(ctx) == ([], None)
    finished(ctx, repos)
    assert repos.as_published()


def test_what_is_as_it_should_be_is_not_written_again(ctx, repos, ctx_factory):
    """Without room it would be cut off."""
    repos.stop()
    repos.write(repos.clone, {"big": big("new"), "a": ""})

    def full(cmd, **how):
        if "--worktree" not in cmd:
            return run(cmd, **how)
        done = repos.limited(*cmd)
        return RunResult(done.returncode, done.stdout, done.stderr)

    assert halfway.finish(ctx_factory(run=full, env=repos.bare)) == 4
    repos.pull()
    assert repos.as_published()


@pytest.mark.parametrize("nth", range(1, 8))
def test_a_finish_that_is_killed_anywhere_is_finished_later(ctx, repos, ctx_factory, nth):
    repos.version({"turned/x": "1\n", "turned/y": "1\n"})
    repos.pull()
    repos.stop({"back": "2\n", "fold/x": "2\n", "turned": "2\n"})
    repos.version({"a": "3\n", "back": None, "fold": "3\n", "fold/x": None}, fetch=True)
    changing = ("restore", "update-index")
    seen = []

    def killed(cmd, **how):
        if any(word in cmd for word in changing):
            seen.append(cmd)
            if len(seen) == nth:
                raise KeyboardInterrupt
        return run(cmd, **how)

    with contextlib.suppress(KeyboardInterrupt):
        halfway.finish(ctx_factory(run=killed, env=repos.bare))
    assert len(seen) == min(nth, 6)  # the last time nothing is killed
    assert edits_change.looked(ctx) == ([], None)
    finished(ctx, repos)
    assert repos.as_published()


def test_the_lock_of_another_git(ctx, repos):
    repos.stop()
    lock = repos.clone / ".git" / "index.lock"
    lock.touch()
    before = snapshot(repos)
    with pytest.raises(SetupError, match="index.lock"):
        halfway.finish(ctx)
    assert lock.exists() and snapshot(repos) == before


def test_only_these_commands_change_the_clone(repos, ctx_factory):
    calls = []
    repos.stop({"back": "2\n"})
    repos.version({"back": None}, fetch=True)
    halfway.finish(ctx_factory(run=watched(calls), env=repos.bare))
    words = [word for cmd, _how in calls for word in cmd]
    assert not {"reset", "clean", "checkout", "stash", "rm", "fetch", "pull"} & set(words)


ALONE = """
import os, sys
from pathlib import Path
from types import SimpleNamespace
from installer.engine import halfway
from installer.runner import run

def ours():
    return {name for name in sys.modules if name.startswith(("installer", "consumer"))}

def watching(cmd, **how):
    if "restore" in cmd and not before:
        before.append(ours())
    return run(cmd, **how)

before = []
ctx = SimpleNamespace(
    repo_root=Path(sys.argv[1]), run=watching, env=dict(os.environ), platform=sys.platform
)
print(halfway.finish(ctx), sorted(ours() - before[0]))
"""


def test_nothing_is_imported_once_it_writes(repos):
    """It may be finishing the folder that it runs from."""
    repos.stop()
    root = Path(halfway.__file__).parents[2]
    env = {**repos.env, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"}
    done = run([sys.executable, "-c", ALONE, str(repos.clone)], env=env)
    assert (done.rc, done.out) == (0, "4 []\n"), done.err


def test_looking_changes_nothing(ctx, repos):
    repos.stop()
    index = (repos.clone / ".git" / "index").read_bytes()
    before = snapshot(repos)
    halfway.left_behind(ctx)
    assert snapshot(repos) == before and (repos.clone / ".git" / "index").read_bytes() == index


def test_without_git(ctx_factory):
    def none(_cmd, **_how):
        return RunResult(127, "", "command not found: git")

    ctx = ctx_factory(run=none)
    assert halfway.left_behind(ctx) == [] and halfway.finish(ctx) == 0


@pytest.mark.parametrize(
    ("err", "said"),
    [
        ("From x\nerror: unable to write file big\nfatal: more", "unable to write file big"),
        ("Fehler: kein Platz.\n", "Fehler: kein Platz"),
        ("fatal: unable to access 'https://me:secret@example.org/x/'", "unable to access"),
        ("", "git didn't say why"),
    ],
)
def test_what_git_said(err, said):
    words = halfway.words(RunResult(1, "", err))
    assert words.startswith(said) and "secret" not in words


# --- the update, the news and the status ---------------------------------------------------


def test_the_next_update_finishes_it_by_itself(update, ctx, repos):
    old = repos.head()
    repos.stop({"pyproject.toml": "2\n"})
    asked = []
    text = update(git_changed_files=lambda pre: asked.append(pre) or [])
    assert repos.as_published() and FINISHED in text
    assert "git pull failed" not in text and "Your own edits" not in text
    assert asked == [old]
    assert pending.list_proposals(ctx) == []
    assert "stopped halfway" not in update()


def test_the_next_update_brings_an_even_newer_version(update, repos):
    repos.stop()
    repos.version({"a": "3\n", "late": "3\n"})
    assert FINISHED in update()
    assert repos.as_published() and repos.text("a") == "3\n"


@NOT_ROOT
def test_this_updates_own_pull_stops(update, repos):
    repos.version({"a": "2\n", "sub/one": "2\n"})
    with locked(repos.clone / "sub"):
        for _again in range(2):
            text = update()
            assert "The update stopped halfway: " in text and "sub/one" in text
            assert "ermission denied. Settle that, then run `" in text
            assert "again; it goes on where it stopped." in text
            assert "local changes" not in text and "Your own edits" not in text
            assert "Data:" in text
    assert FINISHED in update() and repos.as_published()


def test_a_pull_that_stopped_and_can_be_finished_at_once(update, repos):
    """Something else took the room for a moment."""

    def pull(_console):
        if not pulls:
            repos.stop()
            pulls.append(1)
            return RunResult(1, "", "error: unable to write file big")
        repos.pull()
        return RunResult(0, "", "")

    pulls = []
    text = update(git_pull=pull)
    assert "The update stopped halfway. It is finished now." in text and FINISHED not in text
    assert repos.as_published()


def test_offline_it_says_what_git_said(update, repos):
    repos.stop()
    gone = repos.origin.rename(repos.origin.with_name("away"))
    text = update()
    assert "The update stopped halfway: " in text and "local changes" not in text
    gone.rename(repos.origin)
    assert FINISHED in update() and repos.as_published()


def test_with_an_edit_in_the_way_too_only_that_is_told(update, ctx, repos):
    repos.stop()
    repos.edit("b")
    repos.version({"b": "2\n"})
    text = update()
    assert "Your own edits in 1 file keep new code out." in text and "halfway" not in text
    assert code_news.look(ctx).edits == 1
    (asked,) = pending.list_proposals(ctx)
    assert [line for line in asked.preview["before"] if line.startswith("- ")] == ["- b"]
    pending.apply_prepared(ctx, pending.prepare_approval(ctx, asked.id))
    assert FINISHED in update() and repos.as_published()


def test_the_news_and_the_status_say_that_the_next_one_finishes_it(ctx, repos, monkeypatch):
    repos.stop()
    news = code_news.look(ctx)
    assert (news.waiting, news.reason, news.edits) == (True, code_news.HALFWAY, 0)
    lines = code_news.told(asdict(news), get_it="embeddington update")
    assert lines[-2:] == [
        "An update stopped halfway. The next one finishes it.",
        "To get it: embeddington update",
    ]
    monkeypatch.setattr(cli, "_engine_context", lambda *_a: ctx)
    deps = cli._production_deps(ctx.repo_root, SimpleNamespace(yes=True), run)
    stuck, line = status._code_stuck(deps, ctx.env)
    assert (stuck, line) == ("other", code_news.HALFWAY)
    assert status.code_line({"fix": [line]}) == line
