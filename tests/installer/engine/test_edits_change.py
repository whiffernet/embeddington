"""Edits that keep new code out, and setting them aside, in real git repositories.

They are those of the news' tests: a published repository and a shallow clone of it in
``tmp_path``. Nothing here stashes in the clone the tests run from.
"""

import io
import os
from dataclasses import asdict
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from rich.console import Console

from installer import cli, path_shim, status
from installer.engine import changes, code_news, edits_change, pending
from installer.errors import SetupError
from installer.runner import RunResult, run
from installer.state import InstallState
from tests.installer.engine.test_code_news import Repos, watched
from tests.installer.test_cli import Recorder, make_deps

ODD = ["it's a file", "two\nlines", "*", ":(top)code.py", "-m", "[red]b[/red]"]


class Clone(Repos):
    """The news' repositories, with more files in them."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.write(self.origin, {name: "1\n2\n3\n" for name in ("a", "b", "c", "d/x", *ODD)})
        self.commit(self.origin)
        self.git(self.clone, "pull", "-q", "--ff-only")
        # What a machine has on which nobody ever committed anything.
        self.bare = {k: v for k, v in self.env.items() if not k.startswith("GIT_AUTHOR")}
        self.bare = {k: v for k, v in self.bare.items() if not k.startswith("GIT_COMMITTER")}
        self.git(self.home, "config", "--global", "user.useConfigOnly", "true")

    def write(self, where, files):
        for name, text in files.items():
            (where / name).parent.mkdir(exist_ok=True)
            (where / name).write_text(text)

    def edit(self, *names):
        """Change the first line of each file in the clone."""
        self.write(self.clone, {n: "mine\n" + (self.clone / n).read_text()[2:] for n in names})

    def release(self, *names, fetch=True):
        """Publish a version that changes the last line of each file, or adds it."""
        old = {n: self.origin / n for n in names}
        old = {n: path.read_text() if path.exists() else "" for n, path in old.items()}
        self.write(self.origin, {n: text + "new\n" for n, text in old.items()})
        self.commit(self.origin)
        if fetch:
            self.git(self.clone, "fetch", "-q")

    def status(self):
        said = self.git(self.clone, "status", "--porcelain", "--no-renames", "-uall")
        return [line.strip() for line in said.splitlines()]

    def stashes(self):
        return self.git(self.clone, "stash", "list", "--format=%gs").splitlines()

    def pull(self):
        self.git(self.clone, "pull", "-q", "--ff-only")


@pytest.fixture
def repos(tmp_path):
    return Clone(tmp_path)


@pytest.fixture
def ctx(repos, ctx_factory):
    """An EngineContext on the clone that runs the real git, which knows nobody's name."""
    return ctx_factory(run=run, env=repos.bare)


def found(ctx):
    files, why_not = edits_change.looked(ctx)
    assert why_not is None
    return files


# --- the files in the way ------------------------------------------------------------------


def test_only_an_edited_file_that_the_new_version_changes_too(ctx, repos):
    repos.edit("a", "b")
    repos.write(repos.clone, {"mine.txt": "mine"})
    repos.release("a", "c")
    assert found(ctx) == ["a"]


def test_nothing_is_edited_or_nothing_is_new(ctx, repos):
    repos.edit("a")
    assert found(ctx) == []
    repos.git(repos.clone, "restore", "a")
    repos.release("a")
    assert found(ctx) == []


def test_staged_deleted_moved_and_added_files(ctx, repos):
    repos.edit("a")
    repos.git(repos.clone, "add", "a")
    (repos.clone / "b").unlink()
    repos.git(repos.clone, "rm", "-q", "c")
    repos.git(repos.clone, "mv", "d/x", "d/y")
    repos.write(repos.clone, {"n": "mine"})
    repos.git(repos.clone, "add", "n")
    repos.git(repos.clone, "config", "status.renames", "copies")
    repos.release("a", "b", "c", "d/x", "n")
    assert found(ctx) == ["a", "b", "c", "d/x", "n"]


def test_names_as_they_are(ctx, repos):
    repos.edit(*ODD)
    repos.release(*ODD)
    assert sorted(found(ctx)) == sorted(ODD)


def test_a_name_that_is_not_utf_8(ctx, repos):
    name = b"caf\xe9".decode("utf-8", "surrogateescape")
    repos.write(repos.clone, {name: "mine"})
    repos.git(repos.clone, "add", "-A")
    repos.release(name)
    assert found(ctx) == [name]


def test_the_clones_index_is_left_alone(ctx, repos):
    """An update may run at the same moment; git's lock on the index would stop its pull."""
    repos.edit("a")
    repos.release("a")
    before = (repos.clone / ".git" / "index").read_bytes()
    os.utime(repos.clone / "b", (1, 1))  # which `git status` would note in the index
    assert found(ctx) == ["a"]
    assert (repos.clone / ".git" / "index").read_bytes() == before
    (repos.clone / ".git" / "index.lock").touch()
    assert found(ctx) == ["a"]


