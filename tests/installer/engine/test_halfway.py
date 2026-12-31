"""Pulls that really stop halfway in real git repositories, and the update that finishes them.

A limit on the size of a file acts like a disk that fills: git writes the small files and cuts off
the big one. A folder nobody may write in stops it in another place. Nothing here uses a network
or the clone the tests run from.
"""

import ast
import contextlib
import errno
import fcntl
import importlib.util
import json
import os
import re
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
    assert halfway.unsure_line(ctx) is None and halfway.settle(ctx) is None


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


# --- after the second pull -----------------------------------------------------------------


@pytest.fixture
def full(repos, ctx_factory):
    """A context whose git has too little room for a big file in the folder."""

    def limited(cmd, **how):
        if "--worktree" not in cmd:
            return run(cmd, **how)
        done = repos.limited(*cmd)
        return RunResult(done.returncode, done.stdout, done.stderr)

    return ctx_factory(run=limited, env=repos.bare)


@pytest.mark.parametrize("inside", ["1\n", "3\n"])
def test_a_folder_that_was_a_file_only_in_the_stopped_version(update, repos, inside):
    repos.version({"fd/x": "1\n", "fd/y": "1\n"})
    repos.pull()
    repos.stop({"fd": "2\n"})
    repos.version({"fd": None, "fd/x": inside, "fd/y": "1\n", "a": "3\n"})
    assert FINISHED in update()
    assert repos.as_published()


def test_a_file_cut_off_while_it_got_its_old_content_back(update, ctx, repos, full):
    """The newest version has it as the installed one, so no pull brings it."""
    repos.stop()
    repos.version({"big": big("old"), "a": "3\n"}, fetch=True)
    with pytest.raises(SetupError):
        halfway.finish(full)
    assert len(repos.text("big")) < len(big("old"))
    assert halfway.left_behind(ctx) == ["a", "big", "gone", "new"]
    assert FINISHED in update() and repos.as_published()


def test_what_is_still_wrong_after_the_second_pull_is_not_called_finished(update, ctx, repos, full):
    """The clone is at the newest commit then, and a later update still puts it right."""
    repos.stop()
    repos.version({"big": big("old"), "a": "3\n"}, fetch=True)
    with pytest.raises(SetupError):
        halfway.finish(full)
    repos.pull()
    assert repos.head() == repos.head(repos.origin) and repos.status() == ["M big"]
    text = update(settle_halfway=lambda *a: halfway.settle(full, *a))
    assert "The update stopped halfway: unable to write file big. Settle that" in text
    assert "finished" not in text
    news = code_news.look(ctx)
    assert (news.waiting, news.reason) == (False, code_news.HALFWAY)
    assert FINISHED in update() and repos.as_published()
    assert "halfway" not in update()


def test_a_persons_edit_after_the_stop_is_told_and_kept(update, repos, full):
    repos.stop()
    repos.version({"big": big("old"), "a": "3\n"}, fetch=True)
    with pytest.raises(SetupError):
        halfway.finish(full)
    repos.pull()
    repos.write(repos.clone, {"big": "mine\n"})
    repos.version({"b": "2\n"})
    text = update()
    assert "It is finished now" not in text and repos.text("big") == "mine\n"
    said = "stopped halfway. The new code is here, but 1 file differs from it and can hold your own"
    assert said in text and "status` shows more." in text
    assert "halfway" not in update() and repos.text("big") == "mine\n"


def test_what_a_person_stages_after_the_stop_is_theirs(ctx, repos, full):
    """Also when the file in the folder is as it was before."""
    repos.stop()
    repos.version({"big": big("old"), "a": "3\n"}, fetch=True)
    with pytest.raises(SetupError):
        halfway.finish(full)
    repos.write(repos.clone, {"big": "mine\n"})
    repos.git(repos.clone, "add", "big")
    repos.write(repos.clone, {"big": big("old")})
    repos.pull()
    assert halfway.left_behind(ctx) == [] and "1 file differs" in halfway.settle(ctx)
    assert repos.git(repos.clone, "show", ":big") == "mine"


