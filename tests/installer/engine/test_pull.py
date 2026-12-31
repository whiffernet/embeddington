"""The pull of an update looks first: with real git, in repositories of the test's own.

What `git pull` itself deletes without a word is in `LOST`. The same table runs through the
update's own step and through install.sh, which has to pull before this program is there.
"""

import fcntl
import hashlib
import itertools
import os
import re
import shlex
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from installer import cli
from installer.engine import code_news, edits_change, halfway, pending, pull
from installer.runner import RunResult, run
from tests.installer.engine.test_edits_change import updater, watched
from tests.installer.engine.test_halfway import NAMES, World
from tests.test_install_sh import _bash

STAGED = "The new version changes the place where you have a new file that you staged"
THERE = "The new version has a file where you have one that git doesn't track"
MINE = "my own words\n"
IGNORED = "*.ign\nign/\n.venv/\n"

# (what is there at first, what the new version changes, what the person has, what they stage)
FOLDER = ({"d/one": "1\n"}, {"d": "2\n"})
LOST = {
    "a staged new file in a folder that becomes a file": (*FOLDER, {"d/mine": MINE}, True),
    "a staged edit in it": (*FOLDER, {"d/one": MINE}, True),
    "one further down": (*FOLDER, {"d/e/f/mine": MINE}, True),
    "a staged file that git would ignore": (*FOLDER, {"d/a.ign": MINE}, True),
    "a staged file below one that the new version deletes": (
        {"d": "1\n"},
        {"d": None},
        {"d/mine": MINE},
        True,
    ),
    "a staged file below one that it moves": (
        {"d": "1\n"},
        {"d": None, "e": "1\n"},
        {"d/mine": MINE},
        True,
    ),
    "a folder that becomes a link": ({"d/one": "1\n"}, {"d": Path("same")}, {"d/mine": MINE}, True),
    "an ignored file in it": (*FOLDER, {"d/a.ign": MINE}, False),
    "an ignored file of the same name": ({}, {"a.ign": "2\n"}, {"a.ign": MINE}, False),
    "an ignored file that becomes a folder": ({}, {"a.ign/x": "2\n"}, {"a.ign": MINE}, False),
    "a folder with only ignored files": ({}, {"d": "2\n"}, {"d/a.ign": MINE}, False),
    "an ignored folder": ({}, {"ign": "2\n"}, {"ign/z": MINE}, False),
    "a file in an ignored folder": ({}, {"ign/z": "2\n"}, {"ign/z": MINE}, False),
}
LOST |= {
    f"staged, named {name!r}": (*FOLDER, {f"d/{name}": MINE}, True) for name in NAMES if name != "*"
}
LOST |= {
    f"in a folder named {name!r}": (
        {f"{name}+/one": "1\n"},
        {f"{name}+": "2\n"},
        {f"{name}+/m": MINE},
        True,
    )
    for name in NAMES
}
LOST |= {
    f"ignored, named {name!r}": ({}, {f"{name}.ign": "2\n"}, {f"{name}.ign": MINE}, False)
    for name in NAMES
}
FINE = {
    "a staged file elsewhere": (*FOLDER, {"e/mine": MINE, "b": MINE}, True),
    "a name that only starts like the folder": (*FOLDER, {"dd/mine": MINE, "d.txt": MINE}, True),
    "a staged file beside a changed one": ({"d/one": "1\n"}, {"d/one": "2\n"}, {"d/m": MINE}, True),
    "a staged file in a folder that goes": ({"d/one": "1\n"}, {"d/one": None}, {"d/m": MINE}, True),
    "an ignored file in a folder that goes": (
        {"d/one": "1\n"},
        {"d/one": None},
        {"d/a.ign": MINE},
        False,
    ),
    "an edit in a file that stays": (*FOLDER, {"b": MINE}, False),
    "ignored files elsewhere": (*FOLDER, {".venv/x": MINE, "sub/a.ign": MINE}, False),
    "what the new version has, staged": ({}, {"n": "2\n"}, {"n": "2\n"}, True),
}


@pytest.fixture
def repos(tmp_path):
    return World(tmp_path)


@pytest.fixture
def ctx(repos, ctx_factory):
    return ctx_factory(run=run, env=repos.bare, interactive=True)


@pytest.fixture
def update(ctx, monkeypatch):
    return updater(ctx, monkeypatch)