# --- the change ----------------------------------------------------------------------------

KIND = "edits-aside"
MESSAGE = "embeddington: set aside 2026-12-05T12:00:00+00:00"


def preview(ctx):
    return edits_change.EditsAside().preview(ctx, {})


def approved(ctx):
    """Propose the change, and approve it as a person at a terminal does."""
    asked = pending.propose(ctx, KIND, {}, why="")
    return pending.apply_prepared(ctx, pending.prepare_approval(ctx, asked.id))


@pytest.fixture
def person(repos, ctx_factory):
    return ctx_factory(run=run, env=repos.bare, interactive=True)


def test_the_preview_names_the_files_and_what_stays(ctx, repos):
    repos.edit("a", "b", "c")
    repos.release("a", "b")
    shown = preview(ctx)
    assert shown.before[:3] == [
        "Your edits in 2 files that the new version changes too:",
        "- a",
        "- b",
    ]
    assert "- c" not in shown.before
    assert shown.after == [
        "Those 2 files are as the installed version has them.",
        "Your other edits and files stay as they are.",
    ]
    assert MESSAGE in shown.steps[0]
    assert MESSAGE in shown.backup
    assert shown.undo == (
        f"git -C {repos.clone} stash pop puts them back. It takes the newest entry: if you have "
        "stashed something since, git stash list shows which is which. If the update changed the "
        "same lines, git marks both and keeps the entry: edit the file, then run git add on it."
    )
    assert repos.status() == ["M a", "M b", "M c"]
    assert repos.stashes() == []


def test_the_preview_says_that_other_staged_edits_are_copied(person, repos):
    """`git stash push` with names saves all that is staged, also what stays in the clone."""
    repos.edit("a", "c")
    repos.git(repos.clone, "add", "a")
    repos.release("a")
    copied = "git's stash also gets a copy of your other staged edits."
    assert copied not in preview(person).after
    repos.git(repos.clone, "add", "c")
    assert preview(person).after[-1] == copied
    approved(person)
    assert repos.git(repos.clone, "show", "stash@{0}:c") == "mine\n2\n3"
    assert repos.status() == ["M  c"]


def test_the_preview_names_twenty_files_at_most(ctx, repos):
    names = [f"n{i:02}" for i in range(23)]
    repos.write(repos.origin, {name: "1\n2\n" for name in names})
    repos.commit(repos.origin)
    repos.pull()
    repos.edit(*names)
    repos.release(*names)
    shown = preview(ctx).before
    assert shown[0] == "Your edits in 23 files that the new version changes too:"
    assert shown[1:21] == [f"- {name}" for name in names[:20]]
    assert shown[21] == "…and 3 more"


def test_one_file_is_one_file(ctx, repos):
    repos.edit("a")
    repos.release("a")
    shown = preview(ctx)
    assert shown.before[0] == "Your edits in 1 file that the new version changes too:"
    assert shown.after[0] == "That file is as the installed version has it."


def test_names_are_shown_as_plain_text(ctx, repos):
    repos.edit(*ODD)
    repos.release(*ODD)
    pending.render(ctx.console, preview(ctx))
    said = ctx.console.file.getvalue()
    assert "- [red]b[/red]\n" in said
    assert "- two ⏎ lines\n" in said


def test_a_name_that_is_not_utf_8_can_be_shown_and_set_aside(person, repos):
    name = b"caf\xe9".decode("utf-8", "surrogateescape")
    repos.write(repos.clone, {name: "mine"})
    repos.git(repos.clone, "add", "-A")
    repos.release(name)
    assert "- caf" in preview(person).before
    assert approved(person).status == "applied"
    assert repos.status() == []


def test_just_these_edits_go_and_come_back(person, repos):
    repos.edit("a", "c", *ODD)
    repos.write(repos.clone, {"mine.txt": "mine"})
    repos.git(repos.clone, "add", "c")
    repos.release("a", "b", *ODD)
    done = approved(person)
    assert done.result == (
        "Your edits in 7 files are set aside in git's stash. The next update can bring the new "
        "code."
    )
    assert repos.stashes() == [f"On main: {MESSAGE}"]
    assert repos.git(repos.clone, "log", "-1", "--format=%an %ae", "refs/stash") == (
        "embeddington embeddington@localhost"
    )
    assert repos.status() == ["M  c", "?? mine.txt"]
    repos.pull()
    assert (repos.clone / "a").read_text() == "1\n2\n3\nnew\n"
    repos.git(repos.clone, "stash", "pop", "-q")
    assert (repos.clone / "a").read_text() == "mine\n2\n3\nnew\n"
    assert (repos.clone / "c").read_text() == "mine\n2\n3\n"
    assert (repos.clone / "mine.txt").read_text() == "mine"