@pytest.fixture
def cut_off_at_the_newest(repos, full):
    """A finish that failed, and then a plain ``git pull``: only ``big`` is still cut off."""
    repos.stop()
    repos.version({"big": big("old"), "a": "3\n"}, fetch=True)
    with pytest.raises(SetupError):
        halfway.finish(full)
    repos.pull()
    assert repos.status() == ["M big"]


@pytest.mark.parametrize("staged", [False, True])
def test_an_edit_in_nobodys_way_does_not_stop_the_finish(update, ctx, repos, staged):
    """The stopped version changed the file, and the newest has it as the installed one."""
    old = repos.text("b")
    repos.stop({"b": "2\n"})
    repos.version({"b": old, "a": "3\n"}, fetch=True)
    repos.write(repos.clone, {"b": "mine\n"})
    if staged:
        repos.git(repos.clone, "add", "b")
    before = repos.git(repos.clone, "ls-files", "-s", "b")
    assert FINISHED in update()
    assert repos.head() == repos.head(repos.origin) and repos.text("b") == "mine\n"
    assert repos.git(repos.clone, "ls-files", "-s", "b") == before
    assert repos.status() == ["M  b" if staged else "M b"]


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("name", ["a", "b"])
def test_an_edit_in_nobodys_way_does_not_stop_the_repair(
    ctx, repos, cut_off_at_the_newest, name, staged
):
    repos.write(repos.clone, {name: "mine\n"})
    if staged:
        repos.git(repos.clone, "add", name)
    told = halfway.settle(ctx)
    assert (told is not None) == (name == "a")  # only that one was handled
    assert repos.text("big") == big("old") and repos.text(name) == "mine\n"
    assert repos.status() == [f"M  {name}" if staged else f"M {name}"]


def test_a_file_deleted_on_purpose_after_a_way_out_with_plain_git(
    update, ctx, repos, cut_off_at_the_newest
):
    """The clone moved on since, so it stays deleted. It could be cut off, so it is named once."""
    note = repos.clone / ".git" / "embeddington-halfway"
    repos.git(repos.clone, "stash", "push", "-u")
    repos.version({"b": "2\n"})
    repos.pull()
    (repos.clone / "big").unlink()
    assert note.exists() and halfway.left_behind(ctx) == [] and halfway.line(ctx) is None
    repos.version({"c": "2\n"})
    text = update()
    assert "An earlier update stopped halfway." in text and "1 file differs from it" in text
    assert "finished" not in text and not note.exists()
    assert repos.head() == repos.head(repos.origin) and repos.status() == ["D big"]
    assert "halfway" not in update() and repos.status() == ["D big"]


def test_a_file_that_is_still_cut_off_after_a_newer_version_came_another_way(
    update, ctx, repos, full
):
    """As when install.sh pulls, before it starts the update. Nobody was told of the file."""
    repos.stop()
    repos.version({"big": big("old"), "a": "3\n"}, fetch=True)
    with pytest.raises(SetupError):
        halfway.finish(full)
    repos.version({"b": "2\n"})
    repos.pull()
    cut = repos.text("big")
    receipt = []
    text = update(on_receipt=receipt.extend)
    assert "finished" not in text and repos.text("big") == cut
    [line] = [one for one in receipt if "halfway" in one]
    assert line in text and "1 file differs from it" in line and "overwritten: big." in line
    [command] = re.findall("`(git restore [^`]*)`", line)
    repos.git(repos.clone, *command.split()[1:], "big")
    assert repos.as_published() and "halfway" not in update()


@pytest.fixture
def nightly(repos, ctx_factory):
    """The update that the schedule runs, as `updater` gives it."""

    def updating(**env):
        with pytest.MonkeyPatch.context() as patch:
            ctx = ctx_factory(run=run, env={**repos.bare, **env}, interactive=False)
            return updater(ctx, patch)()

    return updating


