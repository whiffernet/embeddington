"""Which newer version is out, and what it brings, before anybody updates.

It asks the branch that ``git pull``, and so an update, would take. Two things it must not do in
somebody's clone:

- ``git fetch --depth``: the next ``git pull --ff-only`` would fail for good.
- a plain ``git fetch``: it moves ``refs/remotes/…`` as a pull does, so an update that runs at the
  same moment can lose its pull ("cannot lock ref"). The news has a ref of its own, `REF`.
"""

import re
import shlex
from dataclasses import dataclass

from installer import path_shim, runlog, runner
from installer.engine import display, reading
from installer.errors import Evidence, SetupError

CHANGELOG_URL = "https://github.com/whiffernet/embeddington/blob/main/CHANGELOG.md"
REF = "refs/embeddington/news"
FETCH_SECONDS = 30
MOST_NOTES = 10
NOTE_LIMIT = 160
_NAME_LIMIT = 80
_SAID_LIMIT = 500
_USAGE = 129  # what git exits with for an option it doesn't know
_BOLD_START = re.compile(r"\*\*(.+?)\*\*")
NO_NEW_CODE = "so an update can't bring new code."
# What every surface says while files of a pull that stopped are left, and nothing else is
# in the way (`installer.engine.halfway`).
STOPPED = "An update stopped halfway"  # how each of these sentences starts
HALFWAY = f"{STOPPED}. The next one finishes it."


@dataclass(frozen=True)
class News:
    """What is out, next to what this clone has.

    Attributes:
        installed: This clone's version, or "unknown".
        newest: The version that is out, or None when it wasn't looked up.
        waiting: True when a newer version is out. With a `reason` or `edits` too, something here
            has to be settled before an update brings it.
        notes: The headlines of what it brings, newest first, `MOST_NOTES` at most.
        more: How many headlines were left out.
        reason: Why an update can't bring new code, and what to do or how to see more, or
            None. `HALFWAY` when the next update finishes one that stopped.
        edits: In how many files somebody's own edits stop the waiting version, when they can
            be set aside.
    """

    installed: str
    newest: str | None
    waiting: bool
    notes: list[str]
    more: int
    reason: str | None
    edits: int = 0


def look(ctx) -> News:
    """Ask the clone's remote what is out. The branch, the files and any edits stay as they are.

    Args:
        ctx: The EngineContext.

    Returns:
        The news.

    Raises:
        SetupError: EMB-11 without git; EMB-13 when the remote couldn't be asked; EMB-99 when
            git didn't answer in time.
    """
    with reading.limited(ctx) as ctx:
        return _look(ctx)


def _look(ctx) -> News:
    where, reason = followed(ctx)
    if where is None:
        return _stuck(ctx, reason)
    branch, remote, follows = where
    if not _fetched(ctx, remote, follows):
        return _stuck(
            ctx, f"The branch that {branch} follows is no longer published, {NO_NEW_CODE}"
        )
    # Both by their ids from here on: an update may move the branch in the meantime.
    mine, theirs = _git(ctx, "rev-parse", "HEAD", REF).out.split()
    return _compared(ctx, mine, theirs)


def followed(ctx):
    """The published branch that an update of this clone would pull.

    Args:
        ctx: The EngineContext.

    Returns:
        ``((branch, remote, follows), None)``: the clone's branch as a screen may show it, and
        which branch of which remote it follows. Or ``(None, reason)``: why an update can't
        bring new code.

    Raises:
        SetupError: EMB-11 without git.
    """
    head = _git(ctx, "symbolic-ref", "--quiet", "--short", "HEAD")
    if head.rc == 127:
        raise SetupError(
            "EMB-11",
            "git is not installed.",
            "Install git (xcode-select --install on macOS; apt/dnf install git on Linux), "
            "then try again.",
        )
    if head.rc == 1:
        # A Mac also answers 1 when a system upgrade took the tools that its git needs.
        broken = _git(ctx, "version")
        if broken.rc != 0:
            said = display.one_line(broken.err.partition("\n")[0], limit=NOTE_LIMIT)
            todo = " Try `xcode-select --install`." if ctx.platform == "darwin" else ""
            return None, f'git can\'t run ("{said}"), {NO_NEW_CODE}{todo}'
        return None, f"This clone isn't on a branch, {NO_NEW_CODE}{see_more(ctx)}"
    if head.rc != 0:
        return None, f"git can't read this folder, {NO_NEW_CODE}"
    branch = head.out.strip()
    remote, follows = (
        _git(ctx, "config", "--get", f"branch.{branch}.{key}").out.strip()
        for key in ("remote", "merge")
    )
    shown = display.one_line(branch, limit=_NAME_LIMIT)
    if not (remote and follows):
        reason = f"This clone is on the branch {shown}, which follows no published branch"
        return None, f"{reason}, {NO_NEW_CODE}{see_more(ctx)}"
    return (shown, remote, follows), None


def told(doc: dict, *, get_it: str, env=None) -> list[str]:
    """The news as the lines a person reads, in the command and in the app.

    Args:
        doc: A `News` as a dict.
        get_it: How to get a waiting version, such as ``embeddington update``.
        env: The environment whose PATH counts for a command (default: this process's).

    Returns:
        The lines.
    """
    if not doc["waiting"]:
        return [doc["reason"] or f"embeddington {doc['installed']} is the newest version."]
    lines = [f"embeddington {doc['installed']} is installed; {doc['newest']} is out."]
    lines += [f"- {note}" for note in doc["notes"]]
    if doc["more"]:
        lines.append(f"…and {doc['more']} more: {CHANGELOG_URL}")
    if doc["reason"]:
        lines.append(doc["reason"])
        if doc["reason"] != HALFWAY:
            return lines
    lines.append(f"To get it: {get_it}")
    if doc["edits"]:
        aside = path_shim.person_command("propose", "edits-aside", env=env)
        files = count_files(doc["edits"])
        lines.append(f"Your own edits in {files} stop it. `{aside}` offers to set them aside.")
    return lines