def test_staged_deleted_moved_and_added_files_are_set_aside_too(person, repos):
    repos.edit("a")
    repos.git(repos.clone, "add", "a")
    (repos.clone / "b").unlink()
    repos.git(repos.clone, "rm", "-q", "c")
    repos.git(repos.clone, "mv", "d/x", "y")
    repos.write(repos.clone, {"n": "mine"})
    repos.git(repos.clone, "add", "n")
    repos.release("a", "b", "c", "d/x", "n")
    approved(person)
    assert repos.status() == ["A  y"]
    assert repos.git(repos.clone, "show", "stash@{0}:n") == "mine"
    kept = repos.git(repos.clone, "ls-tree", "-r", "--name-only", "stash@{0}").splitlines()
    assert {"b", "c", "d/x"}.isdisjoint(kept)
    repos.pull()


def test_a_file_taken_out_of_the_index_only(person, repos):
    """``git rm --cached``: it is as published, so there is nothing to stash or to undo."""
    repos.git(repos.clone, "rm", "-q", "--cached", "a")
    repos.release("a")
    assert approved(person).result == "None of your edits keeps new code out any more."
    assert repos.stashes() == []
    repos.pull()


def test_nothing_in_the_way_any_more_is_done(person, repos):
    repos.edit("a", "c")
    repos.release("a")
    asked = pending.propose(person, KIND, {}, why="")
    repos.git(repos.clone, "restore", "a")
    with pytest.raises(SetupError) as caught:
        pending.prepare_approval(person, asked.id)
    assert (caught.value.code, caught.value.friendly[:12]) == ("EMB-82", "Already done")
    assert repos.stashes() == []


@pytest.mark.parametrize("again", ["a", "n22"])
def test_edits_made_after_the_preview_are_not_set_aside_unseen(person, repos, again):
    """Also in a file that the preview counted but didn't name."""
    names = ["a", *(f"n{i:02}" for i in range(23))]
    repos.write(repos.origin, {name: "1\n2\n" for name in names[1:]})
    repos.commit(repos.origin)
    repos.pull()
    repos.edit(*names)
    repos.release(*names)
    asked = pending.propose(person, KIND, {}, why="")
    prepared = pending.prepare_approval(person, asked.id)
    with (repos.clone / again).open("a") as out:
        out.write("more\n")
    with pytest.raises(SetupError) as caught:
        pending.apply_prepared(person, prepared)
    assert caught.value.code == "EMB-72"
    assert "changed while you were looking at it" in caught.value.friendly
    assert repos.stashes() == []


@pytest.mark.parametrize("staged", ["mine\n2\n3\n", "another"])
def test_what_is_staged_after_the_preview_is_not_set_aside_unseen(person, repos, staged):
    repos.edit("a")
    repos.release("a")
    asked = pending.propose(person, KIND, {}, why="")
    prepared = pending.prepare_approval(person, asked.id)
    repos.write(repos.clone, {"a": staged})
    repos.git(repos.clone, "add", "a")
    repos.write(repos.clone, {"a": "mine\n2\n3\n"})
    with pytest.raises(SetupError) as caught:
        pending.apply_prepared(person, prepared)
    assert caught.value.code == "EMB-72"
    assert repos.stashes() == []


def test_a_pull_that_starts_right_after_the_stash_does_not_make_it_a_failure(repos, ctx_factory):
    """It writes the files before the index, and until then they look edited."""

    def racing(cmd, **how):
        done = run(cmd, **how)
        if "push" in cmd:
            repos.edit("a")
        return done

    ctx = ctx_factory(run=racing, env=repos.bare, interactive=True)
    repos.edit("a")
    repos.release("a")
    assert approved(ctx).result.startswith("Your edits in 1 file are set aside")


def test_a_newer_version_alone_does_not_change_the_question(ctx, repos):
    """Else a no to it would be asked again after every release."""
    repos.edit("a")
    repos.release("a")
    first = preview(ctx).before
    repos.release("a", "b")
    assert preview(ctx).before == first


def test_what_the_news_found_counts_when_it_is_newer(ctx, repos):
    repos.edit("a", "b")
    repos.release("a")
    assert found(ctx) == ["a"]
    repos.release("b", fetch=False)
    code_news.look(ctx)
    assert found(ctx) == ["a", "b"]
    repos.release("c")
    repos.git(repos.clone, "restore", "b")
    repos.edit("c")
    assert found(ctx) == ["a", "c"]


# --- where it can't help -------------------------------------------------------------------

CANT = "Your own edits keep new code out, and they can't be set aside: "


def way_out(ctx):
    with pytest.raises(SetupError) as caught:
        preview(ctx)
    return caught.value.fix


def refused(ctx):
    """The one sentence the change says instead of a preview, less the command after it."""
    said = set()
    for ask in (edits_change.EditsAside().preview, edits_change.EditsAside().is_done):
        with pytest.raises(SetupError) as caught:
            ask(ctx, {})
        assert caught.value.code == "EMB-72"
        said.add(caught.value.friendly)
    (sentence,) = said
    return sentence.removesuffix(f" `git -C {ctx.repo_root} status` shows more.")