@pytest.mark.parametrize("what", ["cut off", "deleted"])
@pytest.mark.parametrize("moved", [False, True])
def test_a_person_gets_to_see_what_a_nightly_run_named(
    update, nightly, ctx, repos, cut_off_at_the_newest, what, moved
):
    """Also with a note that still counts, about a file that has an edit in it."""
    note = repos.clone / ".git" / "embeddington-halfway"
    if moved:
        repos.version({"b": "2\n"})
        repos.pull()
        if what == "deleted":
            (repos.clone / "big").unlink()
    else:
        repos.write(repos.clone, {"big": "mine\n"})
    text = repos.text("big") if (repos.clone / "big").exists() else None
    stands = repos.status()
    assert len(stands) == 1
    for _night in range(2):
        assert "1 file differs from it" in nightly()
    assert "1 file differs from it" in nightly(CLAUDECODE="1")
    if not moved:  # from now on it is only to be named, so a deletion stays, too
        assert halfway.left_behind(ctx) == []
    before = snapshot(repos), note.read_bytes()
    line = halfway.unsure_line(ctx)
    assert line.startswith("An update stopped halfway. The new code is here, but 1 file differs")
    assert "overwritten: big." in line and (snapshot(repos), note.read_bytes()) == before
    assert "1 file differs from it" in update()
    assert not note.exists() and halfway.unsure_line(ctx) is None
    assert "halfway" not in update() and "halfway" not in nightly()
    assert repos.status() == stands
    assert (repos.text("big") if text is not None else None) == text


def test_an_update_from_the_app_is_a_persons(nightly, ctx, repos, cut_off_at_the_newest):
    repos.version({"b": "2\n"})
    repos.pull()
    assert "1 file differs from it" in nightly(EMBEDDINGTON_ACTOR="app")
    assert halfway.unsure_line(ctx) is None and "halfway" not in nightly()


def test_a_named_file_that_is_whole_again(nightly, ctx, repos, cut_off_at_the_newest):
    repos.version({"b": "2\n"})
    repos.pull()
    assert "1 file differs from it" in nightly()
    repos.git(repos.clone, "restore", "big")
    assert halfway.unsure_line(ctx) is None
    assert "halfway" not in nightly()
    assert not (repos.clone / ".git" / "embeddington-halfway").exists()


def test_a_file_that_was_only_named_is_never_written(nightly, repos, cut_off_at_the_newest):
    """Not even when it is deleted at the commit where the nightly run named it."""
    repos.write(repos.clone, {"big": "mine\n"})
    nightly()
    (repos.clone / "big").unlink()
    assert "1 file differs from it" in nightly() and repos.status() == ["D big"]


def test_the_status_says_what_the_next_update_will_repair(ctx, cut_off_at_the_newest):
    """The note still counts, and the last update may have been recorded as good."""
    assert halfway.unsure_line(ctx) == code_news.HALFWAY


@pytest.mark.parametrize("edited", ["a", "big"])
def test_the_status_after_a_killed_repair_with_an_edit_in_the_way(ctx, repos, full, edited):
    """The clone is at the old commit, and the next update stops at the edit and tells of it."""
    repos.stop()
    repos.version({"big": big("newest"), "a": "3\n"}, fetch=True)
    with pytest.raises(SetupError):
        halfway.finish(full)
    assert halfway.unsure_line(ctx) == code_news.HALFWAY
    repos.write(repos.clone, {edited: "mine\n"})
    _files, (why, _fix) = edits_change.looked(ctx)
    assert why.startswith("Your own edits keep new code out")
    assert halfway.unsure_line(ctx) is None


def test_the_status_claims_the_new_code_only_at_the_newest_known_commit(
    nightly, ctx, repos, cut_off_at_the_newest
):
    repos.write(repos.clone, {"big": "mine\n"})
    nightly()
    assert "The new code is here, but 1 file differs" in halfway.unsure_line(ctx)
    repos.version({"b": "2\n"}, fetch=True)  # one that has nothing for the edited file
    line = halfway.unsure_line(ctx)
    assert line.startswith("An update stopped halfway. 1 file differs from the code that is here")
    assert "new code" not in line and "overwritten: big." in line
    repos.pull()
    assert "The new code is here, but 1 file differs" in halfway.unsure_line(ctx)


