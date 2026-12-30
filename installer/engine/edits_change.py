"""A person's own edits that keep new code out, and the change that sets just those aside.

An update brings new code with ``git pull --ff-only``. It stops when somebody edited a file that
the new version changes too, and then every later update stops there as well. The kind
``edits-aside`` puts the edits in those files in git's stash; all other edits stay in effect.

In somebody's clone nothing here runs ``git reset``, ``clean``, ``checkout`` or ``stash drop``,
and untracked files are never touched.
"""

import hashlib
import os
import shlex
from pathlib import Path
from typing import NamedTuple

from installer import path_shim
from installer.engine import code_news, display
from installer.engine.changes import Preview, register
from installer.engine.levels import Level
from installer.errors import Evidence, SetupError

KIND = "edits-aside"
MOST_NAMES = 20
_NAME_LIMIT = 120
_SAID_LIMIT = 200
_STASH = "refs/stash"
_UNMERGED = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})
_THEN_UPDATE = "then run `embeddington update`."


def in_the_way(run, repo_root, theirs, *, env=None):
    """The files that a person edited here and that ``theirs`` changes too.

    ``git pull --ff-only`` stops at these and at no other edit.

    Args:
        run: A `runner.run`-compatible callable.
        repo_root: The clone.
        theirs: The commit that an update would bring, in any form git reads.
        env: The environment for git (default: this process's).

    Returns:
        Their paths in the clone, sorted; empty when git can't read it. Staged, deleted and
        moved files count, untracked ones don't. A name that isn't UTF-8 is spelled as
        `os.fsdecode` does.
    """
    return _met(run, repo_root, theirs, env).edited


def to_set_aside(ctx, theirs=None):
    """The files to set aside so that an update can bring new code.

    Args:
        ctx: The EngineContext.
        theirs: The commit that is out, for a caller that has just looked. Otherwise it is what
            the last pull or the last look at the news found; no network is used.

    Returns:
        What `in_the_way` finds. Empty when setting it aside can't be done or wouldn't help: the
        clone isn't on the published branch, a merge isn't finished, or an untracked file is in
        the way too.
    """
    try:
        return _looked(ctx, theirs)[0]
    except SetupError:  # no git
        return []


def keep_out(count):
    """The sentence every surface says while edits in ``count`` files keep new code out."""
    return f"Your own edits in {_files(count)} keep new code out."


def advice(waiting, env=None):
    """How to set the edits that keep new code out aside, as a sentence after `keep_out`'s.

    Args:
        waiting: The id of the change that waits for the person's OK, or None.
        env: The environment whose PATH counts (default: this process's).

    Returns:
        The sentence, with the command to run.
    """
    if waiting is None:
        command = path_shim.person_command("propose", KIND, env=env)
        return f"To set them aside, run: {command}"
    update = path_shim.person_command("update", env=env)
    return f"To set them aside, run: {path_shim.approve_command(waiting, env)}, then: {update}"


class EditsAside:
    """Put a person's edits in the files that keep new code out in git's stash.

    It takes no params: which files these are is read from the clone each time. A no stands
    while the same edits are in the way of an update, whatever version that would bring.
    """

    kind = KIND
    level = Level.PREVIEW_FIRST

    def preview(self, ctx, params):
        """Describe which edits would be set aside now.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            The Preview.

        Raises:
            SetupError: EMB-72 for params, or when setting edits aside can't be done here or
                wouldn't bring new code; EMB-11 without git.
        """
        files = self._files(ctx, params)
        title = "Set your own edits aside, so that an update can bring new code"
        if not files:
            nothing = ["None of your edits keeps new code out."]
            undo = "Nothing to undo: no change is needed."
            return Preview(title, before=nothing, after=nothing, steps=[], backup=None, undo=undo)
        count = len(files)
        names = [f"- {_shown(name)}" for name in files[:MOST_NAMES]]
        if count > MOST_NAMES:
            names.append(f"…and {count - MOST_NAMES} more")
        if count == 1:
            after = "That file is as the installed version has it."
        else:
            after = f"Those {count} files are as the installed version has them."
        stash = f'git\'s stash, as "{_message(ctx)}"'
        return Preview(
            title=title,
            before=[
                f"Your edits in {_files(count)} that the new version changes too:",
                *names,
                f"Checksum of these edits: {_checksum(ctx, files)}",
            ],
            after=[after, "Your other edits and files stay as they are."],
            steps=[f"Move these edits to {stash}."],
            backup=f"The edits themselves, in {stash}.",
            undo=(
                f"{_command(ctx, 'stash pop') or 'git stash pop, in the clone,'} puts them back. "
                "If the update changed the same lines, git marks both and keeps the stash."
            ),
        )

    def is_done(self, ctx, params):
        """True when no edit keeps new code out.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            Whether there is nothing to set aside.

        Raises:
            SetupError: As `preview`.
        """
        return not self._files(ctx, params)

    def apply(self, ctx, params):
        """Stash the edits in the files that are in the way, and no others.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            One line saying how many files' edits were set aside.

        Raises:
            SetupError: EMB-82 when git couldn't; the edits are put back as they were. EMB-72
                as `preview`.
        """
        files = self._files(ctx, params)
        if not (files and _stash(ctx, files)):
            return "None of your edits keeps new code out any more."
        return (
            f"Your edits in {_files(len(files))} are set aside in git's stash. The next update "
            "can bring the new code."
        )

    def _files(self, ctx, params):
        if params:
            raise SetupError(
                "EMB-72",
                f"The {KIND} change takes no settings, but got: {', '.join(sorted(params))}.",
                f"Propose it on its own: embeddington propose {KIND}",
                fix_command=f"embeddington propose {KIND}",
            )
        files, why_not = _looked(ctx)
        if why_not:
            raise SetupError("EMB-72", *why_not)
        return files