def in_the_way_of(repos):
    repos.edit("a")
    repos.release("a")


def test_not_on_a_branch(ctx, repos):
    in_the_way_of(repos)
    repos.git(repos.clone, "checkout", "-q", "--detach")
    assert refused(ctx) == "This clone isn't on a branch, so an update can't bring new code."
    assert way_out(ctx).startswith("Get this folder back on the published branch, then run `")


def test_on_a_branch_of_their_own(ctx, repos):
    in_the_way_of(repos)
    repos.git(repos.clone, "checkout", "-q", "-b", "mine")
    assert refused(ctx) == (
        "This clone is on the branch mine, which follows no published branch, so an update "
        "can't bring new code."
    )


def test_commits_of_their_own(ctx, repos):
    repos.edit("b")
    repos.commit(repos.clone)
    in_the_way_of(repos)
    assert refused(ctx).endswith(
        "is out, but this clone has commits the published branch doesn't have, so an update "
        "can't bring it."
    )


def test_a_folder_that_git_cannot_read(ctx, repos):
    (repos.clone / ".git").rename(repos.clone / "not-git")
    assert refused(ctx) == "git can't read this folder, so an update can't bring new code."
    assert way_out(ctx).startswith("Get git to work here, then run `")


def test_a_merge_that_is_not_finished(ctx, repos):
    git = repos.git
    git(repos.clone, "checkout", "-q", "-b", "side")
    repos.edit("b")
    repos.commit(repos.clone)
    git(repos.clone, "checkout", "-q", "main")
    git(repos.clone, "merge", "-q", "--no-ff", "--no-commit", "side")
    in_the_way_of(repos)
    assert refused(ctx) == (
        "A merge or cherry-pick in this clone isn't finished, so an update can't bring new code."
    )


def test_a_cherry_pick_that_is_not_finished(ctx, repos):
    in_the_way_of(repos)
    repos.git(repos.clone, "update-ref", "CHERRY_PICK_HEAD", "HEAD")
    assert "cherry-pick" in refused(ctx)


def test_files_that_git_could_not_merge(ctx, repos):
    """As a `stash pop` leaves them when the update changed the same lines."""
    repos.edit("a")
    repos.git(repos.clone, "stash", "-q")
    repos.write(repos.origin, {"a": "theirs\n2\n3\n"})
    repos.commit(repos.origin)
    repos.pull()
    run(["git", "-C", str(repos.clone), "stash", "pop"], env=repos.env)
    assert "UU a" in repos.status()
    said = "git still counts a as unsettled, so an update can't bring new code."
    assert refused(ctx) == said  # git pull says no even when nothing newer is out
    repos.edit("b")
    repos.release("b")
    assert refused(ctx) == said
    assert way_out(ctx).startswith(f"Edit it, run `git -C {repos.clone} add a`, then run `")


@pytest.mark.parametrize("state", ["MM a", "MD a", "AM n"])
def test_a_staged_version_that_differs_from_the_one_in_the_folder(ctx, repos, state):
    """`git stash pop` brings back only the one in the folder."""
    name = state[3:]
    repos.write(repos.clone, {name: "staged"})
    repos.git(repos.clone, "add", name)
    repos.write(repos.clone, {name: "in the folder"})
    if state[1] == "D":
        (repos.clone / name).unlink()
    repos.release(name)
    assert repos.status() == [state]
    assert refused(ctx) == (
        f"{CANT}the staged version of {name} differs from the one in the folder."
    )
    add = f"git -C {repos.clone} add {name}"
    assert way_out(ctx).startswith(f"Run `{add}` or unstage it, then run `")


@pytest.mark.parametrize("name", ["n", "elsewhere"])
def test_a_file_that_was_only_announced_to_git(ctx, repos, name):
    """``git add -N``: no stash works then, wherever the file is."""
    repos.edit("a")
    repos.write(repos.clone, {name: "mine"})
    repos.git(repos.clone, "add", "-N", name)
    repos.release("a", "n")
    assert refused(ctx) == f"{CANT}{name} was only announced to git, with `git add -N`."
    assert way_out(ctx).startswith(f"Run `git -C {repos.clone} add {name}`, then run `")
    repos.git(repos.clone, "add", name)
    assert "a" in found(ctx)