def mine(repos, files, *, stage=False):
    """Write what is the person's; git ignores some of these names in this clone."""
    (repos.clone / ".git" / "info" / "exclude").write_text(IGNORED)
    for name, text in files.items():
        path = repos.clone / name
        if path.parent.is_file():  # a folder of theirs in the place of a published file
            path.parent.unlink()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    if stage:
        repos.git(repos.clone, "--literal-pathspecs", "add", "-f", "--", *files)


def ready(repos, case):
    """Set a case of the tables up; the new version is out, and not fetched yet."""
    before, after, own, stage = case
    repos.version({"base": "1\n", **before})
    repos.pull()
    repos.version(after)
    mine(repos, own, stage=stage)
    return own


def kept(repos, own):
    return {name: (repos.clone / name).read_text() for name in own} == own


SAY = 'say() { printf "%s\\n" "$*"; }'


def by_script(repos, python=sys.executable):
    """What install.sh does in a clone that is there: ``(whether it worked, what it said)``."""
    asked = 'if newest_code "$CLONE"; then echo DONE; fi; echo "[$(true <&9 && echo open)]"'
    env = {**repos.bare, "CLONE": str(repos.clone), "PY": str(python)}
    said = _bash(["newest_code"], f"{{ {asked}; }} 2>&1 | cat -v", env=env, prelude=SAY)
    assert said.endswith("[]"), "it left its lock open"
    return "DONE" in said.splitlines(), said


# --- nothing of a person's is deleted --------------------------------------------------------


@pytest.mark.parametrize("name", LOST)
def test_an_update_names_the_file_and_brings_nothing(update, ctx, repos, name):
    own, old = ready(repos, LOST[name]), repos.head()
    text = update()
    assert kept(repos, own) and repos.head() == old
    if name == "a staged edit in it":
        assert "Your own edits in 1 file keep new code out." in text
    else:
        sentence = STAGED if LOST[name][3] else THERE
        assert f"git pull failed: {sentence}: " in text and "Move yours out of the way" in text
    assert "Your data is still updated." in text and "Data:" in text
    assert "local changes?" not in text and "halfway" not in text
    # The news and the status say the same afterwards.
    news = code_news.look(ctx)
    assert news.waiting and (news.edits or news.reason.split(": ")[0] in text)
    # And once it is out of the way, the code comes.
    for one in own:
        repos.git(
            repos.clone,
            "--literal-pathspecs",
            "rm",
            "-q",
            "--cached",
            "--ignore-unmatch",
            "--",
            one,
        )
        (repos.clone / one).rename(repos.home / "aside")
    assert "git pull failed" not in update() and repos.head() == repos.head(repos.origin)


@pytest.mark.parametrize("name", LOST)
def test_install_sh_brings_nothing_either(repos, name):
    own, old = ready(repos, LOST[name]), repos.head()
    done, said = by_script(repos)
    assert not done and kept(repos, own) and repos.head() == old
    if name.startswith("a staged"):
        assert next(iter(own)) in said


@pytest.mark.parametrize("name", FINE)
def test_nothing_else_stops_an_update(update, repos, name):
    own = ready(repos, FINE[name])
    assert "git pull failed" not in update()
    assert kept(repos, own) and repos.head() == repos.head(repos.origin)


@pytest.mark.parametrize("name", FINE)
def test_nothing_else_stops_install_sh(repos, name):
    own = ready(repos, FINE[name])
    done, said = by_script(repos)
    assert done, said
    assert kept(repos, own) and repos.head() == repos.head(repos.origin)


@pytest.mark.parametrize("way", ["update", "install.sh"])
def test_a_staged_deletion_in_a_folder_that_becomes_a_file(update, repos, way):
    """Nothing of it is left to lose."""
    repos.version({"d/one": "1\n", "d/two": "1\n"})
    repos.pull()
    repos.version({"d": "2\n"})
    repos.git(repos.clone, "rm", "-q", "d/one")
    if way == "update":
        update()
    else:
        by_script(repos)
    assert repos.as_published()


def test_a_staged_edit_is_set_aside_with_a_yes_and_then_the_code_comes(update, ctx, repos):
    ready(repos, LOST["a staged edit in it"])
    update()
    (asked,) = pending.list_proposals(ctx)
    pending.apply_prepared(ctx, pending.prepare_approval(ctx, asked.id))
    assert "git pull failed" not in update() and repos.as_published()
    assert repos.git(repos.clone, "show", "stash@{0}:d/one") == MINE.strip()