def count_files(count) -> str:
    """``1 file`` or ``N files``."""
    return "1 file" if count == 1 else f"{count} files"


def _git(ctx, *args, **how):
    # In English, because `_fetched` reads one message; and never a question to answer.
    env = {**ctx.env, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}
    cmd = ["git", "-C", str(ctx.repo_root), *args]
    return ctx.run(cmd, env=env, stdin_devnull=True, errors="replace", **how)


def see_more(ctx) -> str:
    """The command that shows how the clone stands, as a sentence that follows another one."""
    command = display.copyable(f"git -C {shlex.quote(str(ctx.repo_root))} status")
    return f" `{command}` shows more." if command else ""


def _described(ctx, commit):
    res = _git(ctx, "describe", "--tags", "--always", commit)
    return display.one_line(res.out, limit=_NAME_LIMIT) if res.rc == 0 else "unknown"


def _stuck(ctx, reason):
    return News(_described(ctx, "HEAD"), None, False, [], 0, reason)


def _fetched(ctx, remote, follows):
    """Bring what ``remote`` has on ``follows`` to `REF`; False when it has no such branch."""
    # An update's `git pull` reads FETCH_HEAD, so the news stays out of that file too.
    apart = "--no-write-fetch-head"
    what = ["--refmap=", remote, f"+{follows}:{REF}"]
    # ssh asks for a passphrase on the terminal, whatever GIT_TERMINAL_PROMPT says.
    how = {"timeout": FETCH_SECONDS, "own_session": True}
    try:
        res = _git(ctx, "fetch", "--quiet", apart, *what, **how)
        if res.rc == _USAGE:  # git before 2.29
            res = _git(ctx, "fetch", "--quiet", *what, **how)
    except runner.TimeoutExpired as exc:
        raise _unreachable(None, f"No answer in {FETCH_SECONDS} seconds.") from exc
    if res.rc == 0:
        return True
    if "couldn't find remote ref" in res.err.lower():
        return False
    # Redact first, then cut: half a URL would no longer be recognised as one.
    said = runlog.redact_urls(res.err).strip()[-_SAID_LIMIT:]
    raise _unreachable(res.rc, "\n".join(display.clean(line) for line in said.splitlines()))


def _unreachable(exit_code, said):
    fix = "Check your connection or proxy, then try again."
    if "permission denied (publickey" in said.lower():
        # In a terminal `git pull` asks for the passphrase and works; here nothing may ask.
        fix = "If your SSH key has a passphrase, load it with ssh-add, then try again."
    return SetupError(
        "EMB-13",
        "Couldn't ask the embeddington repository what is new.",
        fix,
        evidence=Evidence("git fetch", exit_code, said),
    )


def own_commits(ctx, mine, theirs):
    """Why an update can't bring ``theirs``, when this clone has commits of its own.

    Args:
        ctx: The EngineContext.
        mine: The clone's commit.
        theirs: The published one.

    Returns:
        The sentence, or None when ``mine`` has only published commits.
    """
    if _git(ctx, "merge-base", "--is-ancestor", mine, theirs).rc == 0:
        return None
    out, what = "Nothing newer", "the next version"
    if _git(ctx, "merge-base", "--is-ancestor", theirs, mine).rc != 0:
        out, what = _described(ctx, theirs), "it"
    has = "this clone has commits the published branch doesn't have"
    return f"{out} is out, but {has}, so an update can't bring {what}.{see_more(ctx)}"


def _compared(ctx, mine, theirs):
    """The news for two commits: the clone's own, and the one that is out."""
    from installer.engine import edits_change, halfway  # they import this module

    installed, newest = _described(ctx, mine), _described(ctx, theirs)
    reason = own_commits(ctx, mine, theirs)
    if reason:
        return News(installed, newest, False, [], 0, reason)
    files, why_not = edits_change.looked(ctx)
    reason = " ".join(why_not) if why_not else None
    if not files and reason is None:
        reason = halfway.line(ctx)
    if mine == theirs:
        return News(installed, newest, False, [], 0, reason)
    notes = _notes(ctx, mine, theirs)
    more = max(0, len(notes) - MOST_NOTES)
    return News(installed, newest, True, notes[:MOST_NOTES], more, reason, len(files))


def _notes(ctx, mine, theirs):
    """The headline of each changelog item that ``theirs`` has and ``mine`` doesn't."""
    old, new = (
        _git(ctx, "cat-file", "blob", f"{commit}:CHANGELOG.md").out.split("\n")
        for commit in (mine, theirs)
    )
    had = set(old)
    items = (line[2:] for line in new if line.startswith("- ") and line not in had)
    return [note for note in map(_headline, items) if note]


def _headline(item):
    bold = _BOLD_START.match(item)
    # A bold start that ends on a later line has only its opening asterisks here.
    text = bold.group(1) if bold else item.removeprefix("**")
    return display.one_line(text, limit=NOTE_LIMIT)