@pytest.mark.parametrize("place", ["folder", "empty folder", "link", "file above", "link above"])
def test_something_else_in_a_files_place(ctx, repos, place):
    """To write the file, git would delete a folder there with all it ignores in it."""
    repos.write(repos.origin, {".gitignore": "*.log\n/d\n"})
    repos.commit(repos.origin)
    repos.pull()
    repos.edit("a")
    name = "d/x" if "above" in place else "b"
    (repos.clone / name).unlink()
    if "above" in place:
        (repos.clone / "d").rmdir()
    if place == "file above":
        repos.write(repos.clone, {"d": "mine"})
    elif place == "link":
        (repos.clone / "b").symlink_to(repos.clone / "c")
    elif place == "link above":
        (repos.clone / "d").symlink_to(repos.home)
    else:
        (repos.clone / "b").mkdir()
    if place == "folder":
        repos.write(repos.clone, {"b/mine.log": "mine"})
    repos.release("a", name)
    assert refused(ctx) == f"{CANT}something else stands where {name} was."
    assert way_out(ctx).startswith("Move it out of the way, then run `")


@pytest.mark.parametrize("on_path", [False, True])
def test_the_commands_work_in_this_persons_terminal(repos, ctx_factory, monkeypatch, on_path):
    """What counts is the PATH of the person, which this process may not share."""
    monkeypatch.setattr(path_shim, "_shell_finds_us", lambda env: "FINDS_US" in env)
    env = {**repos.bare, **({"FINDS_US": "1"} if on_path else {})}
    ctx = ctx_factory(run=run, env=env, interactive=True)
    name = "embeddington" if on_path else path_shim.own_command()
    propose = f"{name} propose {KIND}"
    with pytest.raises(SetupError) as caught:
        pending.propose(ctx, KIND, {"file": "a"}, why="")
    assert caught.value.fix.endswith(propose) and caught.value.fix_command == propose
    in_the_way_of(repos)
    (repos.clone / ".git" / "index.lock").touch()
    assert failed(ctx).fix_command == propose
    (repos.clone / ".git" / "index.lock").unlink()
    repos.git(repos.clone, "checkout", "-q", "--detach")
    assert way_out(ctx).endswith(f"then run `{name} update`.")


@pytest.mark.parametrize(
    ("theirs", "mine"), [("new", "new"), ("new/file", "new"), ("new", "new/file")]
)
def test_an_untracked_file_where_a_new_one_goes(ctx, repos, theirs, mine):
    """The pull would stop there next, so setting the edits aside brings nothing."""
    repos.edit("a")
    repos.write(repos.clone, {mine: "mine"})
    repos.release("a", theirs)
    assert refused(ctx) == (
        f"The new version has a file where you have one that git doesn't track: {mine}."
    )


def test_a_folder_in_a_files_place(ctx, repos):
    repos.edit("a")
    (repos.clone / "b").unlink()
    repos.write(repos.clone, {"b/mine": "mine"})
    repos.release("a", "b")
    assert "b/mine" in refused(ctx)


def test_it_takes_no_params(ctx, repos):
    in_the_way_of(repos)
    with pytest.raises(SetupError) as caught:
        pending.propose(ctx, KIND, {"file": "a"}, why="")
    assert "takes no settings, but got: file" in caught.value.friendly


# --- a stash that fails --------------------------------------------------------------------


def failed(ctx):
    with pytest.raises(SetupError) as caught:
        approved(ctx)
    assert caught.value.code == "EMB-82"
    (row,) = pending.list_proposals(ctx, include_resolved=True)
    assert row.status == "failed"
    return caught.value


CLOSE = "Close any other git command in this clone, then propose the change again."


@pytest.mark.parametrize("deleted", [False, True])
def test_a_stash_while_another_git_command_runs(person, repos, deleted):
    """`git restore` names the lock; `git stash` does so only in newer versions of git."""
    repos.edit("a")
    if deleted:
        repos.git(repos.clone, "rm", "-q", "b")
    repos.release("a", "b")
    before = repos.status()
    (repos.clone / ".git" / "index.lock").touch()
    err = failed(person)
    (repos.clone / ".git" / "index.lock").unlink()
    assert "Your edits are still in place." in err.friendly and err.fix == CLOSE
    named = "Unable to create" in err.friendly
    assert named or (not deleted and "didn't say why" in err.friendly)
    assert repos.status() == before
    assert repos.stashes() == []


@pytest.mark.parametrize("deleted", [False, True])
def test_a_stash_that_git_refuses(repos, ctx_factory, deleted):
    said = "error: \x1b[31mno room\x1b[0m left\n"

    def answer(cmd):
        return RunResult(1, "", said) if "stash" in cmd else None

    ctx = ctx_factory(run=watched([], answer), env=repos.bare, interactive=True)
    repos.edit("a")
    if deleted:
        repos.git(repos.clone, "rm", "-q", "b")
    repos.release("a", "b")
    before = repos.status()
    err = failed(ctx)
    assert err.friendly == (
        "git couldn't set your edits aside: error: [31mno room[0m left. Your edits are still in "
        "place."
    )
    assert err.fix == "Settle what git says, then propose the change again."
    assert (err.evidence.command, err.evidence.exit_code) == ("git stash push", 1)
    assert repos.status() == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