def test_the_new_code_is_here_under_commits_of_their_own_too(
    nightly, ctx, repos, cut_off_at_the_newest
):
    repos.write(repos.clone, {"big": "mine\n"})
    nightly()
    repos.git(repos.clone, "commit", "-q", "--allow-empty", "-m", "theirs")
    assert "The new code is here" in halfway.unsure_line(ctx)


def test_a_file_of_an_older_note_is_named_after_another_stop_too(
    update, ctx, repos, cut_off_at_the_newest
):
    """The note of the second stop takes the place of the first one."""
    cut = repos.text("big")
    repos.version({"b": "2\n"})
    repos.pull()
    repos.version({"a": "4\n", "big2": big("two")}, fetch=True)
    done = repos.limited("git", "-C", str(repos.clone), "pull", "--ff-only")
    assert done.returncode != 0 and halfway.left_behind(ctx) == ["a", "big2"]
    text = update()
    assert "1 file differs from it" in text and "overwritten: big." in text
    assert repos.text("big") == cut and repos.status() == ["M big"]
    assert repos.head() == repos.head(repos.origin) and "halfway" not in update()


@NOT_ROOT
@pytest.mark.parametrize("person", [True, False])
def test_a_note_that_cannot_be_changed_does_not_stop_the_update(
    repos, ctx_factory, cut_off_at_the_newest, person
):
    ctx = ctx_factory(run=run, env=repos.bare, interactive=person)
    repos.version({"b": "2\n"})
    repos.pull()
    with locked(repos.clone / ".git"):
        assert "overwritten: big." in halfway.settle(ctx)
    assert (repos.clone / ".git" / "embeddington-halfway").exists()


def test_a_repair_that_fails_at_an_even_newer_version(
    update, ctx, repos, full, cut_off_at_the_newest
):
    """The note goes along to the commit where the repair has to go on."""
    repos.version({"b": "2\n"})
    text = update(settle_halfway=lambda *a: halfway.settle(full, *a))
    assert "stopped halfway: unable to write file big" in text and "finished" not in text
    assert repos.head() == repos.head(repos.origin) and repos.status() == ["M big"]
    assert halfway.left_behind(ctx) == ["big"]
    repos.version({"c": "2\n"})
    assert FINISHED in update() and repos.as_published()


def test_a_newer_version_that_comes_out_during_the_finish(update, ctx, repos, full):
    """The second pull then goes past the version that the note was written for."""
    repos.stop()
    repos.version({"big": big("old"), "a": "3\n"}, fetch=True)

    def finish():
        with pytest.raises(SetupError):
            halfway.finish(full)
        repos.version({"b": "2\n"})
        return 1

    assert FINISHED in update(finish_halfway=finish) and repos.as_published()


def test_the_advice_puts_back_a_file_whose_deletion_is_staged(ctx, repos, cut_off_at_the_newest):
    repos.write(repos.clone, {"a": "mine\n"})
    repos.git(repos.clone, "add", "a")
    said = halfway.settle(ctx)
    [command] = re.findall("`(git restore [^`]*)`", said)
    repos.git(repos.clone, "rm", "-q", "--cached", "a")
    (repos.clone / "a").unlink()
    repos.git(repos.clone, *command.split()[1:], "a")
    assert repos.status() == [] and repos.text("a") == "3\n"


def test_what_a_person_deletes_or_shortens_at_the_newest_commit_is_theirs(update, ctx, repos):
    """No finish was stopped, so nothing speaks for a pull."""
    repos.stop()
    assert FINISHED in update()
    (repos.clone / "a").unlink()
    repos.write(repos.clone, {"big": big("new")[:100]})
    assert halfway.left_behind(ctx) == [] and "halfway" not in update()
    assert repos.status() == ["D a", "M big"]


