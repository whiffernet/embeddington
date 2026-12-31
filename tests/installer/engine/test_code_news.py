"""What a waiting version brings, read from real git repositories in ``tmp_path``.

The clone is made as install.sh makes it (``--depth 1``), from a ``file://`` remote. Nothing here
uses a network or the clone the tests run from.
"""

import contextlib
import dataclasses
import json
import os
import shlex
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from installer import path_shim
from installer.engine import cards, code_news, verbs
from installer.engine.code_news import News, look
from installer.errors import SetupError
from installer.runner import RunResult, run
from installer.tui.bridge import Bridge

OLD_ITEM = "- **FIX: an old thing** (#1). It was there before."


def changelog(*items):
    return "\n".join(["# Changelog", "", "## Unreleased", *items, OLD_ITEM, ""])


class Repos:
    """The published repository, and the shallow clone of it that somebody installed."""

    def __init__(self, tmp_path):
        self.origin, self.clone = tmp_path / "origin", tmp_path / "repo"
        self.home = tmp_path / "home"
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            **{f"GIT_{who}_NAME": "t" for who in ("AUTHOR", "COMMITTER")},
            **{f"GIT_{who}_EMAIL": "t@example.org" for who in ("AUTHOR", "COMMITTER")},
        }
        self.home.mkdir(exist_ok=True)
        self.origin.mkdir()
        self.git(self.origin, "init", "-q", "-b", "main")
        self.publish(changelog(), tag="v1.0.0", code="one")
        self.git(tmp_path, "clone", "-q", "--depth", "1", f"file://{self.origin}", str(self.clone))

    def git(self, where, *args):
        done = subprocess.run(
            ["git", "-C", str(where), *args], env=self.env, capture_output=True, text=True
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def commit(self, where, **files):
        for name, text in files.items():
            (where / name).write_text(text, encoding="utf-8")
        self.git(where, "add", "-A")
        self.git(where, "commit", "-q", "-m", "a change")

    def publish(self, text, *, tag=None, code=None):
        self.commit(self.origin, **{"CHANGELOG.md": text, "code.py": code or text})
        if tag:
            self.git(self.origin, "tag", tag)


@pytest.fixture
def repos(tmp_path):
    return Repos(tmp_path)


@pytest.fixture
def ctx(repos, ctx_factory):
    """An EngineContext on the clone that runs the real git."""
    return ctx_factory(run=run, env=repos.env)


def watched(calls, answer=None):
    """The real `run`, noting each call; ``answer(cmd)`` may stand in for one."""

    def running(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return (answer and answer(cmd)) or run(cmd, **kwargs)

    return running


# --- what is out ---------------------------------------------------------------------------


def test_nothing_new(ctx):
    assert look(ctx) == News("v1.0.0", "v1.0.0", False, [], 0, None)


def test_a_waiting_version_and_what_it_brings(ctx, repos):
    first = "- **NEW: a first thing** (#2). It does this. **Not** the headline."
    more = ["- **FIX: a `second` thing** (#3). Words.", "- **NEW: a third thing.** Words."]
    repos.publish(changelog(first), tag="v1.0.1")
    repos.publish(changelog(*more, first), tag="v1.1.0")
    assert look(ctx) == News(
        "v1.0.0",
        "v1.1.0",
        True,
        ["FIX: a `second` thing", "NEW: a third thing.", "NEW: a first thing"],
        0,
        None,
    )


def test_a_version_without_a_tag_or_a_changelog_line_is_out_too(ctx, repos):
    repos.publish(changelog(), code="two")
    news = look(ctx)
    assert news.waiting and news.notes == [] and news.reason is None
    assert news.newest.startswith("v1.0.0-1-g")


def test_a_tag_that_comes_after_the_first_look_is_found(ctx, repos):
    repos.publish(changelog("- **NEW: a thing**"))
    assert look(ctx).newest.startswith("v1.0.0-1-g")
    repos.git(repos.origin, "tag", "v1.1.0")
    assert look(ctx).newest == "v1.1.0"


def test_the_first_ten_and_how_many_more(ctx, repos):
    repos.publish(changelog(*(f"- **NEW: thing {n}**" for n in range(1, 15))))
    news = look(ctx)
    assert news.notes == [f"NEW: thing {n}" for n in range(1, 11)]
    assert news.more == 4


def test_only_the_lines_this_clone_does_not_have(ctx, repos):
    """A release heading moves the old items down; a reworded one is news again."""
    text = "\n".join(
        ["# Changelog", "", OLD_ITEM, "- **NEW: a thing**", "  - a part of it", "## v1.1.0", ""]
    )
    repos.publish(text)
    assert look(ctx).notes == ["NEW: a thing"]
    repos.publish(text.replace("an old thing", "an old thing, said better"))
    assert look(ctx).notes == ["FIX: an old thing, said better", "NEW: a thing"]


@pytest.mark.parametrize(
    ("item", "note"),
    [
        ("- No bold start, **here** it is.", "No bold start, **here** it is."),
        ("- " + "long " * 60, ("long " * 60)[:159] + "…"),
        ("- **" + "x" * 200 + "** more", "x" * 159 + "…"),
        ("- **NEW: a headline that\n  goes on** (#5). Words.", "NEW: a headline that"),
        ("- **NEW: \x1b[2Ja \x1b]0;title\x07 thing\u202e** (#6).", "NEW: [2Ja ]0;title thing"),
        ("- **NEW: [red]a[/red] [link=x]thing**", "NEW: [red]a[/red] [link=x]thing"),
    ],
    ids=["no-bold", "long", "long-bold", "wrapped", "control-characters", "markup"],
)
def test_a_headline(ctx, repos, item, note):
    repos.publish(changelog(item, "- "))
    assert look(ctx).notes == [note]


# --- somebody's clone stays as it was ------------------------------------------------------


def test_the_next_update_still_pulls(ctx, repos):
    for n in (1, 2):
        repos.publish(changelog(f"- **NEW: thing {n}**"), tag=f"v1.{n}.0")
        assert look(ctx).waiting
    repos.git(repos.clone, "pull", "-q", "--ff-only")
    assert look(ctx) == News("v1.2.0", "v1.2.0", False, [], 0, None)


def test_the_branch_the_files_and_the_edits_stay_as_they_were(ctx, repos):
    (repos.clone / "code.py").write_text("my edit")
    (repos.clone / "mine.txt").write_text("my file")
    repos.publish(changelog("- **NEW: a thing**"), tag="v1.1.0")

    def state():
        heads = repos.git(repos.clone, "for-each-ref", "refs/heads", "refs/remotes")
        return heads, repos.git(repos.clone, "status", "--porcelain=v2", "--branch")

    before = state()
    assert look(ctx).waiting
    assert state() == before
    assert (repos.clone / "code.py").read_text() == "my edit"


def test_the_fetch_is_bounded_and_asks_for_nothing(ctx_factory, repos):
    calls = []
    look(ctx_factory(run=watched(calls), env=repos.env))
    [(cmd, kwargs)] = [(cmd, kwargs) for cmd, kwargs in calls if "fetch" in cmd]
    assert not [word for word in cmd if word.startswith("--depth")]
    assert kwargs["timeout"] == 30 and kwargs["stdin_devnull"] is True
    assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert kwargs["env"]["HOME"] == str(repos.home)
    assert kwargs["own_session"] is True


def test_no_ssh_outlives_the_time_limit(ctx_factory, repos, tmp_path, monkeypatch):
    """ssh asks for a passphrase on the terminal itself, and would go on reading the keys."""
    note, ssh = tmp_path / "pid", tmp_path / "ssh"
    ssh.write_text(f"#!/bin/sh\ntrap '' TERM\necho $$ > '{note}'\nexec sleep 60\n")
    ssh.chmod(0o755)
    repos.git(repos.clone, "remote", "set-url", "origin", "ssh://example.invalid/r.git")
    monkeypatch.setattr(code_news, "FETCH_SECONDS", 3)  # enough to start ssh
    env = {**repos.env, "GIT_SSH_COMMAND": str(ssh)}
    try:
        with pytest.raises(SetupError) as info:
            look(ctx_factory(run=run, env=env))
        assert info.value.code == "EMB-13" and info.value.evidence.exit_code is None
        deadline = time.monotonic() + 5
        with pytest.raises(ProcessLookupError):
            while time.monotonic() < deadline:
                os.kill(int(note.read_text()), 0)
                time.sleep(0.02)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(note.read_text()), signal.SIGKILL)


@pytest.mark.parametrize(
    "said, hinted",
    [("git@example.invalid: Permission denied (publickey).", True), ("Connection refused", False)],
)
def test_an_ssh_key_that_is_not_loaded_is_named(ctx_factory, repos, tmp_path, said, hinted):
    """`git pull` in a terminal would ask for the passphrase; the news can't."""
    ssh = tmp_path / "ssh"
    ssh.write_text(f"#!/bin/sh\necho '{said}' >&2\nexit 255\n")
    ssh.chmod(0o755)
    repos.git(repos.clone, "remote", "set-url", "origin", "ssh://example.invalid/r.git")
    with pytest.raises(SetupError) as info:
        look(ctx_factory(run=run, env={**repos.env, "GIT_SSH_COMMAND": str(ssh)}))
    assert info.value.code == "EMB-13" and said in info.value.evidence.output_tail
    hint = "If your SSH key has a passphrase, load it with ssh-add"
    assert (hint in info.value.fix) is hinted
    assert ("connection or proxy" in info.value.fix) is not hinted


def test_bytes_that_are_not_utf_8(ctx, repos, tmp_path):
    old = (repos.origin / "CHANGELOG.md").read_bytes()
    (repos.origin / "CHANGELOG.md").write_bytes(b"- **NEW: caf\xe9**\n" + old)
    repos.git(repos.origin, "commit", "-q", "-a", "-m", "a change")
    assert look(ctx).notes == ["NEW: caf\ufffd"]

    ssh = tmp_path / "ssh"
    ssh.write_text("#!/bin/sh\nprintf 'refus\\351\\n' >&2\nexit 1\n")
    ssh.chmod(0o755)
    repos.git(repos.clone, "remote", "set-url", "origin", "ssh://example.invalid/r.git")
    repos.git(repos.clone, "config", "core.sshCommand", str(ssh))
    with pytest.raises(SetupError) as info:
        look(ctx)
    assert "refus\ufffd" in info.value.evidence.output_tail


def test_an_older_git_without_the_newest_flag(ctx_factory, repos):
    def answer(cmd):
        if "--no-write-fetch-head" in cmd:
            return RunResult(129, "", "error: unknown option `no-write-fetch-head'")

    repos.publish(changelog("- **NEW: a thing**"), tag="v1.1.0")
    news = look(ctx_factory(run=watched([], answer), env=repos.env))
    assert news.newest == "v1.1.0" and news.waiting


@pytest.mark.parametrize("first", ["news", "update"])
def test_an_update_at_the_same_moment(ctx, repos, tmp_path, first):
    """git holds the first one before it gets its data; the other runs from start to end.

    With a plain ``git fetch`` for the news, the one that was held fails: "cannot lock ref".
    """
    started, go, hook = tmp_path / "started", tmp_path / "go", tmp_path / "hook"
    hook.write_text(
        f"#!/bin/sh\nif mkdir '{started}' 2>/dev/null; then\n"
        f"  n=0; while [ ! -e '{go}' ] && [ $n -lt 200 ]; do sleep 0.05; n=$((n+1)); done\nfi\n"
        'exec "$@"\n'
    )
    hook.chmod(0o755)
    repos.publish(changelog("- **NEW: a thing**"), tag="v1.1.0")
    repos.git(repos.home, "config", "--global", "uploadpack.packObjectsHook", str(hook))

    jobs = {
        "news": lambda: look(ctx),
        "update": lambda: run(
            ["git", "-C", str(repos.clone), "pull", "--ff-only", "--no-rebase"],
            env=repos.env,
        ),
    }
    second = "update" if first == "news" else "news"
    with ThreadPoolExecutor() as pool:
        held = pool.submit(jobs[first])
        try:
            deadline = time.monotonic() + 10
            while not started.exists():
                assert time.monotonic() < deadline, "git never asked for the data"
                time.sleep(0.01)
            done = {second: jobs[second]()}
        finally:
            go.touch()
        done[first] = held.result()
    assert done["update"].rc == 0, done["update"].err
    assert done["news"].newest == "v1.1.0" and done["news"].reason is None
    assert repos.git(repos.clone, "describe", "--tags") == "v1.1.0"


# --- clones an update can't bring forward --------------------------------------------------


def more(repos):
    return f" `git -C {repos.clone} status` shows more."


def test_a_clone_with_commits_of_its_own(ctx, repos):
    repos.commit(repos.clone, **{"mine.txt": "mine"})
    news = look(ctx)
    assert (news.waiting, news.notes, news.more) == (False, [], 0)
    assert news.reason == (
        "Nothing newer is out, but this clone has commits the published branch doesn't have, "
        "so an update can't bring the next version." + more(repos)
    )
    repos.publish(changelog("- **NEW: a thing**"), tag="v1.1.0")
    news = look(ctx)
    assert (news.newest, news.waiting, news.notes, news.more) == ("v1.1.0", False, [], 0)
    assert news.reason == (
        "v1.1.0 is out, but this clone has commits the published branch doesn't have, "
        "so an update can't bring it." + more(repos)
    )


def test_a_published_branch_that_was_rewritten(ctx, repos):
    repos.git(repos.origin, "commit", "-q", "--amend", "-m", "said better")
    repos.git(repos.origin, "tag", "v1.0.1")
    news = look(ctx)
    assert (news.newest, news.waiting) == ("v1.0.1", False)
    assert "this clone has commits the published branch doesn't have" in news.reason


@pytest.mark.parametrize(
    ("folder", "shown"),
    [("my clone", True), ("it's [red]mine", True), ("a\x1b[2Jclone", False)],
)
def test_the_command_that_shows_more_can_be_copied(ctx_factory, repos, tmp_path, folder, shown):
    """Quoted for a shell, and left out when the screen would have to change it."""
    moved = repos.clone.rename(tmp_path / folder)
    repos.git(moved, "checkout", "-q", "--detach")
    ctx = dataclasses.replace(ctx_factory(run=run, env=repos.env), repo_root=moved)
    said = "This clone isn't on a branch, so an update can't bring new code."
    command = f" `git -C {shlex.quote(str(moved))} status` shows more." if shown else ""
    assert look(ctx).reason == said + command


def test_a_clone_on_no_branch(ctx_factory, repos):
    repos.git(repos.clone, "checkout", "-q", "--detach")
    calls = []
    assert look(ctx_factory(run=watched(calls), env=repos.env)) == News(
        "v1.0.0",
        None,
        False,
        [],
        0,
        "This clone isn't on a branch, so an update can't bring new code." + more(repos),
    )
    assert not [cmd for cmd, _ in calls if "fetch" in cmd]


def test_a_clone_on_no_branch_when_git_has_more_to_say(ctx_factory, repos):
    """A warning, or a trace that somebody switched on, doesn't mean that git can't run."""
    repos.git(repos.clone, "checkout", "-q", "--detach")
    ctx = ctx_factory(run=run, env={**repos.env, "GIT_TRACE": "1"})
    assert look(ctx).reason.startswith("This clone isn't on a branch, ")


@pytest.mark.parametrize(
    ("platform", "todo"), [("darwin", " Try `xcode-select --install`."), ("linux", "")]
)
def test_a_git_that_cannot_run(ctx_factory, repos, platform, todo):
    """As on a Mac after a system upgrade. git's own words are text from outside."""
    said = "xcrun: error: \x1b[31mno developer path\nmore of it\n"
    ctx = ctx_factory(run=lambda cmd, **_: RunResult(1, "", said), platform=platform)
    assert look(ctx).reason == (
        "git can't run (\"xcrun: error: [31mno developer path\"), so an update can't bring new "
        f"code.{todo}"
    )


def test_a_branch_that_follows_none(ctx, repos):
    repos.git(repos.clone, "checkout", "-q", "-b", "mine")
    news = look(ctx)
    assert (news.newest, news.waiting) == (None, False)
    assert news.reason == (
        "This clone is on the branch mine, which follows no published branch, "
        "so an update can't bring new code." + more(repos)
    )


def test_another_branch_is_compared_with_the_one_it_follows(ctx, repos):
    repos.git(repos.origin, "checkout", "-q", "-b", "next")
    repos.publish(changelog("- **NEW: only on next**"), tag="v2.0.0")
    repos.git(repos.clone, "checkout", "-q", "-b", "mine")
    repos.git(repos.clone, "config", "branch.mine.remote", "origin")
    repos.git(repos.clone, "config", "branch.mine.merge", "refs/heads/next")
    news = look(ctx)
    assert (news.newest, news.waiting, news.notes) == ("v2.0.0", True, ["NEW: only on next"])
    repos.git(repos.clone, "pull", "-q", "--ff-only")

    repos.git(repos.origin, "checkout", "-q", "main")
    repos.git(repos.origin, "branch", "-q", "-D", "next")
    news = look(ctx)
    assert (news.newest, news.waiting) == (None, False)
    assert news.reason == (
        "The branch that mine follows is no longer published, so an update can't bring new code."
    )


def test_a_folder_git_cannot_read(ctx, repos):
    (repos.clone / ".git").rename(repos.clone / "not-git")
    news = look(ctx)
    assert (news.installed, news.newest, news.waiting) == ("unknown", None, False)
    assert news.reason == "git can't read this folder, so an update can't bring new code."


# --- failures ------------------------------------------------------------------------------


def test_a_remote_that_is_gone(ctx, repos):
    repos.origin.rename(repos.origin.with_name("moved"))
    with pytest.raises(SetupError) as info:
        look(ctx)
    err = info.value
    assert err.code == "EMB-13"
    assert err.friendly == "Couldn't ask the embeddington repository what is new."
    assert err.fix == "Check your connection or proxy, then try again."
    assert err.evidence.command == "git fetch" and err.evidence.exit_code == 128
    assert "does not appear to be a git repository" in err.evidence.output_tail


def test_what_git_says_is_bounded_and_without_credentials(ctx_factory, repos):
    said = "x" * 9000 + "\nfatal: 'https://me:pass-word@example.org/r.git': \x1b[2Jno certificate\n"
    ctx = ctx_factory(
        run=watched([], lambda cmd: RunResult(128, "", said) if "fetch" in cmd else None),
        env=repos.env,
    )
    with pytest.raises(SetupError) as info:
        look(ctx)
    tail = info.value.evidence.output_tail
    assert tail.endswith("fatal: 'https://***@example.org/r.git': [2Jno certificate")
    assert len(tail) <= 500


def test_a_fetch_that_takes_too_long(ctx_factory, repos):
    def answer(cmd):
        if "fetch" in cmd:
            raise subprocess.TimeoutExpired(cmd, 30)

    with pytest.raises(SetupError) as info:
        look(ctx_factory(run=watched([], answer), env=repos.env))
    assert info.value.code == "EMB-13" and info.value.evidence.exit_code is None
    assert info.value.evidence.output_tail == "No answer in 30 seconds."


def test_no_git(ctx_factory, repos):
    ctx = ctx_factory(run=lambda cmd, **_: RunResult(127, "", "command not found: git"))
    with pytest.raises(SetupError) as info:
        look(ctx)
    assert info.value.code == "EMB-11"


# --- the command and the app's read --------------------------------------------------------

# Nothing is on the PATH there.
ASIDE, UPDATE = path_shim.own_command("propose", "edits-aside"), path_shim.own_command("update")
WAITING = News("v0.14.53", "v0.14.60", True, ["NEW: [red]a[/red]", "FIX: b"], 4, None)


@pytest.mark.parametrize(
    ("news", "lines"),
    [
        (
            WAITING,
            [
                "embeddington v0.14.53 is installed; v0.14.60 is out.",
                "- NEW: [red]a[/red]",
                "- FIX: b",
                "…and 4 more: https://github.com/whiffernet/embeddington/blob/main/CHANGELOG.md",
                f"To get it: {UPDATE}",
            ],
        ),
        (
            News("v0.14.53", "v0.14.60", True, ["FIX: b"], 0, None),
            [
                "embeddington v0.14.53 is installed; v0.14.60 is out.",
                "- FIX: b",
                f"To get it: {UPDATE}",
            ],
        ),
        (
            News("v0.14.53", "v0.14.60", True, ["FIX: b"], 0, None, edits=2),
            [
                "embeddington v0.14.53 is installed; v0.14.60 is out.",
                "- FIX: b",
                f"To get it: {UPDATE}",
                f"Your own edits in 2 files stop it. `{ASIDE}` offers to set them aside.",
            ],
        ),
        (
            News("v0.14.53", "v0.14.60", True, ["FIX: b"], 0, "It can't."),
            ["embeddington v0.14.53 is installed; v0.14.60 is out.", "- FIX: b", "It can't."],
        ),
        (
            News("v0.14.60", "v0.14.60", False, [], 0, None),
            ["embeddington v0.14.60 is the newest version."],
        ),
        (News("v0.14.60", None, False, [], 0, "It can't."), ["It can't."]),
    ],
    ids=["waiting", "waiting-short", "edits", "something else", "newest", "reason"],
)
def test_the_command_says_it(ctx_factory, monkeypatch, news, lines):
    monkeypatch.setattr(code_news, "look", lambda _ctx: news)
    ctx = ctx_factory(env={"PATH": ""})
    assert verbs.news_verb(SimpleNamespace(json=False), ctx) == 0
    assert ctx.console.file.getvalue().splitlines() == lines


def test_the_commands_in_the_news_are_for_this_persons_path(ctx_factory, monkeypatch):
    monkeypatch.setattr(path_shim, "_shell_finds_us", lambda env: env["PATH"] == "theirs")
    monkeypatch.setattr(code_news, "look", lambda _ctx: dataclasses.replace(WAITING, edits=1))
    ctx = ctx_factory(env={"PATH": "theirs"})
    assert verbs.news_verb(SimpleNamespace(json=False), ctx) == 0
    assert ctx.console.file.getvalue().endswith(
        "To get it: embeddington update\n"
        "Your own edits in 1 file stop it. "
        "`embeddington propose edits-aside` offers to set them aside.\n"
    )


def test_the_document(ctx_factory, monkeypatch, capsys):
    monkeypatch.setattr(code_news, "look", lambda _ctx: WAITING)
    assert verbs.news_verb(SimpleNamespace(json=True), ctx_factory()) == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema": 1,
        "kind": "news",
        "installed": "v0.14.53",
        "newest": "v0.14.60",
        "waiting": True,
        "notes": ["NEW: [red]a[/red]", "FIX: b"],
        "more": 4,
        "reason": None,
        "edits": 0,
    }


@pytest.mark.parametrize("as_json", [False, True])
def test_the_command_offline(ctx, repos, capsys, as_json):
    repos.origin.rename(repos.origin.with_name("moved"))
    assert verbs.news_verb(SimpleNamespace(json=as_json), ctx) == 1
    if as_json:
        doc = json.loads(capsys.readouterr().out)
        assert (doc["kind"], doc["error"]["code"]) == ("news", "EMB-13")
    else:
        assert "EMB-13" in ctx.console.file.getvalue()
    [card] = cards.recent_cards(ctx.state_dir())
    assert (card["code"], card["flow"]) == ("EMB-13", "news")


def test_the_apps_read_is_the_same_facts(ctx, repos):
    repos.publish(changelog("- **NEW: a thing**"), tag="v1.1.0")
    assert Bridge(ctx).news() == {
        "installed": "v1.0.0",
        "newest": "v1.1.0",
        "waiting": True,
        "notes": ["NEW: a thing"],
        "more": 0,
        "reason": None,
        "edits": 0,
    }