def test_a_stash_that_fails_halfway_is_put_back(person, repos):
    """git keeps the entry and empties the files it can: `a` would be gone from the clone."""
    repos.edit("a", "d/x")
    repos.git(repos.clone, "add", "a")
    (repos.clone / "b").unlink()
    repos.git(repos.clone, "rm", "-q", "c")
    repos.release("a", "b", "c", "d/x")
    before, text = repos.status(), (repos.clone / "a").read_text()
    (repos.clone / "d").chmod(0o555)
    try:
        err = failed(person)
    finally:
        (repos.clone / "d").chmod(0o755)
    assert repos.status() == before
    assert (repos.clone / "a").read_text() == text
    assert "Permission denied" in err.friendly
    assert "Your edits are still in place; git's stash has a copy." in err.friendly
    assert repos.stashes() == [f"On main: {MESSAGE}"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
def test_a_stash_that_fails_halfway_and_cannot_be_put_back(repos, ctx_factory):
    def answer(cmd):
        return RunResult(1, "", "no") if "restore" in cmd else None

    ctx = ctx_factory(run=watched([], answer), env=repos.bare, interactive=True)
    repos.edit("d/x", "a")
    repos.release("a", "d/x")
    (repos.clone / "d").chmod(0o555)
    try:
        err = failed(ctx)
    finally:
        (repos.clone / "d").chmod(0o755)
    assert "still in place" not in err.friendly
    assert err.friendly.endswith("Some of your edits are only in git's stash now.")
    assert err.fix_command == f"git -C {repos.clone} stash show -p"


# --- the news that finds them --------------------------------------------------------------


def test_the_news_counts_the_edits_that_stop_the_version_that_is_out(ctx, repos):
    assert code_news.look(ctx).edits == 0
    repos.edit("a", "b", "c")
    repos.release("a", "b", fetch=False)
    news = code_news.look(ctx)
    assert (news.waiting, news.edits) == (True, 2)


def test_the_news_counts_no_edits_that_the_update_would_not_offer_to_move(ctx, repos):
    repos.edit("a")
    repos.release("b", fetch=False)
    assert code_news.look(ctx).edits == 0
    repos.write(repos.clone, {"new": "mine"})
    repos.release("a", "new", fetch=False)
    assert code_news.look(ctx).edits == 0


# --- the update that finds them ------------------------------------------------------------

SAID = "keep new code out. Your data is still updated."


@pytest.fixture
def update(ctx, monkeypatch):
    """A nightly update with the real pull, the real look at the clone and the real queue."""
    return updater(ctx, monkeypatch)


def updater(ctx, monkeypatch):
    """What `update` gives, for a context of one's own."""
    monkeypatch.setattr(cli, "_engine_context", lambda *_a: ctx)

    def updating(*, on_receipt=None, **more):
        real = cli._production_deps(ctx.repo_root, SimpleNamespace(yes=True), git)
        deps = make_deps(Recorder(state=InstallState(True, True, True, True, True, True)))
        asks = ("git_pull", "own_edits", "left_behind", "finish_halfway", "settle_halfway")
        for name in (*asks, "git_head", "propose", "waiting", "withdraw"):
            deps[name] = real[name]
        deps |= more
        deps["cron_present"] = lambda: True
        out = Console(file=io.StringIO(), width=1000)
        argv = ["--update", "--yes"]
        how = {"input_fn": lambda: "", "on_receipt": on_receipt}
        assert cli.main(argv, console=out, deps=deps, **how) == 0
        return out.file.getvalue()

    def git(cmd, **how):
        return run(cmd, **{**how, "env": ctx.env})

    return updating


def waiting(ctx):
    return [p.id for p in pending.list_proposals(ctx) if p.kind == KIND]


def test_an_update_offers_it_once_and_the_next_one_brings_the_code(update, person, repos):
    repos.edit("a", "c")
    repos.release("a", fetch=False)
    first, second = update(), update()
    (asked,) = waiting(person)
    for text in (first, second):
        assert f"Your own edits in 1 file {SAID}" in text
        assert f"approve {asked}" in text and "Waiting for you" in text
    # The run itself changed nothing.
    assert repos.status() == ["M a", "M c"] and repos.stashes() == []
    pending.apply_prepared(person, pending.prepare_approval(person, asked))
    text = update()
    assert "git pull failed" not in text and "Your own edits" not in text
    assert (repos.clone / "a").read_text() == "1\n2\n3\nnew\n"
    assert repos.status() == ["M c"] and waiting(person) == []


def test_a_no_stands_until_other_edits_are_in_the_way(update, person, repos):
    repos.edit("a", "b")
    repos.release("a", fetch=False)
    update()
    (asked,) = waiting(person)
    pending.reject(person, asked)
    repos.release("a", "c", fetch=False)  # a newer version, the same edits
    text = update()
    assert text.count(f"Your own edits in 1 file {SAID}") == 1
    assert "EMB-38" not in text and waiting(person) == []
    repos.release("b", fetch=False)
    assert f"Your own edits in 2 files {SAID}" in update()
    (again,) = waiting(person)
    assert again != asked


def test_an_update_that_works_takes_the_offer_back(update, person, repos):
    """Somebody undid the edit, or stashed it by hand: nothing keeps new code out now."""
    repos.edit("a")
    repos.release("a", fetch=False)
    update()
    (asked,) = waiting(person)
    repos.git(repos.clone, "restore", "a")
    text = update()
    assert "git pull failed" not in text and "Waiting for you" not in text
    assert waiting(person) == []
    old = pending.get(person, asked)
    assert (old.status, old.result) == ("withdrawn", "withdrawn: nothing keeps new code out now")
    # It was no "no": the same edit is asked about again.
    repos.edit("a")
    repos.release("a", fetch=False)
    update()
    assert len(waiting(person)) == 1


def test_the_offer_names_the_files_of_the_newest_version(update, person, repos):
    repos.edit("a", "b")
    repos.release("a", fetch=False)
    update()
    (asked,) = waiting(person)
    repos.release("b", fetch=False)
    assert f"Your own edits in 2 files {SAID}" in update()
    assert waiting(person) == [asked]
    shown = pending.get(person, asked).preview["before"]
    assert shown[:3] == [
        "Your edits in 2 files that the new version changes too:",
        "- a",
        "- b",
    ]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
def test_an_offer_that_cannot_be_taken_back_does_not_stop_the_update(update, person, repos):
    repos.edit("a")
    repos.release("a", fetch=False)
    update()
    repos.git(repos.clone, "restore", "a")
    folder = person.state_dir() / "pending"
    folder.chmod(0o500)
    try:
        text = update()
    finally:
        folder.chmod(0o700)
    assert "Data:" in text and len(waiting(person)) == 1


@pytest.mark.parametrize("why", ["no upstream", "own commits", "untracked too", "untracked"])
def test_what_else_stops_a_pull_is_said_and_not_blamed_on_edits(update, person, repos, why):
    if why != "untracked":
        repos.edit("a")
    if why == "no upstream":
        repos.release("a")
        repos.git(repos.clone, "branch", "-q", "--unset-upstream")
    elif why == "own commits":
        repos.edit("b")
        repos.git(repos.clone, "commit", "-q", "-m", "mine", "b")
        repos.release("a", fetch=False)
    else:
        repos.write(repos.clone, {"new": "mine"})
        repos.release("a", "new", fetch=False)
    text = update()
    news = code_news.look(person)
    assert f"git pull failed: {news.reason}" in text and "Your data is still updated." in text
    assert news.reason in code_news.told(asdict(news), get_it="embeddington update")
    assert "local changes?" not in text and news.edits == 0
    assert "Your own edits" not in text and waiting(person) == []


def test_offline_nothing_here_is_blamed(update, person, repos):
    """Not even the edits that will stop the version which the news found earlier."""
    repos.edit("a")
    repos.release("a")
    assert found(person) == ["a"]
    repos.origin.rename(repos.origin.with_name("gone"))
    text = update()
    assert "git pull failed (local changes?) — updating what I can." in text
    assert "Your own edits" not in text and waiting(person) == []


@pytest.mark.parametrize("offline_before", [False, True])
def test_after_a_pop_that_conflicts_the_update_says_what_is_left(
    update, person, repos, offline_before
):
    """The way the docs describe, up to the `git add` that is easy to forget."""
    repos.edit("a")
    repos.write(repos.origin, {"a": "theirs\n2\n3\n"})
    repos.commit(repos.origin)
    update()
    approved(person)
    assert "git pull failed" not in update()
    if offline_before:  # git keeps no FETCH_HEAD then
        gone = repos.origin.rename(repos.origin.with_name("gone"))
        update()
        gone.rename(repos.origin)
    run(["git", "-C", str(repos.clone), "stash", "pop"], env=repos.env)
    repos.write(repos.clone, {"a": "settled\n2\n3\n"})
    said = "git still counts a as unsettled, so an update can't bring new code."
    assert code_news.look(person).reason.startswith(said)
    repos.release("b", fetch=False)
    text, news = update(), code_news.look(person)
    assert f"git pull failed: {said}" in text and f"`git -C {repos.clone} add a`" in text
    assert "abort" not in text and news.waiting and news.reason in text
    repos.git(repos.clone, "add", "a")
    assert "git pull failed" not in update()
    assert (repos.clone / "a").read_text() == "settled\n2\n3\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
def test_an_offer_that_cannot_be_kept_does_not_stop_the_update(update, person, repos):
    repos.edit("a")
    repos.release("a", fetch=False)
    folder = person.state_dir() / "pending"
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o500)
    try:
        text = update()
    finally:
        folder.chmod(0o700)
    assert text.count(f"Your own edits in 1 file {SAID}") == 1
    assert "approve" not in text and "Data:" in text