def test_nothing_is_applied_when_git_cannot_tell_what_is_staged(repos, ctx_factory):
    def running(cmd, **how):
        return RunResult(128, "", "fatal: no") if "diff-index" in cmd else run(cmd, **how)

    ready(repos, LOST["a staged new file in a folder that becomes a file"])
    old = repos.head()
    done = pull.newest(ctx_factory(run=running, env=repos.bare))
    assert done.rc != 0 and "staged" in done.err and repos.head() == old


def test_an_ignored_file_that_is_already_as_published_is_in_nobodys_way(update, repos):
    """A pull that stopped halfway leaves one, too, when the new version has an ignored name."""
    repos.version({"a.ign": "2\n", "c.ign/x": "2\n"})
    mine(repos, {"a.ign": "2\n", "c.ign/x": "2\n"})
    assert "git pull failed" not in update() and repos.as_published()


def test_one_ignored_file_as_published_beside_one_that_is_not(update, repos):
    repos.version({"a.ign": "2\n", "b.ign": "2\n"})
    mine(repos, {"a.ign": "2\n", "b.ign": MINE})
    text = update()
    assert f"{THERE}: b.ign." in text and repos.text("b.ign") == MINE


def test_names_that_differ_only_in_case_where_the_file_system_ignores_it(update, repos):
    repos.version({"Docs/one": "1\n"})
    repos.pull()
    repos.version({"Docs/one": None, "docs": "2\n"})
    mine(repos, {"Docs/mine": MINE}, stage=True)
    repos.git(repos.clone, "config", "core.ignoreCase", "true")
    old = repos.head()
    text = update()
    assert "git pull failed: " in text and "Docs/mine" in text
    done, said = by_script(repos)
    assert not done and "Docs/mine" in said
    assert repos.text("Docs/mine") == MINE and repos.head() == old


# --- between the look and git ---------------------------------------------------------------


def before_the_merge(repos, ctx_factory, what):
    """A context in which ``what()`` happens after every look, right before git applies."""

    def running(cmd, **how):
        if "merge" in cmd:
            what()
        return run(cmd, **how)

    return ctx_factory(run=running, env=repos.bare)


@pytest.mark.parametrize("name", ["a", "new", "a.ign", "d/new", "d/a.ign"])
def test_a_file_saved_after_the_look_makes_git_refuse(repos, ctx_factory, name):
    repos.version({"d/one": "1\n"})
    repos.pull()
    repos.version({"a": "2\n", "new": "2\n", "a.ign": "2\n", "d": "2\n"})
    old = repos.head()
    mine(repos, {})
    ctx = before_the_merge(repos, ctx_factory, lambda: mine(repos, {name: MINE}))
    done = pull.newest(ctx)
    assert done.rc != 0 and name.split("/")[0] in done.err
    assert repos.text(name) == MINE and repos.head() == old


def test_the_last_look_is_right_before_git_applies(repos, ctx_factory):
    """Nothing can make git refuse a file that is staged in between, so nothing slow is there."""
    calls = []
    repos.version({"new": "2\n"})
    pull.newest(ctx_factory(run=watched(calls), env=repos.bare))
    *_, look, apply = [cmd for cmd, _how in calls]
    assert "diff-index" in look and "merge" in apply


def test_the_published_branch_moves_on_after_the_fetch(repos, ctx_factory):
    first = repos.version({"a": "2\n"})
    ctx = before_the_merge(repos, ctx_factory, lambda: repos.version({"a": "3\n"}, fetch=True))
    assert pull.newest(ctx).rc == 0
    assert repos.head() == first and repos.text("a") == "2\n"


# --- one at a time --------------------------------------------------------------------------