def test_a_note_that_cannot_be_read_or_is_of_another_time(ctx, repos):
    repos.version({"a": "2\n"})
    repos.pull()
    (repos.clone / "a").unlink()
    note = repos.clone / ".git" / "embeddington-halfway"
    other = repos.git(repos.clone, "commit-tree", "HEAD^{tree}", "-m", "x")
    head, first = repos.head(), repos.git(repos.clone, "rev-parse", "HEAD~1")
    damaged = [
        *("", "[]", "[" * 100_000, "1" * 5000, '{"names": ["a"]}'),
        *(
            json.dumps(one | {"names": ["a"]})
            for one in (
                {"base": 1, "at": [head]},
                {"base": other, "at": [head]},
                {"base": first},
                {"base": first, "at": head},
                {"base": first, "at": [[head]]},
                {"base": first, "at": [first]},
            )
        ),
        json.dumps({"base": first, "at": [head], "names": 1}),
    ]
    for text in damaged:
        note.write_text(text)
        assert halfway.left_behind(ctx) == []
        told = halfway.settle(ctx)
        assert repos.status() == ["D a"] and not note.exists()
        # What can still be read of it names the file.
        assert (told is not None) == ('["a"]' in text)
    note.write_text(json.dumps({"base": first, "at": [head], "names": ["a"]}))
    assert halfway.left_behind(ctx) == ["a"]


@NOT_ROOT
def test_without_room_for_the_note_nothing_is_written(ctx, repos):
    repos.stop()
    before = snapshot(repos)
    with locked(repos.clone / ".git"), pytest.raises(SetupError, match="embeddington-halfway"):
        halfway.finish(ctx)
    assert snapshot(repos) == before


# --- something else at the same moment -----------------------------------------------------


def at(ctx_factory, repos, when, what):
    """A context in which ``what()`` happens once, right before the first command with ``when``."""
    later = []

    def running(cmd, **how):
        if later:
            later.append(cmd)
        elif all(word in cmd for word in when):
            later.append(cmd)
            what()
        return run(cmd, **how)

    ctx = ctx_factory(run=running, env=repos.bare)
    ctx.run.commands = later  # that command and all after it
    return ctx


def test_a_file_that_a_person_saves_after_the_look(repos, ctx_factory):
    def save():
        repos.write(repos.clone, {"big": "my own words\n"})

    repos.stop()
    ctx = at(ctx_factory, repos, ("restore", "--staged"), save)
    with pytest.raises(SetupError, match="something changed these files"):
        halfway.finish(ctx)
    assert repos.text("big") == "my own words\n"


def test_a_file_that_a_person_saves_before_it_is_deleted(repos, ctx_factory):
    def save():
        repos.write(repos.clone, {"back": "my own words\n"})

    repos.stop({"back": "2\n"})
    repos.version({"back": None}, fetch=True)
    ctx = at(ctx_factory, repos, ("update-index", "--cacheinfo"), save)
    with pytest.raises(SetupError, match="something changed these files"):
        halfway.finish(ctx)
    assert repos.text("back") == "my own words\n"


def test_a_file_that_a_person_stages_after_the_look(repos, ctx_factory):
    def stage():
        repos.write(repos.clone, {"a": "mine\n"})
        repos.git(repos.clone, "add", "a")
        repos.write(repos.clone, {"a": "2\n"})

    repos.stop()
    ctx = at(ctx_factory, repos, ("ls-tree", "-d"), stage)
    with pytest.raises(SetupError, match="something changed these files"):
        halfway.finish(ctx)
    assert repos.git(repos.clone, "show", ":a") == "mine"


@pytest.mark.parametrize(
    "when", [("restore",), ("--worktree",), ("--cacheinfo",), ("--worktree", "fd")]
)
def test_another_update_that_finishes_in_the_meantime(repos, ctx, ctx_factory, when, monkeypatch):
    """On a file system that can't lock. Else the other one waits."""

    def no_lock(*_a):
        raise OSError(errno.ENOLCK, "No locks available")

    def other():
        halfway.finish(ctx)
        repos.pull()
        assert halfway.settle(ctx) is None and repos.as_published()

    repos.version({"fd/x": "1\n"})
    repos.pull()
    repos.stop({"fd": "2\n"})
    monkeypatch.setattr(fcntl, "flock", no_lock)
    slow = at(ctx_factory, repos, when, other)
    halfway.finish(slow)
    writing = {"restore", "update-index"}
    assert not any(writing & set(cmd) for cmd in slow.run.commands[1:])
    repos.pull()
    assert halfway.settle(slow) is None and repos.as_published()


