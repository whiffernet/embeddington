"""A person's own edits that keep new code out, and the change that sets just those aside.

An update brings new code with ``git pull --ff-only``. It stops when somebody edited a file that
the new version changes too, and then every later update stops there as well. The kind
``edits-aside`` puts the edits in those files in git's stash; all other edits stay in effect.

In somebody's clone nothing here runs ``git reset``, ``clean``, ``checkout`` or ``stash drop``,
and untracked files are never touched.
"""

import hashlib
import shlex
from pathlib import Path

import installer.handover  # noqa: F401 - first: it ends an older version's update

# isort: split
from installer import path_shim
from installer.engine import clone, code_news, display, halfway, pull
from installer.engine.changes import Preview, register
from installer.engine.code_news import count_files
from installer.engine.levels import Level
from installer.errors import Evidence, SetupError

KIND = "edits-aside"
MOST_NAMES = 20
_NAME_LIMIT = 120
_SAID_LIMIT = 200
_STASH = "refs/stash"
_UNMERGED = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})
_CANT = "Your own edits keep new code out, and they can't be set aside: "


def looked(ctx, *, pulled=False):
    """What keeps new code out of this clone, and whether setting edits aside would help.

    No network is used: what is out is known from the last pull or the last look at the news.

    Args:
        ctx: The EngineContext.
        pulled: True right after a pull that failed. When it didn't reach the published
            repository, that was the reason, and none is looked for here.

    Returns:
        ``(files, None)``: the files that a person edited and the new version changes too,
        sorted, with a name that isn't UTF-8 spelled as `os.fsdecode` does. No files when
        nothing is known to be in the way. Or ``([], (sentence, fix))`` when it is something
        that setting edits aside doesn't solve.

    Raises:
        SetupError: EMB-11 without git.
    """
    here = _status(ctx)
    if clone.merging(ctx):
        said = f"A merge or cherry-pick in this clone isn't finished, {code_news.NO_NEW_CODE}"
        return _stopped(ctx, said + code_news.see_more(ctx), "Finish it or abort it")
    for state, name in here:
        if state in _UNMERGED:
            said = f"git still counts {_shown(name)} as unsettled, {code_news.NO_NEW_CODE}"
            return _stopped(ctx, said + code_news.see_more(ctx), f"Edit it, run {_add(ctx, name)}")
    where, reason = code_news.followed(ctx)
    theirs = pull.merges(ctx) if pulled else None  # what that pull was bringing
    if where is None:
        # git can bring one here all the same. Then what stopped it counts, if it is known, but
        # not edits: setting them aside is offered only on a branch that follows a published one.
        _files, why_not = _stands(ctx, here, theirs) if theirs else (None, None)
        if why_not:
            return [], why_not
        works = clone.commit(ctx, "HEAD") is not None
        back = "Get this folder back on the published branch"
        return _stopped(ctx, reason, back if works else "Get git to work here")
    # Not earlier: what is above stops a pull whether or not it reaches anybody.
    if pulled and clone.commit(ctx, "FETCH_HEAD") is None:
        return [], None
    theirs = theirs or clone.published(ctx)
    return _stands(ctx, here, theirs) if theirs else ([], None)


def _stands(ctx, here, theirs):
    """`looked`'s answer for what is changed ``here`` and the commit ``theirs`` to bring."""
    reason = code_news.own_commits(ctx, "HEAD", theirs)
    if reason:
        return _stopped(ctx, reason, "Move them to a branch of their own")
    if here:  # what a pull that stopped halfway left is nobody's edit
        left = set(halfway.left_behind(ctx))
        here = [one for one in here if one[1] not in left]
    added = clone.added(ctx, "HEAD", theirs)
    ignored = [name for name, same in pull.ignored(ctx, theirs, added).items() if not same]
    here += [("??", name) for name in ignored]  # git pull would delete these without a word
    return _met(ctx, here, clone.changes(ctx, "HEAD", theirs))