# --- reading the clone -------------------------------------------------------------------------


class _Met(NamedTuple):
    """Where the changes in a clone and those of a newer version meet."""

    edited: list[str]
    untracked: list[str]
    unmerged: bool


def _met(run, repo_root, theirs, env):
    changed = _run_git(
        run, repo_root, env, "diff-tree", "-r", "-z", "--name-only", "--no-renames", "HEAD", theirs
    )
    here = _run_git(
        run, repo_root, env, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files"
    )
    if changed.rc != 0 or here.rc != 0:
        return _Met([], [], False)
    names = set(filter(None, changed.out.split("\0")))
    folders = {folder for name in names for folder in _parents(name)}
    edited, untracked, states = [], [], set()
    for entry in filter(None, here.out.split("\0")):
        state, name = entry[:2], entry[3:]
        states.add(state)
        if state != "??":
            edited += [name] if name in names else []
            continue
        own = name.rstrip("/")  # a repository of its own is listed as a folder
        if own in names or own in folders or not names.isdisjoint(_parents(own)):
            untracked.append(own)
    # Taken out of git's index only (`git rm --cached`), a file is in both lists.
    untracked = sorted(set(untracked) - set(edited))
    return _Met(sorted(edited), untracked, not states.isdisjoint(_UNMERGED))


def _looked(ctx, theirs=None):
    """The files to set aside and None, or no files and the ``(sentence, fix)`` that says why."""
    if theirs is None:
        where, reason = code_news.followed(ctx)
        if where is None:
            return [], (reason, f"Switch to the published branch, {_THEN_UPDATE}")
        theirs = _published(ctx)
        if theirs is None or theirs == _commit(ctx, "HEAD"):
            return [], None
        if not _leads_to(ctx, "HEAD", theirs):
            own = code_news.UNPUBLISHED[0].upper() + code_news.UNPUBLISHED[1:]
            return [], (
                f"{own}, {code_news.NO_NEW_CODE}{code_news.see_more(ctx)}",
                f"Move them to a branch of their own, {_THEN_UPDATE}",
            )
    met = _met(ctx.run, ctx.repo_root, theirs, _env(ctx))
    if not met.edited:
        return [], None
    if met.unmerged or _commit(ctx, "MERGE_HEAD") or _commit(ctx, "CHERRY_PICK_HEAD"):
        return [], (
            "A merge or cherry-pick in this clone isn't finished, so git can't set your edits "
            f"aside.{code_news.see_more(ctx)}",
            f"Finish it or abort it, {_THEN_UPDATE}",
        )
    if met.untracked:
        return [], (
            "The new version has a file where you have one that git doesn't track: "
            f"{_shown(met.untracked[0])}.",
            f"Move yours out of the way, {_THEN_UPDATE}",
        )
    return met.edited, None


def _published(ctx):
    """The newest commit that is known to be out: a pull's, or the one the news found later."""
    pulled, news = _commit(ctx, "@{upstream}"), _commit(ctx, code_news.REF)
    if news and (pulled is None or _leads_to(ctx, pulled, news)):
        return news
    return pulled