@pytest.mark.parametrize("what", ["finish", "settle"])
def test_two_updates_take_turns(ctx, repos, monkeypatch, what):
    """Else one drops the note as done while the other still writes."""
    repos.stop()
    if what == "settle":
        halfway.finish(ctx)
        repos.pull()
        (repos.clone / "a").unlink()
    before = snapshot(repos)
    fd = os.open(repos.clone / ".git", os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        monkeypatch.setattr(halfway, "_PATIENCE", 0)
        with pytest.raises(SetupError, match="another update is still finishing it"):
            getattr(halfway, what)(ctx)
        assert snapshot(repos) == before
        monkeypatch.setattr(halfway, "_PATIENCE", 60)
        monkeypatch.setattr(halfway.time, "sleep", lambda _s: fcntl.flock(fd, fcntl.LOCK_UN))
        getattr(halfway, what)(ctx)
    finally:
        os.close(fd)
    assert (repos.clone / "a").read_text() == "2\n"


# --- the update, the news and the status ---------------------------------------------------


ALONE = """
import io, json, os, sys
from pathlib import Path
from types import SimpleNamespace
from installer import cli
from installer.runner import run
from rich.console import Console

def ours():
    return {n for n in sys.modules if n.split(".")[0] in ("installer", "consumer", "embeddington")}

def git(cmd, **how):
    assert cmd[0] == "git", cmd
    if "fetch" in cmd and not before:
        before.append(ours())
    return run(cmd, **{**how, "env": dict(os.environ)})

class Deps(dict):
    def __missing__(self, name):
        return lambda *a, **k: None

before = []
asks = ("git_pull", "own_edits", "left_behind", "finish_halfway", "settle_halfway", "git_head")
real = cli._production_deps(Path(sys.argv[1]), SimpleNamespace(yes=True), git)
deps = Deps({name: real[name] for name in (*asks, "propose", "withdraw", "waiting")})
deps["git_changed_files"] = lambda _pre: []
deps["read_password"] = lambda _console: "x"
deps["run_import"] = lambda *a, **k: ({"mode": "current"}, 1, 1)
deps["proof_of_life"] = lambda _console: (1, 1)
deps["cron_present"] = lambda: True
out = Console(file=io.StringIO(), width=1000)
steps = cli._Steps(None)
try:
    cli._update_body(out, deps, SimpleNamespace(yes=True), lambda: "", [], steps)
except Exception as exc:
    print(repr(exc), file=sys.stderr)
print(json.dumps([sorted(ours() - before[0]), out.file.getvalue(), sorted(before[0])]))
"""


def alone(repos, tmp_path):
    root = Path(halfway.__file__).parents[2]
    where = os.pathsep.join([str(root), str(root / "src")])
    env = {**repos.env, "PYTHONPATH": where, "PYTHONDONTWRITEBYTECODE": "1"}
    env["EMBEDDINGTON_HOME"] = str(tmp_path / "state")
    done = run([sys.executable, "-c", ALONE, str(repos.clone)], env=env)
    assert done.rc == 0, done.err
    return json.loads(done.out)


@pytest.mark.parametrize("way", ["finished", "an edit", "nothing"])
def test_nothing_is_imported_once_the_first_pull_has_begun(repos, tmp_path, way):
    """The nightly job starts from `installer.cli`, in the folder that it updates."""
    if way == "nothing":
        repos.version({"a": "2\n"})
    else:
        repos.stop()
    if way == "an edit":
        repos.edit("b")
        repos.version({"b": "2\n"})
    late, text, _loaded = alone(repos, tmp_path)
    assert late == []
    assert ("finished now" in text) == (way == "finished")
    assert ("Your own edits" in text) == (way == "an edit")


def test_whatever_the_program_can_import_later_is_there_before_the_pull(repos, tmp_path):
    """Every import statement in it, those inside functions too."""
    repos.version({"a": "2\n"})
    _late, _text, loaded = alone(repos, tmp_path)
    root, missing = Path(halfway.__file__).parents[2], set()
    for name in loaded:
        path = importlib.util.find_spec(name).origin
        for node in ast.walk(ast.parse(Path(path).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                wanted = [one.name for one in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                inside = [f"{node.module}.{one.name}" for one in node.names]
                wanted = [node.module, *(one for one in inside if is_module(root, one))]
            else:
                continue
            ours = (one for one in wanted if one.split(".")[0] in OURS)
            missing |= {one for one in ours if one not in loaded}
    assert {one for one in missing if not one.startswith("installer.tui")} == set()


OURS = ("installer", "consumer", "embeddington")


def is_module(root, name):
    path = Path(*name.split("."))
    places = [where / path for where in (root, root / "src")]
    return any(one.with_suffix(".py").is_file() or one.is_dir() for one in places)


def test_what_an_earlier_update_left_counts_for_the_dependencies(update, repos, full):
    """It had moved the commit already, so git no longer sees that the file changed."""
    repos.stop({"pyproject.toml": "2\n"})
    halfway.finish(repos_ctx(repos, full))
    repos.pull()
    (repos.clone / "pyproject.toml").unlink()
    ran = []
    text = update(
        git_changed_files=lambda _pre: [],
        resync_venv=lambda _c: ran.append(1) or RunResult(0, "", ""),
    )
    assert FINISHED in text and ran == [1] and repos.as_published()


def repos_ctx(repos, ctx):
    return SimpleNamespace(repo_root=repos.clone, env=repos.bare, run=run, platform=ctx.platform)


def test_gits_lock_is_named_while_it_is_there(ctx, repos, monkeypatch):
    repos.stop()
    lock = repos.clone / ".git" / "index.lock"
    lock.touch()
    news = code_news.look(ctx)
    assert news.reason.startswith(
        f"An update stopped halfway: Unable to create '{lock}': File exists."
    )
    assert "The next one finishes it" not in news.reason and news.reason.endswith(
        "where it stopped."
    )
    assert code_news.told(asdict(news), get_it="x")[-1] == news.reason
    monkeypatch.setattr(cli, "_engine_context", lambda *_a: ctx)
    deps = cli._production_deps(ctx.repo_root, SimpleNamespace(yes=True), run)
    assert status._code_stuck(deps, ctx.env) == ("other", news.reason)
    assert status.code_line({"fix": [news.reason]}) == news.reason
    lock.unlink()
    assert code_news.look(ctx).reason == code_news.HALFWAY


@pytest.mark.parametrize("tried", [False, True])
def test_the_way_out_that_the_docs_describe(ctx, repos, full, tried):
    """For a program that no longer starts: git alone, on a computer where git knows nobody."""
    repos.version({"turned/x": "1\n"})
    repos.pull()
    repos.stop({"turned": "2\n"})
    if tried:
        with pytest.raises(SetupError):
            halfway.finish(full)
    repos.edit("b")
    repos.write(repos.clone, {"mine": "mine\n"})
    repos.version({"b": "2\n"}, fetch=True)
    guide = Path(halfway.__file__).parents[2] / "docs" / "troubleshooting.md"
    commands = re.search(r"```bash\n(git stash push -u\n.*?)```", guide.read_text(), re.S)[1]
    done = run(["bash", "-ec", commands], cwd=repos.clone, env=repos.bare)
    assert done.rc == 0, done.err
    assert repos.as_published() and halfway.left_behind(ctx) == []
    # The stash has the person's own, and what the update left there.
    for source, name in (("stash@{0}", "b"), ("stash@{0}^3", "mine")):
        command = ["restore", f"--source={source}", "--", name]
        assert run(["git", "-C", str(repos.clone), *command], env=repos.bare).rc == 0
    assert repos.text("b").startswith("mine\n") and repos.text("mine") == "mine\n"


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