OWN_EDITS = "Your own edits in "  # how `keep_out` starts, by which `status` knows it


def keep_out(count):
    """The sentence every surface says while edits in ``count`` files keep new code out."""
    return f"{OWN_EDITS}{count_files(count)} keep new code out."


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
        copied = any(s[0] not in " ?" and name not in files for s, name in _status(ctx))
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
                f"Your edits in {count_files(count)} that the new version changes too:",
                *names,
                f"Checksum of these edits: {_checksum(ctx, files)}",
            ],
            after=[
                after,
                "Your other edits and files stay as they are.",
                *(["git's stash also gets a copy of your other staged edits."] if copied else []),
            ],
            steps=[f"Move these edits to {stash}."],
            backup=f"The edits themselves, in {stash}.",
            undo=(
                f"{_command(ctx, 'stash', 'pop') or 'git stash pop, in the clone,'} puts them "
                "back. It takes the newest entry: if you have stashed something since, git stash "
                "list shows which is which. If the update changed the same lines, git marks both "
                "and keeps the entry: edit the file, then run git add on it."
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

    def took(self, ctx, params):
        """True: `apply` raises when git couldn't.

        A look back could only be wrong. A pull that starts at once writes the files before
        git's index, and until it is done they look edited.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            True.
        """
        return True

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
            f"Your edits in {count_files(len(files))} are set aside in git's stash. "
            "The next update can bring the new code."
        )

    def _files(self, ctx, params):
        if params:
            command = path_shim.person_command("propose", KIND, env=ctx.env)
            raise SetupError(
                "EMB-72",
                f"The {KIND} change takes no settings, but got: {', '.join(sorted(params))}.",
                f"Propose it on its own: {command}",
                fix_command=command,
            )
        files, why_not = looked(ctx)
        if why_not:
            raise SetupError("EMB-72", *why_not)
        return files


# --- reading the clone -------------------------------------------------------------------------


def _status(ctx):
    """What is changed here, as git's two columns and the name; none when git can't tell."""
    how = ("--porcelain=v1", "-z", "--no-renames", "--untracked-files")
    said = clone.git(ctx, "status", *how, exact=True).out
    return [(entry[:2], entry[3:]) for entry in said.split("\0") if entry]


def _met(ctx, here, names):
    """`looked`'s answer for what is changed ``here`` and the ``names`` that an update changes."""
    meets = clone.meets(names)
    edited = {name: state for state, name in here if state != "??" and name in names}
    for state, name in here:
        own = name.rstrip("/")  # a repository of its own is listed as a folder
        # Taken out of git's index only (`git rm --cached`), a file is in both lists.
        met = own not in edited and meets(own)
        if state == "??" and met:
            said = "The new version has a file where you have one that git doesn't track"
            return _stopped(ctx, f"{said}: {_shown(own)}.", "Move yours out of the way")
        if met:  # `git pull` would delete it without a word, to make a file of its folder
            said = "The new version changes the place where you have a new file that you staged"
            unstage = _command(ctx, "rm", "--cached", "--", own) or "git rm --cached"
            fix = f"Move yours out of the way, run `{unstage}`"
            return _stopped(ctx, f"{said}: {_shown(own)}.", fix)
        if state == " A" and edited:  # wherever it is, no stash works then
            said = f"{_CANT}{_shown(name)} was only announced to git, with `git add -N`."
            return _stopped(ctx, said, f"Run {_add(ctx, name)}")
    for name, state in edited.items():
        if " " not in state:  # `git stash pop` would bring back only the folder's
            said = f"the staged version of {_shown(name)} differs from the one in the folder."
            return _stopped(ctx, _CANT + said, f"Run {_add(ctx, name)} or unstage it")
        if _replaced(ctx, name):  # `git restore` would delete that, and what git ignores in it
            said = f"{_CANT}something else stands where {_shown(name)} was."
            return _stopped(ctx, said, "Move it out of the way")
    return sorted(edited), None


