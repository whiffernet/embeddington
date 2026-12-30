"""Edits that keep new code out, and setting them aside, in real git repositories.

They are those of the news' tests: a published repository and a shallow clone of it in
``tmp_path``. Nothing here stashes in the clone the tests run from.
"""

import io
import os
from types import SimpleNamespace

import pytest
from rich.console import Console

from installer import cli
from installer.engine import code_news, edits_change, pending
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


def found(repos):
    return edits_change.in_the_way(run, repos.clone, "@{upstream}", env=repos.bare)


# --- the files in the way ------------------------------------------------------------------


def test_only_an_edited_file_that_the_new_version_changes_too(repos):
    repos.edit("a", "b")
    repos.write(repos.clone, {"mine.txt": "mine"})
    repos.release("a", "c")
    assert found(repos) == ["a"]


def test_nothing_is_edited_or_nothing_is_new(repos):
    repos.edit("a")
    assert found(repos) == []
    repos.git(repos.clone, "restore", "a")
    repos.release("a")
    assert found(repos) == []


def test_staged_deleted_moved_and_added_files(repos):
    repos.edit("a", "code.py")
    repos.git(repos.clone, "add", "a", "code.py")
    repos.write(repos.clone, {"code.py": "one"})  # as published, but another one is staged
    (repos.clone / "b").unlink()
    repos.git(repos.clone, "rm", "-q", "c")
    repos.git(repos.clone, "mv", "d/x", "d/y")
    repos.write(repos.clone, {"n": "mine"})
    repos.git(repos.clone, "add", "n")
    repos.git(repos.clone, "config", "status.renames", "copies")
    repos.release("a", "b", "c", "d/x", "n", "code.py")
    assert sorted(found(repos)) == ["a", "b", "c", "code.py", "d/x", "n"]


def test_names_as_they_are(repos):
    repos.edit(*ODD)
    repos.release(*ODD)
    assert sorted(found(repos)) == sorted(ODD)


def test_a_name_that_is_not_utf_8(repos):
    name = b"caf\xe9".decode("utf-8", "surrogateescape")
    repos.write(repos.clone, {name: "mine"})
    repos.git(repos.clone, "add", "-A")
    repos.release(name)
    assert found(repos) == [name]


def test_the_clones_index_is_left_alone(repos):
    """An update may run at the same moment; git's lock on the index would stop its pull."""
    repos.edit("a")
    repos.release("a")
    before = (repos.clone / ".git" / "index").read_bytes()
    os.utime(repos.clone / "b", (1, 1))  # which `git status` would note in the index
    assert found(repos) == ["a"]
    assert (repos.clone / ".git" / "index").read_bytes() == before
    (repos.clone / ".git" / "index.lock").touch()
    assert found(repos) == ["a"]


def test_a_folder_that_git_cannot_read(repos):
    (repos.clone / ".git").rename(repos.clone / "not-git")
    assert found(repos) == []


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
        f"git -C {repos.clone} stash pop puts them back. If the update changed the same lines, "
        "git marks both and keeps the stash."
    )
    assert repos.status() == ["M a", "M b", "M c"]
    assert repos.stashes() == []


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
    assert edits_change.to_set_aside(ctx) == ["a"]
    repos.release("b", fetch=False)
    code_news.look(ctx)
    assert edits_change.to_set_aside(ctx) == ["a", "b"]
    repos.release("c")
    repos.git(repos.clone, "restore", "b")
    repos.edit("c")
    assert edits_change.to_set_aside(ctx) == ["a", "c"]


# --- where it can't help -------------------------------------------------------------------


def refused(ctx):
    """The one sentence the change says instead of a preview, less the command after it."""
    assert edits_change.to_set_aside(ctx) == []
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
    assert refused(ctx) == (
        "This clone has commits the published branch doesn't have, so an update can't bring "
        "new code."
    )


