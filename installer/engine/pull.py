"""How an update brings new code: fetch it, look at what it would delete here, let git apply it.

``git pull --ff-only`` deletes some of a person's files without a word. Who refuses what:

- Edits and untracked files: git, always.
- Ignored files where the new version has one of its own: git too, with ``--no-overwrite-ignore``.
  Git looks again itself, so this holds for one that is saved after our look, too. The exception
  is when each one in the way was as published at the look: then git may overwrite them, also one
  that is edited in the milliseconds until it does.
- Staged files in a folder that becomes a file, or that took the place of a file that the new
  version deletes: nothing makes git refuse these, so `_staged` looks. It is the last command
  before git applies. A file that is staged between the two is still lost from the folder;
  ``git fsck --lost-found`` finds it.

install.sh pulls before this program is there, so its ``newest_code`` does the same in a few lines.
``tests/installer/engine/test_pull.py`` runs one table of cases through both.
"""

import os
from pathlib import Path

from installer.engine import clone, halfway
from installer.errors import SetupError
from installer.runner import RunResult

_FETCHES = 3


class Refused(RunResult):
    """A pull that this program stopped, and not git: ``err`` is a sentence for a person."""


def newest(ctx):
    """Bring the newest published version, unless something of a person's would be lost.

    Args:
        ctx: The EngineContext.

    Returns:
        The RunResult: rc 0 when the newest version is in place. Else nothing was applied, and
        ``err`` is what git said, or `Refused`'s sentence.
    """
    for _again in range(_FETCHES):
        fetched = _git(ctx, "fetch")
        if fetched.rc != 0:
            return fetched
        # Two fetches at once share one file. It is empty when the other has just begun, and has
        # several commits when a version came out in between.
        found = _fetched(ctx)
        if found is not None and len(found) < 2:
            break
    else:
        if found is None:
            return Refused(1, "", "something else fetches here at the same moment. Try again.")
        said = "git fetched several versions, and it isn't clear which is meant. Try again."
        look = "git config --get-regexp '^branch.*merge$'"
        return Refused(1, "", f"{said} If it stays, `{look}` shows more than one for a branch.")
    if not found:
        return _why_not(ctx)
    old = clone.commit(ctx, "HEAD")
    if old is None:
        return Refused(1, "", "this folder has no version yet, or git can't read it.")
    try:
        with halfway.my_turn(ctx):
            return _apply(ctx, old, found[0])
    except SetupError as err:
        return Refused(1, "", f"{err.friendly.rstrip('.')}.")


def merges(ctx):
    """The commit that the last fetch marked for merging, or None without exactly one.

    It isn't always the followed branch's: after ``git clone --depth 1`` git fetches one branch,
    and pulls it on a branch that follows nothing, too.
    """
    found = _fetched(ctx) or []
    return clone.commit(ctx, found[0]) if len(found) == 1 else None


def ignored(ctx, newer, added):
    """The files that git ignores here, where ``newer`` adds one of its own.

    Only the places of the added files are looked at, however much is ignored elsewhere.

    Args:
        ctx: The EngineContext.
        newer: The commit to bring.
        added: The names of the files that it adds.

    Returns:
        ``{name: whether it is as newer has it}``. A folder's name ends with a slash.
    """
    places = {place for name in added if (place := _taken(ctx, name))}
    if not places:
        return {}
    how = ("--porcelain=v1", "-z", "--no-renames", "--untracked-files=normal", "--ignored")
    said = clone.git(ctx, "status", *how, "--", *sorted(places), exact=True).out
    found = {entry[3:] for entry in said.split("\0") if entry.startswith("!!")}
    # Of a folder that is ignored as a whole git gives only the name. What counts is the file
    # in it, unless all of the folder is in the way.
    whole = tuple(name for name in found if name.endswith("/") and name[:-1] not in places)
    within = {place for place in places if place.startswith(whole)} if whole else set()
    names = sorted(within | {name for name in found if not any(p.startswith(name) for p in within)})
    return halfway.same_as(ctx, newer, names)


def _why_not(ctx):
    """Let git say why it has nothing to merge here, without letting it merge.

    It fetches again for that, and by then another git may have marked something. So it gets an
    index that it can't lock: it does that first, and without it writes no file and moves no HEAD.
    Nor may it clean up then: what is staged would look unused to it.
    """
    nowhere = halfway.git_path(ctx, "embeddington-nowhere/index")
    if nowhere is None:
        return Refused(1, "", "git can't read this folder.")
    env = {**ctx.env, "GIT_INDEX_FILE": str(nowhere.absolute())}
    quiet = ("-c", "gc.auto=0", "-c", "maintenance.auto=false")
    return _git(ctx, *quiet, "pull", "--ff-only", "--no-rebase", env=env)


def _apply(ctx, old, new):
    # Overwriting is right only when each of them is what it is overwritten with.
    added = clone.added(ctx, old, new)
    same = ignored(ctx, new, added)
    how = () if same and all(same.values()) else ("--no-overwrite-ignore",)
    gone = clone.changes(ctx, old, new, "--diff-filter=D")
    try:
        lost = _staged(ctx, added | gone) if added or gone else []
    except LookupError:
        return Refused(1, "", "git couldn't tell what is staged here.")
    if lost:
        names = ", ".join(halfway.shown(name) for name in lost[:3])
        more = f" and {len(lost) - 3} more" if len(lost) > 3 else ""
        return Refused(
            1, "", f"It would delete what you staged: {names}{more}. Move it away first."
        )
    return _git(ctx, "merge", "--ff-only", *how, new)


def _staged(ctx, names):
    """The staged files below one of ``names``, which the new version adds or deletes.

    Raises:
        LookupError: When git can't tell.
    """
    how = ("--cached", "-z", "--name-only", "--no-renames", "--diff-filter=d", "HEAD")
    case = clone.git(ctx, "config", "--type=bool", "--get", "core.ignoreCase").out.strip()
    alike = str.casefold if case == "true" else str
    files = {alike(name) for name in names}
    staged = clone.git(ctx, "diff-index", *how, exact=True)
    if staged.rc != 0:
        raise LookupError
    return [
        n
        for n in staged.out.split("\0")
        if not files.isdisjoint(alike(one) for one in clone.parents(n))
    ]


def _taken(ctx, name):
    """What already stands where a file goes: its own name, or what is no folder above it."""
    for place in (*clone.parents(name), name):
        path = Path(ctx.repo_root) / place
        if place == name or path.is_symlink() or not path.is_dir():
            return place if os.path.lexists(path) else None
    return None


def _fetched(ctx):
    """The commits that git's last fetch marked for merging, or None when its file is empty.

    Each one once: when two fetches overlap, both write their line.
    """
    path = halfway.git_path(ctx, "FETCH_HEAD")
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path else []
    except OSError:
        lines = []
    fields = [line.split("\t") for line in lines]
    return list(dict.fromkeys(one[0] for one in fields if one[1:2] == [""])) if fields else None


def _git(ctx, *args, env=None):
    """As a person would run it: in their language, and at a terminal ssh can ask something."""
    cmd = ["git", "-C", str(ctx.repo_root), *args]
    return ctx.run(cmd, env=env or ctx.env, errors="replace")