def _stopped(ctx, sentence, fix):
    update = path_shim.person_command("update", env=ctx.env)
    return [], (sentence, f"{fix}, then run `{update}`.")


def _replaced(ctx, name):
    """True when a folder or a link stands where the file was, or anything but a folder above."""
    path, *above = (Path(ctx.repo_root) / one for one in (name, *clone.parents(name)))
    return path.is_symlink() or path.is_dir() or any(a.is_symlink() or a.is_file() for a in above)


def _checksum(ctx, files):
    """What makes edits other edits: a change of them, or of what is staged, changes this."""
    how = ("--binary", "--no-color", "--no-ext-diff", "--no-textconv")
    folder, staged = (
        clone.git(ctx, "diff", *how, *which, "HEAD", "--", *files).out
        for which in ((), ("--cached",))
    )
    both = f"{folder}\0{staged}".encode("utf-8", "surrogateescape")
    return hashlib.sha256(both).hexdigest()[:12]


def _state(ctx, files):
    """How these files stand, to tell whether a stash that failed changed anything."""
    return [one for one in _status(ctx) if one[1] in files], _checksum(ctx, files)


# --- setting aside -----------------------------------------------------------------------------


def _stash(ctx, files):
    """Stash the edits in ``files``; when git can't, put everything back and raise EMB-82.

    Returns:
        False when git found nothing to stash: the files were only taken out of its index.
    """
    known = set(clone.git(ctx, "ls-files", "-z", "--", *files).out.split("\0"))
    # `stash push` refuses a name that isn't in the index: a staged deletion, or the old name of
    # a moved file. The published entry goes back in, which loses nothing: there was none.
    gone = [name for name in files if name not in known]
    before, entry = _state(ctx, files), clone.commit(ctx, _STASH)
    done = clone.git(ctx, "restore", "--staged", "--", *gone) if gone else None
    if done is None or done.rc == 0:
        # A name of its own, because a stash is a commit and many people never told git theirs.
        who = ("-c", "user.name=embeddington", "-c", "user.email=embeddington@localhost")
        done = clone.git(ctx, *who, "stash", "push", "--message", _message(ctx), "--", *files)
    made = clone.commit(ctx, _STASH) != entry
    if done.rc == 0:
        return made
    if made:
        # It failed while it was emptying the files: some are gone, and in the entry.
        clone.git(ctx, "restore", f"--source={_STASH}^2", "--staged", "--", *files)
        clone.git(ctx, "restore", f"--source={_STASH}", "--worktree", "--", *files)
    if gone:
        clone.git(ctx, "update-index", "--force-remove", "--", *gone)
    raise _failure(ctx, done, made=made, whole=_state(ctx, files) == before)


def _failure(ctx, done, *, made, whole):
    text = display.one_line(done.err or done.out, limit=_SAID_LIMIT).rstrip(".")
    said = f": {text}." if text else ", and didn't say why."
    again = path_shim.person_command("propose", KIND, env=ctx.env)
    # `git stash` says nothing when another command holds the index.
    locked = not text or ".lock" in text
    fix = "Close any other git command in this clone" if locked else "Settle what git says"
    fix += ", then propose the change again."
    if not whole:
        kept = "Some of your edits are only in git's stash now."
        again = _command(ctx, "stash", "show", "-p")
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


def _message(ctx):
    return f"embeddington: set aside {ctx.now().isoformat(timespec='seconds')}"


def _command(ctx, *words):
    return display.copyable(shlex.join(("git", "-C", str(ctx.repo_root), *words)))


def _add(ctx, name):
    return f"`{_command(ctx, 'add', name) or 'git add'}`"


def _shown(name):
    return display.one_line(display.clean(name), limit=_NAME_LIMIT)


register(EditsAside())