@pytest.mark.parametrize("newer", ["a", "b"])
@pytest.mark.parametrize("setting", ["pull.rebase", "branch.main.rebase"])
def test_somebody_whose_git_rebases_on_a_pull(update, person, repos, setting, newer):
    """git then refuses a pull with any edit in the clone, before it fetches."""
    repos.git(repos.clone, "config", "--global", setting, "true")
    repos.edit("a")
    repos.release(newer, fetch=False)
    text = update()
    if newer == "a":
        assert f"Your own edits in 1 file {SAID}" in text and len(waiting(person)) == 1
    else:
        assert "git pull failed" not in text and waiting(person) == []
        assert (repos.clone / "b").read_text().endswith("new\n")
    assert repos.status() == ["M a"]


XCRUN = "xcrun: error: invalid active developer path (/Library/Developer/CommandLineTools)"


@pytest.fixture
def broken_git(ctx_factory, repos, monkeypatch):
    """An install after a pull that failed, whose every git command gives this answer."""

    def make(answer):
        def git(_cmd, **_how):
            return answer

        ctx = ctx_factory(run=git, env=repos.bare, platform="darwin")
        monkeypatch.setattr(cli, "_engine_context", lambda *_a: ctx)
        real = cli._production_deps(ctx.repo_root, SimpleNamespace(yes=True), git)
        record = {"at": datetime.now(timezone.utc).isoformat(), "pull": "failed"}
        up = InstallState(True, True, True, True, True, True)
        deps = make_deps(Recorder(state=up, update_record=record))
        deps["own_edits"], deps["git_pull"] = real["own_edits"], real["git_pull"]
        return ctx, deps

    return make