def _commit(ctx, name):
    res = _git(ctx, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
    return res.out.strip() if res.rc == 0 else None


def _leads_to(ctx, older, newer):
    return _git(ctx, "merge-base", "--is-ancestor", older, newer).rc == 0


def _checksum(ctx, files):
    """What makes edits other edits: a change of them after the preview changes this."""
    how = ("--binary", "--no-color", "--no-ext-diff", "--no-textconv")
    text = _git(ctx, "diff", *how, "HEAD", "--", *files).out
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:12]


def _state(ctx, files):
    """How these files stand, to tell whether a stash that failed changed anything."""
    how = ("--porcelain=v1", "-z", "--no-renames", "--untracked-files=no")
    return _git(ctx, "status", *how, "--", *files).out, _checksum(ctx, files)


# --- setting aside -----------------------------------------------------------------------------


def _stash(ctx, files):
    """Stash the edits in ``files``; when git can't, put everything back and raise EMB-82.

    Returns:
        False when git found nothing to stash: the files were only taken out of its index.
    """
    known = set(_git(ctx, "ls-files", "-z", "--", *files).out.split("\0"))
    # `stash push` refuses a name that isn't in the index: a staged deletion, or the old name of
    # a moved file. The published entry goes back in, which loses nothing: there was none.
    gone = [name for name in files if name not in known]
    before, entry = _state(ctx, files), _commit(ctx, _STASH)
    done = _git(ctx, "restore", "--staged", "--", *gone) if gone else None
    if done is None or done.rc == 0:
        # A name of its own, because a stash is a commit and many people never told git theirs.
        who = ("-c", "user.name=embeddington", "-c", "user.email=embeddington@localhost")
        done = _git(ctx, *who, "stash", "push", "--message", _message(ctx), "--", *files)
    made = _commit(ctx, _STASH) != entry
    if done.rc == 0:
        return made
    if made:
        # It failed while it was emptying the files: some are gone, and in the entry.
        _git(ctx, "restore", f"--source={_STASH}^2", "--staged", "--", *files)
        free = [name for name in files if _is_free(Path(ctx.repo_root), name)]
        if free:
            _git(ctx, "restore", f"--source={_STASH}", "--worktree", "--", *free)
    if gone:
        _git(ctx, "update-index", "--force-remove", "--", *gone)
    raise _failure(ctx, done, made=made, whole=_state(ctx, files) == before)


def _is_free(root, name):
    """False where git would delete a folder, or a file in a folder's place, to write ``name``."""
    path = root / name
    above = (root / folder for folder in _parents(name))
    return (path.is_symlink() or not path.is_dir()) and all(
        folder.is_dir() and not folder.is_symlink() for folder in above if os.path.lexists(folder)
    )


def _failure(ctx, done, *, made, whole):
    text = display.one_line(done.err or done.out, limit=_SAID_LIMIT).rstrip(".")
    said = f": {text}." if text else ", and didn't say why."
    again = f"embeddington propose {KIND}"
    fix = "Close any other git command in this clone, then propose the change again."
    if not whole:
        kept = "Some of your edits are only in git's stash now."
        again = _command(ctx, "stash show -p")
        fix = "Look at what the stash has, and take it from there."
    elif made:
        kept = "Your edits are still in place; git's stash has a copy."
    else:
        kept = "Your edits are still in place."
    return SetupError(
        "EMB-82",
        f"git couldn't set your edits aside{said} {kept}",
        fix,
        fix_command=again,
        evidence=Evidence("git stash push", done.rc, text),
    )


# --- small things ------------------------------------------------------------------------------


def _run_git(run, repo_root, env, *args):
    # Without optional locks: an update that runs at the same moment would fail on one.
    cmd = ["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(repo_root), *args]
    return run(cmd, env=env, stdin_devnull=True, errors="surrogateescape")


def _git(ctx, *args):
    return _run_git(ctx.run, ctx.repo_root, _env(ctx), *args)


def _env(ctx):
    return {**ctx.env, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}


def _message(ctx):
    return f"embeddington: set aside {ctx.now().isoformat(timespec='seconds')}"


def _command(ctx, what):
    return display.copyable(f"git -C {shlex.quote(str(ctx.repo_root))} {what}")


def _parents(name):
    parts = name.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def _shown(name):
    return display.one_line(display.clean(name), limit=_NAME_LIMIT)


def _files(count):
    return "1 file" if count == 1 else f"{count} files"


register(EditsAside())