def test_a_merge_that_is_not_finished(ctx, repos):
    git = repos.git
    git(repos.clone, "checkout", "-q", "-b", "side")
    repos.edit("b")
    repos.commit(repos.clone)
    git(repos.clone, "checkout", "-q", "main")
    git(repos.clone, "merge", "-q", "--no-ff", "--no-commit", "side")
    in_the_way_of(repos)
    assert refused(ctx) == (
        "A merge or cherry-pick in this clone isn't finished, so git can't set your edits aside."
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
    repos.edit("b")
    repos.release("b")
    assert refused(ctx) == (
        "A merge or cherry-pick in this clone isn't finished, so git can't set your edits aside."
    )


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


def test_a_stash_that_fails_without_a_word(person, repos):
    repos.edit("a")
    repos.git(repos.clone, "rm", "-q", "b")
    repos.release("a", "b")
    before = repos.status()
    (repos.clone / ".git" / "index.lock").touch()
    err = failed(person)
    (repos.clone / ".git" / "index.lock").unlink()
    assert "Your edits are still in place." in err.friendly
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
    assert (err.evidence.command, err.evidence.exit_code) == ("git stash push", 1)
    assert repos.status() == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
def test_a_stash_that_fails_halfway_is_put_back(person, repos):
    """git keeps the entry and empties the files it can: `a` would be gone from the clone."""
    repos.edit("a")
    repos.git(repos.clone, "add", "a")
    repos.edit("d/x", "a")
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


def test_putting_back_deletes_nothing_that_git_ignores(person, repos):
    """Here `git restore` would delete the folder that stands where the file was."""
    repos.write(repos.origin, {".gitignore": "*.log\n"})
    repos.commit(repos.origin)
    repos.pull()
    repos.edit("a")
    (repos.clone / "b").unlink()
    repos.write(repos.clone, {"b/mine.log": "mine"})
    repos.release("a", "b")
    before = repos.status()
    err = failed(person)
    assert "Your edits are still in place" in err.friendly
    assert (repos.clone / "b" / "mine.log").read_text() == "mine"
    assert repos.status() == before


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
    monkeypatch.setattr(cli, "_engine_context", lambda *_a: ctx)

    def updating():
        real = cli._production_deps(ctx.repo_root, SimpleNamespace(yes=True), git)
        deps = make_deps(Recorder(state=InstallState(True, True, True, True, True, True)))
        for name in ("git_pull", "own_edits", "propose", "waiting"):
            deps[name] = real[name]
        deps["cron_present"] = lambda: True
        out = Console(file=io.StringIO(), width=1000)
        argv = ["--update", "--yes"]
        assert cli.main(argv, console=out, deps=deps, input_fn=lambda: "") == 0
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


@pytest.mark.parametrize("why", ["offline", "no upstream", "own commits", "untracked too"])
def test_what_else_stops_a_pull_is_not_blamed_on_edits(update, person, repos, why):
    repos.edit("a")
    if why == "offline":
        repos.release("a", fetch=False)
        repos.origin.rename(repos.origin.with_name("gone"))
    elif why == "no upstream":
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
    assert "git pull failed (local changes?) — updating what I can." in text
    assert "Your own edits" not in text and waiting(person) == []


def test_offline_too_the_edits_that_stopped_the_last_pull_are_named(update, person, repos):
    repos.edit("a")
    repos.release("a", fetch=False)
    update()
    repos.origin.rename(repos.origin.with_name("gone"))
    assert f"Your own edits in 1 file {SAID}" in update()
    assert len(waiting(person)) == 1


def test_edits_that_the_update_does_not_touch_stop_nothing(update, person, repos):
    repos.edit("a")
    repos.release("b", fetch=False)
    text = update()
    assert "git pull failed" not in text and waiting(person) == []
    assert repos.status() == ["M a"]
    assert (repos.clone / "b").read_text().endswith("new\n")


def test_a_program_gets_a_run_that_waits_for_a_person(update, person, repos):
    """Not a failed one, although a card was shown: a failed run's cards are journaled."""
    from installer.engine import cards

    repos.edit("a")
    repos.release("a", fetch=False)
    with cards.collected() as raised:
        assert "EMB-38" in update()
    assert raised == []