NO_GIT = RunResult(127, "", "command not found: git")


def test_status_without_git(broken_git):
    ctx, deps = broken_git(NO_GIT)
    doc = status.collect_status(
        deps, run=ctx.run, repo_root=ctx.repo_root, env=ctx.env, home=ctx.home, platform="linux"
    )
    assert doc["updates"]["code_stuck"] == "other"


@pytest.mark.parametrize("argv", [[], ["--start", "--yes"], ["--uninstall"], ["--update", "--yes"]])
def test_the_wizard_without_git(broken_git, argv):
    _ctx, deps = broken_git(NO_GIT)
    out = Console(file=io.StringIO(), width=1000)
    assert cli.main(argv, console=out, deps=deps, input_fn=lambda: "q") == 0
    assert "EMB-11" not in out.file.getvalue()


@pytest.mark.parametrize("argv", [["--start", "--yes"], ["--update", "--yes"]])
def test_the_wizard_with_a_git_that_cannot_run(broken_git, argv):
    """Neither the clone nor an edit is blamed."""
    _ctx, deps = broken_git(RunResult(1, "", XCRUN))
    out = Console(file=io.StringIO(), width=1000)
    assert cli.main(argv, console=out, deps=deps, input_fn=lambda: "q") == 0
    text = out.file.getvalue()
    assert text.count(f"git can't run (\"{XCRUN}\"), so an update can't bring new code.") == 1
    assert "Try `xcode-select --install`. Get git to work here, then run `" in text
    assert "isn't on a branch" not in text and "local changes" not in text


class Other(edits_change.EditsAside):
    kind = "another"


def test_the_change_that_waits_is_the_one_about_the_edits(person, repos, monkeypatch):
    monkeypatch.setitem(changes.REGISTRY, "another", Other())
    assert cli._own_edits(person) == (0, None, None)
    repos.edit("a", "b")
    repos.release("a", "b")
    pending.propose(person, "another", {}, why="")
    assert cli._own_edits(person) == (2, None, None)
    asked = pending.propose(person, KIND, {}, why="")
    assert cli._own_edits(person) == (2, asked.id, None)
    repos.git(repos.clone, "checkout", "-q", "--detach")
    count, there, why = cli._own_edits(person)
    assert (count, there) == (0, None) and why.startswith("This clone isn't on a branch, so ")
    assert why.endswith(f"then run `{path_shim.person_command('update', env=person.env)}`.")


def test_edits_that_the_update_does_not_touch_stop_nothing(update, person, repos):
    repos.edit("a")
    repos.write(repos.clone, {"n": "mine"})
    repos.git(repos.clone, "add", "-N", "n")
    repos.release("b", fetch=False)
    assert code_news.look(person).reason is None
    text = update()
    assert "git pull failed" not in text and waiting(person) == []
    assert repos.status() == ["M a", "A n"]
    assert (repos.clone / "b").read_text().endswith("new\n")


def test_a_program_gets_a_run_that_waits_for_a_person(update, person, repos):
    """Not a failed one, although a card was shown: a failed run's cards are journaled."""
    from installer.engine import cards

    repos.edit("a")
    repos.release("a", fetch=False)
    with cards.collected() as raised:
        assert "EMB-38" in update()
    assert raised == []