@pytest.fixture
def held(repos):
    """Another process of this program is writing in the clone."""
    fd = os.open(repos.clone / ".git", os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    yield fd
    os.close(fd)


def test_while_another_update_writes_it_fetches_and_then_says_so(update, repos, held, monkeypatch):
    monkeypatch.setattr(halfway, "_PATIENCE", 0)
    new, old = repos.version({"a": "2\n"}), repos.head()
    text = update()
    assert "git pull failed: another update is still finishing it. Your data is still" in text
    assert "local changes?" not in text and "Data:" in text
    assert repos.head() == old and repos.git(repos.clone, "rev-parse", "@{upstream}") == new


def test_it_waits_for_its_turn(repos, ctx, held, monkeypatch):
    repos.version({"a": "2\n"})
    monkeypatch.setattr(halfway.time, "sleep", lambda _s: fcntl.flock(held, fcntl.LOCK_UN))
    assert pull.newest(ctx).rc == 0 and repos.as_published()


def test_install_sh_waits_for_its_turn_too(repos, held):
    repos.version({"a": "2\n"})
    old, told = repos.head(), []
    script = threading.Thread(target=lambda: told.append(by_script(repos)))
    script.start()
    script.join(1.5)
    assert script.is_alive() and repos.head() == old
    fcntl.flock(held, fcntl.LOCK_UN)
    script.join(30)
    assert told[0][0] and repos.as_published()


@pytest.mark.parametrize("ends, brings", [("exit 75", False), ("exit 1", True)])
def test_install_sh_gives_up_on_the_lock_only_when_the_time_is_over(repos, tmp_path, ends, brings):
    """A file system that can't lock, or a Python that can't, stops nobody."""
    python = tmp_path / "python"
    python.write_text(f"#!/bin/sh\n{ends}\n")
    python.chmod(0o755)
    repos.version({"a": "2\n"})
    done, said = by_script(repos, python=python)
    assert done == brings == repos.as_published()
    assert ("Another update is still writing" in said) != brings


def test_install_sh_says_only_its_own_sentence_when_the_time_is_over(repos, held, tmp_path):
    """bash itself would add a line with the whole command."""
    python = tmp_path / "python"
    python.write_text(
        f"#!/bin/sh\nexec {sys.executable} -I -c "
        '"$(printf %s "$3" | sed "s/alarm(60)/alarm(1)/")"\n'
    )
    python.chmod(0o755)
    repos.version({"a": "2\n"})
    old = repos.head()
    done, said = by_script(repos, python=python)
    assert not done and repos.head() == old
    assert "Another update is still writing" in said
    assert "larm" not in said and "import" not in said


@pytest.mark.parametrize("by", ["the folder", "PYTHONPATH"])
def test_install_sh_runs_no_code_that_lies_around(repos, tmp_path, monkeypatch, by):
    """It locks with Python, which would import a `signal.py` from where the person is."""
    around, ran = tmp_path / "around", tmp_path / "ran"
    around.mkdir()
    for name in ("signal", "fcntl", "os"):
        (around / f"{name}.py").write_text(f"open({str(ran)!r}, 'w').close()\n")
    if by == "PYTHONPATH":
        monkeypatch.setitem(repos.bare, "PYTHONPATH", str(around))
    else:
        monkeypatch.chdir(around)
    repos.version({"a": "2\n"})
    done, said = by_script(repos)
    assert done and repos.as_published(), said
    assert not ran.exists()


def test_the_lock_is_held_while_git_applies_and_not_during_the_fetch(repos, ctx_factory):
    def free():
        fd = os.open(repos.clone / ".git", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        finally:
            os.close(fd)
        return True

    def running(cmd, **how):
        for word in ("fetch", "merge"):
            if word in cmd:
                seen[word] = free()
        return run(cmd, **how)

    seen = {}
    repos.version({"a": "2\n"})
    assert pull.newest(ctx_factory(run=running, env=repos.bare)).rc == 0
    assert seen == {"fetch": True, "merge": False} and free()


def test_a_repair_waits_while_the_other_update_applies(repos, ctx, tmp_path):
    """Git writes its index first and moves HEAD later. A repair in between undid the new one."""
    started, go = tmp_path / "started", tmp_path / "go"
    repos.version({"p/x": "1\n", "p/y": "1\n"})
    repos.pull()
    repos.version({"p": "3\n", "a": "2\n"})
    hook = repos.clone / ".git" / "hooks" / "reference-transaction"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(
        f'#!/bin/sh\n[ "$1" = prepared ] || exit 0\ngrep -q refs/heads/main || exit 0\n'
        f"touch '{started}'; n=0\n"
        f"while [ ! -e '{go}' ] && [ $n -lt 400 ]; do sleep 0.05; n=$((n+1)); done\n"
    )
    hook.chmod(0o755)
    told = {}
    first = threading.Thread(target=lambda: told.update(pull=pull.newest(ctx)))
    second = threading.Thread(target=lambda: told.update(repair=halfway.finish(ctx)))
    first.start()
    try:
        until = time.monotonic() + 20
        while not started.exists() and first.is_alive():
            assert time.monotonic() < until
            time.sleep(0.02)
        assert started.exists(), told
        assert halfway.left_behind(ctx), "a repair has nothing to do now, so this proves nothing"
        second.start()
        second.join(1)
        waited = second.is_alive()
    finally:
        go.touch()
        first.join(30)
    second.join(30)
    assert waited and told["pull"].rc == 0 and repos.as_published()


# --- as `git pull` did ----------------------------------------------------------------------


@pytest.mark.parametrize("way", ["update", "install.sh"])
@pytest.mark.parametrize("stand", ["own branch", "detached"])
def test_a_shallow_clone_that_follows_nothing(update, ctx, repos, stand, way):
    """`git clone --depth 1` fetches one branch, so git takes that one wherever the clone is."""
    how = ("-c", "mine") if stand == "own branch" else ("--detach",)
    repos.version({"d/one": "1\n"})
    repos.pull()
    repos.git(repos.clone, "switch", "-q", *how)
    repos.version({"d": "2\n"})
    mine(repos, {"d/mine": MINE}, stage=True)
    if way == "update":
        assert f"{STAGED}: d/mine." in update()
    else:
        assert not by_script(repos)[0]
    assert repos.text("d/mine") == MINE
    repos.git(repos.clone, "rm", "-q", "--cached", "d/mine")
    (repos.clone / "d" / "mine").unlink()
    if way == "update":
        assert "git pull failed" not in update()
    else:
        assert by_script(repos)[0]
    assert repos.head() == repos.head(repos.origin)


def full_clone(repos):
    """Not with ``--depth 1``: it fetches every branch, and so merges only the followed one."""
    away = repos.clone.rename(repos.clone.with_name("shallow"))
    repos.git(away.parent, "clone", "-q", f"file://{repos.origin}", str(repos.clone))


@pytest.mark.parametrize("stand", ["own branch", "detached"])
def test_a_full_clone_that_follows_nothing(update, repos, stand):
    full_clone(repos)
    how = ("-c", "mine") if stand == "own branch" else ("--detach",)
    repos.git(repos.clone, "switch", "-q", *how)
    old = repos.head()
    repos.version({"a": "2\n"})
    text = update()
    assert "so an update can't bring new code." in text and repos.head() == old
    assert not by_script(repos)[0]


@pytest.mark.parametrize("way", ["update", "install.sh"])
def test_a_tracking_branch_of_another_name(update, repos, way):
    full_clone(repos)
    repos.git(repos.origin, "switch", "-q", "-c", "next")
    new = repos.version({"a": "2\n"}, fetch=True)
    repos.git(repos.clone, "switch", "-q", "-c", "mine", "--track", "origin/next")
    new = repos.version({"a": "3\n"})
    if way == "update":
        assert "git pull failed" not in update()
    else:
        assert by_script(repos)[0]
    assert repos.head() == new and repos.text("a") == "3\n"


@pytest.mark.parametrize("way", ["update", "install.sh"])
def test_with_pull_rebase_and_an_edit(update, repos, way):
    for key, value in (("pull.rebase", "true"), ("pull.ff", "false"), ("merge.ff", "false")):
        repos.git(repos.clone, "config", key, value)
    repos.edit("b")
    repos.version({"a": "2\n"})
    if way == "update":
        assert "git pull failed" not in update()
    else:
        assert by_script(repos)[0]
    assert repos.head() == repos.head(repos.origin) and repos.status() == ["M b"]


@pytest.mark.parametrize("why", ["offline", "own commits", "an edit", "a merge that waits"])
def test_what_git_says_comes_back(ctx, repos, why):
    repos.version({"a": "2\n"})
    if why == "offline":
        repos.origin.rename(repos.origin.with_name("away"))
    elif why == "own commits":
        repos.commit(repos.clone, mine=MINE)
    elif why == "an edit":
        repos.edit("a")
    else:
        (repos.clone / ".git" / "MERGE_HEAD").write_text(repos.head() + "\n")
    old = repos.head()
    ours = pull.newest(ctx)
    gits = run(["git", "-C", str(repos.clone), "pull", "--ff-only", "--no-rebase"], env=repos.bare)
    assert ours.rc != 0 and gits.rc != 0 and repos.head() == old

    def words(done):
        return halfway.words(done).replace("Not possible to fast-forward, aborting", "diverged")

    assert words(ours) == words(gits)


def test_a_question_of_git_reaches_the_terminal(repos, ctx_factory):
    """ssh asks for a passphrase there; the fetch keeps what `git pull` had."""
    calls = []
    repos.version({"a": "2\n"})
    pull.newest(ctx_factory(run=watched(calls), env=repos.bare))
    [(_cmd, how)] = [one for one in calls if "fetch" in one[0]]
    assert "GIT_TERMINAL_PROMPT" not in how["env"] and "LC_ALL" not in how["env"]
    assert not {"stdin_devnull", "own_session", "timeout"} & set(how)


def test_nothing_new_costs_a_few_quick_commands(repos, ctx_factory):
    calls = []
    assert pull.newest(ctx_factory(run=watched(calls), env=repos.bare)).rc == 0
    assert len(calls) <= 8 and not any("status" in cmd for cmd, _how in calls)


def test_thousands_of_ignored_files_elsewhere_are_not_looked_at(repos, ctx_factory):
    """Not one question to git is about more than the names that the new version adds."""
    calls = []
    mine(repos, {})
    (repos.clone / ".venv").mkdir()
    repos.version({"new": "2\n", "a": "2\n"})
    assert pull.newest(ctx_factory(run=watched(calls), env=repos.bare)).rc == 0
    assert not any({"status", "ls-files"} & set(cmd) for cmd, _how in calls)


def test_a_big_ignored_folder_in_the_place_of_a_file_is_named_once(update, repos):
    repos.version({"ign": "2\n"})
    mine(repos, {f"ign/{n}/x": MINE for n in range(50)})
    assert f"{THERE}: ign." in update()


@pytest.mark.parametrize("name", [*LOST, *FINE])
def test_no_command_that_can_undo_a_persons_work(repos, ctx_factory, name):
    calls = []
    ready(repos, (LOST | FINE)[name])
    pull.newest(ctx_factory(run=watched(calls), env=repos.bare))
    words = {word for cmd, _how in calls for word in cmd}
    assert not {"reset", "clean", "checkout", "stash", "rm", "restore"} & words


# --- by hand ---------------------------------------------------------------------------------


def by_hand(where, repos):
    """The commands that a person is told to run, as one can paste them."""
    guide = (Path(pull.__file__).parents[2] / "docs" / "troubleshooting.md").read_text()
    if where == "doesn't start":
        lines = re.search(r"```bash\n(git stash push -u\n.*?)```", guide, re.S)[1]
        return " && ".join(lines.split("\n")[:-1])
    if where == "EMB-14":
        return re.search(r"`(git stash push -u && [^`]*)`", guide)[1]
    call = f"way_out {shlex.quote(str(repos.clone))}"
    return _bash(["way_out"], call, prelude="ANCHOR=").partition(", then")[0]


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("where", ["doesn't start", "EMB-14", "way_out"])
def test_the_commands_that_a_person_is_told_to_run(repos, where, full):
    if full:
        full_clone(repos)

    def paste():
        return run(["bash", "-c", by_hand(where, repos)], cwd=repos.clone, env=repos.bare)

    repos.version({"a": "2\n"})
    assert paste().rc == 0 and repos.as_published(), "with nothing to stash"
    repos.version({"a": "3\n", "a.ign": "3\n"})
    mine(repos, {"a.ign": MINE})
    repos.edit("b")
    old, stopped = repos.head(), paste()
    assert stopped.rc != 0 and "a.ign" in stopped.err
    assert repos.text("a.ign") == MINE and repos.head() == old
    (repos.clone / "a.ign").rename(repos.home / "aside")
    assert paste().rc == 0 and repos.as_published()
    assert repos.git(repos.clone, "show", "stash@{0}:b").startswith("mine")


def test_nobody_is_told_to_run_a_plain_git_pull():
    root = Path(pull.__file__).parents[2]
    docs = [root / "README.md", *(root / "docs").rglob("*.md"), root / "install.sh"]
    docs += [*(root / ".claude" / "commands").glob("*.md"), *(root / "installer").rglob("*.py")]
    said = [
        f"{path.name}: {line.strip()}"
        for path in docs
        for line in path.read_text(encoding="utf-8").splitlines()
        if re.match(r"\s*(\$ )?git (-C \S+ )?pull", line)
        or re.search(r"&& git (-C \S+ )?pull|[Rr]un `git (-C \S+ )?pull", line)
    ]
    assert said == []


# --- while something else fetches ------------------------------------------------------------


@pytest.fixture
def meddled(repos, tmp_path):
    """git, with a step of another git right after each fetch or before each pull.

    ``meddled(after=…, before_pull=…)`` takes shell lines, with the file as ``$F``, git as
    ``$GIT`` and the number of fetches so far as ``$N``. It gives the list of commands so far.
    """
    folder = tmp_path / "bin"
    folder.mkdir()
    log = tmp_path / "commands"

    def meddle(after=":", before_pull=":"):
        shim = folder / "git"
        shim.write_text(
            f"#!/bin/sh\nGIT='{shutil.which('git')}'; F='{repos.clone}/.git/FETCH_HEAD'\n"
            f'for word in "$@"; do case $word in fetch|pull|merge)\n'
            f"  echo $word >> '{log}'; what=$word; break;; esac; done\n"
            f"N=$(grep -c fetch '{log}' 2>/dev/null)\n"
            f'if [ "$what" = fetch ]; then "$GIT" "$@" || exit; {after}; exit 0; fi\n'
            f'if [ "$what" = pull ]; then {before_pull}; fi\n'
            'exec "$GIT" "$@"\n'
        )
        shim.chmod(0o755)
        repos.bare["PATH"] = f"{folder}{os.pathsep}{repos.env['PATH']}"
        return lambda: log.read_text().split()

    return meddle


def brought(way, repos, ctx_factory):
    """What one of the two ways did: ``(whether it worked, what it said)``."""
    if way == "install.sh":
        return by_script(repos)
    done = pull.newest(ctx_factory(run=run, env=repos.bare))
    return done.rc == 0, done.err


TWICE = 'cat "$F" "$F" > "$F.2"; cat "$F.2" > "$F"'
SEVERAL = (
    'sed "s/^[0-9a-f]*/$("$GIT" -C "${F%/.git/*}" rev-parse HEAD)/" "$F" > "$F.2"; '
    'cat "$F.2" >> "$F"'
)
WAYS = pytest.mark.parametrize("way", ["update", "install.sh"])


@WAYS
def test_two_fetches_at_once_note_the_same_commit_twice(repos, ctx_factory, meddled, way):
    repos.version({"d/one": "1\n"})
    repos.pull()
    repos.version({"d": "2\n", "a.ign": "2\n"})
    mine(repos, {"d/mine": MINE}, stage=True)
    mine(repos, {"a.ign": MINE})
    commands, old = meddled(after=TWICE), repos.head()
    done, _said = brought(way, repos, ctx_factory)
    assert not done and repos.head() == old and "pull" not in commands()
    assert repos.text("d/mine") == MINE and repos.text("a.ign") == MINE


@WAYS
def test_the_same_commit_twice_stops_nothing(repos, ctx_factory, meddled, way):
    repos.version({"a": "2\n"})
    commands = meddled(after=TWICE)
    assert brought(way, repos, ctx_factory)[0] and repos.as_published()
    assert commands() == ["fetch", "merge"]


@WAYS
@pytest.mark.parametrize("what", ["nothing", "several"])
@pytest.mark.parametrize("once", [True, False])
def test_a_fetch_that_leaves_nothing_or_several_is_done_again(
    repos, ctx_factory, meddled, way, what, once
):
    repos.version({"a": "2\n"})
    old = repos.head()
    after = {"nothing": ': > "$F"', "several": SEVERAL}[what]
    commands = meddled(after=f'if [ "$N" -le {1 if once else 99} ]; then {after}; fi')
    done, said = brought(way, repos, ctx_factory)
    assert done == once
    if once:
        assert repos.as_published() and commands() == ["fetch", "fetch", "merge"]
    else:
        assert repos.head() == old and commands() == ["fetch"] * 3
        words = {"nothing": "at the same moment", "several": "several versions"}[what]
        assert (words if way == "update" else "no version or several") in said
        assert "ry again" in said
        if what == "several" or way == "install.sh":
            assert "config --get-regexp '^branch.*merge$'" in said


@WAYS
@pytest.mark.parametrize("stand", ["own branch", "detached"])
def test_where_git_only_says_why_it_can_write_nothing(repos, ctx_factory, meddled, stand, way):
    """Another git can mark a branch for merging between our fetch and that of `git pull`."""
    full_clone(repos)
    repos.version({"d/one": "1\n"})
    repos.git(repos.clone, "pull", "-q")
    repos.git(
        repos.clone, "switch", "-q", *(["-c", "own"] if stand == "own branch" else ["--detach"])
    )
    said_by_git = run(["git", "-C", str(repos.clone), "pull", "--ff-only"], env=repos.bare)
    done, said = brought(way, repos, ctx_factory)
    assert not done and said_by_git.err.strip() in said
    repos.version({"d": "2\n", "a.ign": "2\n"})
    mine(repos, {"d/mine": MINE}, stage=True)
    mine(repos, {"a.ign": MINE})
    before = repos.head(), repos.status()
    marks = (
        '"$GIT" -C "${F%/.git/*}" config remote.origin.fetch '
        "+refs/heads/main:refs/remotes/origin/main"
    )
    commands = meddled(before_pull=marks)
    assert not brought(way, repos, ctx_factory)[0] and commands() == ["fetch", "pull"]
    assert "\t\t" in (repos.clone / ".git" / "FETCH_HEAD").read_text(), "nothing was marked"
    assert (repos.head(), repos.status()) == before
    assert repos.text("d/mine") == MINE and repos.text("a.ign") == MINE


@WAYS
def test_git_does_not_clean_up_while_it_says_why(repos, ctx_factory, meddled, way):
    """It has no index then, so to git what is staged would be of no use to anyone."""
    full_clone(repos)
    repos.git(repos.clone, "switch", "-q", "--detach")
    mine(repos, {"mine": MINE}, stage=True)
    # git counts the loose objects in one folder to see whether it is time to clean up.
    texts = (f"{number}\n" for number in itertools.count())
    seventeen = (
        text
        for text in texts
        if hashlib.sha1(f"blob {len(text)}\0{text}".encode()).hexdigest().startswith("17")
    )
    for number, text in enumerate(itertools.islice(seventeen, 3)):
        loose = repos.home / f"loose{number}"
        loose.write_text(text)
        repos.git(repos.clone, "hash-object", "-w", str(loose))
    settings = {"gc.auto": "1", "gc.autoDetach": "false", "gc.pruneExpire": "now"}
    clean_up = "; ".join(
        f'"$GIT" -C "${{F%/.git/*}}" config {name} {value}' for name, value in settings.items()
    )
    commands = meddled(before_pull=clean_up)
    assert not brought(way, repos, ctx_factory)[0] and commands() == ["fetch", "pull"]
    assert repos.git(repos.clone, "show", ":mine") == MINE.strip()


@WAYS
def test_a_clone_without_a_commit(repos, ctx_factory, way):
    """git would put the published files over what is there."""
    repos.git(repos.clone, "symbolic-ref", "HEAD", "refs/heads/nothing")
    mine(repos, {"a": MINE}, stage=True)
    assert not brought(way, repos, ctx_factory)[0] and repos.text("a") == MINE


def test_a_fetch_that_another_one_emptied_is_done_again(repos, ctx_factory):
    """git empties FETCH_HEAD while it asks. `git pull` failed then, and never knew why."""
    seen = []
    repos.version({"a": "2\n"})

    def running(cmd, **how):
        done = run(cmd, **how)
        if "fetch" in cmd:
            seen.append(cmd)
            if len(seen) == 1:
                (repos.clone / ".git" / "FETCH_HEAD").write_text("")
        return done

    assert pull.newest(ctx_factory(run=running, env=repos.bare)).rc == 0
    assert len(seen) == 2 and repos.as_published()


def test_the_step_keeps_its_name_and_meaning(ctx, repos, monkeypatch):
    monkeypatch.setattr(cli, "_engine_context", lambda *_a: ctx)
    step = cli._production_deps(ctx.repo_root, None, run)["git_pull"]
    assert step(None).rc == 0
    repos.version({"a": "2\n"})
    assert isinstance(step(None), RunResult) and repos.as_published()
    assert edits_change.looked(ctx) == ([], None)
