"""A ``git pull`` that stopped halfway: which files it left behind, and how the next update goes on.

When the disk fills, or git can't write in a folder, a pull stops with some files as in the new
version, others deleted and one cut off, while the clone is still at the old commit. git then
takes all of them for a person's edits, and refuses every later pull.

A file counts as left behind only when nothing in it can be a person's: its content, in the folder
and in git's index, is published. What isn't sure is theirs. In somebody's clone nothing here runs
``git reset``, ``clean``, ``checkout``, ``rm`` or ``stash``, and no lock file is removed.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from installer import path_shim, runlog
from installer.engine import clone, code_news, display, levels
from installer.errors import Evidence, SetupError

_SAID_LIMIT = 200
_NAME_LIMIT = 120
_AT_ONCE = 20
_PATIENCE = 60  # seconds to wait for another update
_NOTE = "embeddington-halfway"  # in the clone's git folder
_CHANGED = "something changed these files while they were being finished"
_FILE, _PROGRAM, _LINK = "100644", "100755", "120000"
_STARTS = ("error: ", "fatal: ")
_THEIRS = ("?", "?")  # no version has this entry: it can't be read, or is no file or link


def left_behind(ctx):
    """The files that a pull which stopped halfway left in this clone.

    No network is used, and nothing is changed. Each version from the clone's commit to the newest
    one that is known to be out counts, because the pull may have been bringing an older one.

    Args:
        ctx: The EngineContext.

    Returns:
        Their names, sorted, spelled as `edits_change.looked` does. Empty when there are none,
        when none of them would stop the next pull, or when git can't tell.
    """
    found = _looked(ctx)
    return found.left if found else []


def finish(ctx):
    """Bring the files that `left_behind` names to the newest version, and no others.

    Afterwards a pull can go on, and it brings what isn't there yet. Nothing is done while
    something else is in the way too. When this stops partway, by an error or a kill, the next
    call goes on from there.

    Args:
        ctx: The EngineContext.

    Returns:
        How many files there were.

    Raises:
        SetupError: EMB-82, with git's own words, when git couldn't.
    """
    from installer.engine import edits_change  # imports this module

    if not left_behind(ctx):
        return 0
    with my_turn(ctx):
        found = _looked(ctx)
        if found is None:
            return 0
        try:
            in_the_way = any(edits_change.looked(ctx))
        except SetupError:  # without git
            return 0
        if in_the_way:
            return 0
        _bring(ctx, found)
        return len(found.left)


def settle(ctx, names=(), since=None):
    """After a pull that worked: see that the files that were left behind are as in HEAD.

    A pull brings only what differs between the two commits, so it doesn't mend a file that is
    missing or cut off for another reason. That is done here, and nothing else is touched.

    Args:
        ctx: The EngineContext.
        names: Files to look at besides those that `finish` handled.
        since: The clone's commit before the pull. The note of a finish counts when it was
            written for that one, too.

    Returns:
        None when they all are. Else, as sentences, which ones have content that can be a
        person's, and what to do. The files of a note that no longer counts are named too:
        nothing is written over them, and one can still be cut off. Each run names them until
        a person started one.

    Raises:
        SetupError: EMB-82 when a file couldn't be put right. The next update tries again.
    """
    path = git_path(ctx, _NOTE)
    if not names and not (path and path.exists()):
        return None
    with my_turn(ctx):
        base, marked = _marked(ctx, since) or (clone.commit(ctx, "HEAD"), set())
        handled = marked | set(names)
        handled_before = _noted(ctx)
        # More than once: a folder comes back only after the file in its place is gone.
        for _again in range(3):
            found = _looked(ctx, target="HEAD", note=(base, handled))
            if found is None:
                break
            _bring(ctx, found)
        else:
            raise _stop("some files still aren't as the new version has them")
        other = sorted((handled | handled_before) & _changed(ctx).keys())
        if other and levels.actor(ctx.env, interactive=ctx.interactive) != "you":
            with contextlib.suppress(SetupError):  # then the old note stays, which names them too
                _save(ctx, {"over": other})
        else:
            _unmark(ctx)
    return _unsure(ctx, other) if other else None


def unsure_line(ctx):
    """What the status says about the files of the note, or None. Nothing is changed.

    Args:
        ctx: The EngineContext.

    Returns:
        `line`'s answer while the next update repairs them. Else which ones differ from HEAD.
        None while an edit of the person's, or something else, is in the way of the newest
        version: the next update stops there and says so.
    """
    from installer.engine import edits_change  # imports this module

    noted = _noted(ctx)
    other = sorted(noted & _changed(ctx).keys()) if noted else []
    if not other:
        return None
    # A repair that was killed leaves the clone at the old commit.
    newest = clone.published(ctx)
    at_newest = newest is not None and clone.leads_to(ctx, newest, "HEAD")
    if newest is not None and not at_newest:
        try:
            if any(edits_change.looked(ctx)):
                return None
        except SetupError:  # without git
            return None
    return line(ctx) or f"{code_news.STOPPED}. {_unsure(ctx, other, at_newest=at_newest)}"


def _unsure(ctx, other, *, at_newest=True):
    names = ", ".join(shown(one) for one in other[:3])
    more = f" and {len(other) - 3} more" if len(other) > 3 else ""
    differ = "differs" if len(other) == 1 else "differ"
    files = code_news.count_files(len(other))
    said = f"The new code is here, but {files} {differ} from it"
    if not at_newest:
        said = f"{files} {differ} from the code that is here"
    return (
        f"{said} and can "
        f"hold your own changes, so nothing was overwritten: {names}{more}. If you didn't change "
        f"a file yourself, `git restore --staged --worktree` with its name puts it "
        f"back.{code_news.see_more(ctx)}"
    )


def shown(name):
    """A file's name as a screen may show it."""
    return display.one_line(display.clean(name), limit=_NAME_LIMIT)


def line(ctx):
    """What the news and the status say about a stopped update, or None when there is none.

    Args:
        ctx: The EngineContext.

    Returns:
        `code_news.HALFWAY`, or why the next update can't finish it yet.
    """
    if not left_behind(ctx):
        return None
    lock = git_path(ctx, "index.lock")
    if lock is None or not lock.exists():
        return code_news.HALFWAY
    update = path_shim.person_command("update", env=ctx.env)
    path = display.one_line(display.clean(str(lock)), limit=_SAID_LIMIT)
    return (
        f"{code_news.STOPPED}: Unable to create '{path}': File exists. Settle that, then run "
        f"`{update}`; it goes on where it stopped."
    )


def words(result):
    """What git said when it failed, as the part of a sentence that a screen may show.

    Args:
        result: The RunResult.

    Returns:
        Its first error, on one line, without a full stop or a password in a URL.
    """
    lines = [line.strip() for line in runlog.redact_urls(result.err or result.out).splitlines()]
    lines = [line for line in lines if line]
    first = next((line for line in lines if line.startswith(_STARTS)), lines[-1] if lines else "")
    for start in _STARTS:
        first = first.removeprefix(start)
    said = display.one_line(display.clean(first), limit=_SAID_LIMIT).rstrip(".: ")
    return said or "git didn't say why"


@dataclass(frozen=True)
class _Found:
    """What a look at the clone found: the names, and what is where, as ``{name: entry}``."""

    left: list[str]
    base: str
    head: str
    newest: str
    tree: dict
    here: dict
    index: dict
    known: dict
    noted: set[str]


def _looked(ctx, *, target=None, note=None):
    """`left_behind`'s answer with what it comes from, or None when nothing was left behind.

    ``target`` is the version to bring instead of the newest one, and ``note`` counts instead
    of what `_marked` reads.
    """
    changed = _changed(ctx)
    if not changed or clone.merging(ctx):
        return None
    head = clone.commit(ctx, "HEAD")
    newest = clone.commit(ctx, target) if target else clone.published(ctx)
    if None in (head, newest):
        return None
    base, noted = note or _marked(ctx) or (head, set())
    marked = noted & changed.keys()
    if head != newest and not clone.leads_to(ctx, head, newest):
        # With commits of their own on top nothing is new, but a stopped finish can go on.
        if not marked or not clone.leads_to(ctx, newest, head):
            return None
        newest = head
    touched = _touched(ctx, head, newest) if head != newest else set()
    names = sorted(changed.keys() & (touched | marked))
    if not names:
        return None
    old = {name: changed[name][0] for name in names}
    index = {name: changed[name][1] for name in names}
    versions = _versions(ctx, head, newest, names)
    before = []
    if marked:
        before = _versions(ctx, base, head, names) if base != head else []
        before += [_tree(ctx, one, names) for one in (base, head)]
    old, index, here, *trees = _alike(ctx, old, index, _here(ctx, names), *versions, *before)
    versions = trees[: len(versions)]
    left = _published_here(ctx, names, old, index, here, versions)
    left |= {n for n in marked if _handled(ctx, n, index[n], here[n], trees)}
    left = _safe_to_write(ctx, left, versions[0], here)
    meets = clone.meets(clone.changes(ctx, head, newest))
    if not any(name in marked or meets(name) for name in left):
        return None
    known = {name: one[name] for one in reversed(trees) for name in left if name in one}
    return _Found(sorted(left), base, head, newest, versions[0], here, index, known, noted)


def _handled(ctx, name, index, here, trees):
    """True when a file that `finish` had begun with has nothing in it but published content."""
    entries = {tree.get(name) for tree in trees}
    if index not in entries:
        return False
    whole = entries - {None}
    return here is None or here in whole or any(_cut_off(ctx, name, here, one) for one in whole)


def _sorted_out(ctx, found):
    """What to do with each file that is left.

    Returns:
        ``(write, back)``: the names to write as the newest version has them, and those to
        delete. The rest is gone already.
    """
    newest, here = found.tree, found.here
    write = {name for name in found.left if name in newest}
    # A file where the clone's commit has a folder stops a pull, even when git's index has it.
    # So it is deleted, and the pull brings it.
    folders = _folders(ctx, "HEAD", sorted(write))
    back = {name for name in found.left if name not in newest and here[name]} | folders
    write = {name for name in write - folders if back.isdisjoint(clone.parents(name))}
    back = [name for name in sorted(back) if write.isdisjoint(clone.parents(name))]
    return sorted(write), back


# --- whose a file is ---------------------------------------------------------------------------
#
# An entry is what git keeps for a file: its mode and the id of its content. None: no such file.


def _published_here(ctx, names, old, index, here, versions):
    """The names whose content, in the folder and in the index, comes from ``versions``."""
    names = [n for n in names if index[n] == old[n] or any(v.get(n) == index[n] for v in versions)]

    def came(name, entry, version):
        return version.get(name) == entry != old[name]

    left = {n for n in names if any(came(n, here[n], v) for v in versions)}
    # A finish that stopped has put these in the index and not yet in the folder.
    begun = {n for n in names if index[n] and any(came(n, index[n], v) for v in versions)}
    # A cut-off or missing file proves nothing by itself: a person may have done that. It counts
    # beside a file that is wholly from the same version.
    proven = [
        v
        for v in versions
        if any(came(n, here[n], v) for n in left) or any(came(n, index[n], v) for n in begun)
    ]
    for name in names:
        if name in left:
            continue
        whole = {v[name] for v in proven if name in v and v[name] != old[name]}
        if (
            (name in begun and here[name] == old[name])
            or (whole and here[name] is None)
            or any(_cut_off(ctx, name, here[name], entry) for entry in whole)
        ):
            left.add(name)
    return left


def _cut_off(ctx, name, here, entry):
    """True when the file is only the start of ``entry``'s content, or empty."""
    if here is None or here[0] == _LINK or here[0] != entry[0]:
        return False
    how = ("cat-file", "--filters", f"--path={name}", entry[1])  # as git writes it to the folder
    res = clone.git(ctx, *how, exact=True)
    try:
        has = (Path(ctx.repo_root) / name).read_bytes()
    except OSError:
        return False
    whole = res.out.encode("utf-8", "surrogateescape")
    return res.rc == 0 and len(has) < len(whole) and whole.startswith(has)


def _safe_to_write(ctx, left, newest, here):
    """``left`` without the files for which git would delete something else to make room."""
    root = Path(ctx.repo_root)

    def makes_room(name):
        path = root / name
        below = path.is_dir() and not path.is_symlink() and not _holds_only(root, path, left)
        above = (one for one in clone.parents(name) if _in_the_place_of_a_folder(root / one))
        return below or any(one not in left for one in above)

    while True:
        unsafe = {name for name in left if name in newest and makes_room(name)}
        if not unsafe:
            return left
        left = left - unsafe


def _in_the_place_of_a_folder(path):
    return path.is_symlink() or (path.exists() and not path.is_dir())


def _holds_only(root, folder, left):
    """True when all that is in ``folder``, what git ignores included, is in ``left``."""

    def fail(exc):
        raise exc

    try:
        for at, folders, files in os.walk(folder, onerror=fail):
            links = [one for one in folders if os.path.islink(os.path.join(at, one))]
            for one in files + links:
                if os.path.relpath(os.path.join(at, one), root) not in left:
                    return False
    except OSError:
        return False
    return True


# --- reading the clone -------------------------------------------------------------------------


def _changed(ctx):
    """``{name: (old entry, index entry)}`` of what git calls changed; none during a conflict."""
    how = ("--porcelain=v2", "-z", "--no-renames", "--untracked-files")
    found = {}
    for line in clone.git(ctx, "status", *how, exact=True).out.split("\0"):
        if line.startswith("u "):
            return {}
        if line.startswith("1 "):
            _, _, _, old, index, _, old_id, index_id, name = line.split(" ", 8)
            found[name] = (_entry(old, old_id), _entry(index, index_id))
        elif line.startswith("? "):  # `git rm --cached` puts a file in both lists
            found.setdefault(line[2:], (None, None))
    return found


def _entry(mode, content):
    return None if set(mode) == {"0"} else (mode, content)


def _touched(ctx, head, newest):
    """The files that any version after ``head`` changes, up to ``newest``."""
    how = ("-z", "--format=", "--name-only", "--no-renames", "-m", "--ancestry-path")
    return set(clone.git(ctx, "log", *how, f"{head}..{newest}", exact=True).out.split("\0")) - {""}


def _versions(ctx, head, newest, names):
    """The entries of ``names`` in each version after ``head``, the newest first."""
    # Only the versions that a pull from `head` can bring, and of these the ones that differ.
    how = ("--ancestry-path", "--full-history", f"{head}..{newest}", "--")
    commits = clone.git(ctx, "rev-list", *how, *names).out.split()
    return [_tree(ctx, one, names) for one in [newest, *(c for c in commits if c != newest)]]


def _tree(ctx, commit, names):
    """``{name: entry}`` of those of ``names`` that are files or links in ``commit``."""
    found, wanted = {}, set(names)
    how = ("ls-tree", "-z", "--full-tree", commit, "--")
    for line in clone.git(ctx, *how, *names, exact=True).out.split("\0"):
        about, _, name = line.partition("\t")
        if name:
            mode, kind, content = about.split(" ")
            # A name below what is a file there gives that file.
            if kind == "blob" and name in wanted:
                found[name] = (mode, content)
    return found


def _folders(ctx, commit, names):
    """Those of ``names`` that are folders in ``commit``."""
    if not names:
        return set()
    how = ("ls-tree", "-d", "-z", "--name-only", "--full-tree", commit, "--")
    return set(clone.git(ctx, *how, *names, exact=True).out.split("\0")) & set(names)


def _here(ctx, names):
    """``{name: entry}`` of what is in the folder, as git would add it."""
    root, found, files = Path(ctx.repo_root), {}, []
    for name in names:
        path = root / name
        try:
            mode = os.lstat(path).st_mode
            target = os.readlink(path) if stat.S_ISLNK(mode) else None
        except (FileNotFoundError, NotADirectoryError):
            found[name] = None
            continue
        except OSError:
            found[name] = _THEIRS
            continue
        if stat.S_ISDIR(mode) or any((root / one).is_symlink() for one in clone.parents(name)):
            found[name] = None  # as git sees it; `_safe_to_write` looks at what stands there
        elif target is not None:
            found[name] = (_LINK, _id_of_link(ctx, target))
        elif stat.S_ISREG(mode):
            found[name] = (_PROGRAM if mode & stat.S_IXUSR else _FILE, "?")
            files.append(name)
        else:
            found[name] = _THEIRS
    for name, content in zip(files, _ids(ctx, files), strict=True):
        found[name] = (found[name][0], content) if content else _THEIRS
    return found


def _ids(ctx, files):
    """The id that git would give each file's content; None for one that it can't read."""
    if not files:
        return []
    # With the name on the command line git applies the clone's filters and line endings.
    res = clone.git(ctx, "hash-object", "--", *files)
    ids = res.out.split()
    if res.rc == 0 and len(ids) == len(files):
        return ids
    if len(files) == 1:
        return [None]
    return [_ids(ctx, [one])[0] for one in files]


def _id_of_link(ctx, target):
    """The id of a link's content, which is its target. `git hash-object` would follow it."""
    content = os.fsencode(target)
    kind = hashlib.sha1 if len(clone.commit(ctx, "HEAD") or "") == 40 else hashlib.sha256
    return kind(b"blob %d\0" % len(content) + content).hexdigest()


def same_as(ctx, commit, names):
    """``{name: True when the folder has that file as commit does}``."""
    if not names:
        return {}
    here, there = _alike(ctx, _here(ctx, names), _tree(ctx, commit, names))
    return {name: here[name] is not None and here[name] == there.get(name) for name in names}


def _alike(ctx, *found):
    """``found`` without the executable bit where git doesn't look at it (``core.fileMode``)."""
    said = clone.git(ctx, "config", "--type=bool", "--get", "core.fileMode").out.strip()
    if said != "false":
        return found
    return [
        {n: (_FILE, e[1]) if e and e[0] == _PROGRAM else e for n, e in one.items()} for one in found
    ]


# --- writing -----------------------------------------------------------------------------------


class _Moved(Exception):
    """Another update finished in the meantime: HEAD isn't the commit that was looked at."""


@contextlib.contextmanager
def my_turn(ctx):
    """Wait until no other update writes here, and keep others waiting meanwhile.

    One could drop the note while another goes on. And git writes its index before it moves HEAD:
    a repair in between would take the new version's files for changes. The lock is on git's own
    folder, so no file is made for it, and it ends with the process. Taken twice in one process
    it waits for itself.

    Raises:
        SetupError: EMB-82 when another one is still at it after `_PATIENCE` seconds.
    """
    fd = None
    with contextlib.suppress(OSError):
        fd = os.open(git_path(ctx, ".") or ctx.repo_root, os.O_RDONLY)
    try:
        if fd is not None:
            _wait_for(fd)
        yield
    finally:
        if fd is not None:
            os.close(fd)


def _wait_for(fd):
    until = time.monotonic() + _PATIENCE
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= until:
                raise _stop("another update is still finishing it") from None
            time.sleep(0.1)
        except OSError:  # a file system that can't lock: `_do` still looks at HEAD
            return


def _bring(ctx, found):
    """Bring the files of ``found`` to its version; what it can't, a pull or `settle` does."""
    _mark(ctx, found)
    try:
        with contextlib.suppress(_Moved):
            _write(ctx, found)
    finally:
        # Another update may have dropped the note when it was done. `settle` needs it.
        _mark(ctx, found)


def _write(ctx, found):
    write, back = _sorted_out(ctx, found)
    newest = ("restore", f"--source={found.newest}")
    now = _changed(ctx)
    [index] = _alike(ctx, {name: now.get(name, (None, "?"))[1] for name in found.left})
    if any(index[name] != found.index[name] for name in found.left):
        raise _stop(_CHANGED)
    # git's index first: if writing the files then fails, it still says whose they are.
    _do(ctx, found, *newest, "--staged", "--", names=write)
    # Not those that are as they should be: on a full disk even they would be cut off.
    todo = [name for name in write if found.here[name] != found.tree[name]]
    _to_folder(ctx, found, found.newest, todo)
    # git deletes a file only when its index has it. Then the index is as before the first pull.
    entries = [f"{','.join(found.known[name])},{name}" for name in back]
    listed = [word for entry in entries for word in ("--cacheinfo", entry)]
    _do(ctx, found, "update-index", "--add", "--replace", names=listed)
    nothing = clone.git(ctx, "hash-object", "-t", "tree", os.devnull).out.strip()
    _to_folder(ctx, found, nothing, back)
    _do(ctx, found, "restore", f"--source={found.head}", "--staged", "--", names=back)
    gone = [name for name in found.left if name not in found.tree and name not in back]
    _do(ctx, found, "update-index", "--force-remove", "--", names=gone)


def _to_folder(ctx, found, source, names):
    """Write or delete a few files at a time, each looked at again right before."""
    left = set(found.left)
    for start in range(0, len(names), _AT_ONCE):
        some = names[start : start + _AT_ONCE]
        with_those_below = [n for n in found.left if not {n, *clone.parents(n)}.isdisjoint(some)]
        [here] = _alike(ctx, _here(ctx, with_those_below))
        same = all(here[name] == found.here[name] for name in with_those_below)
        if not same or not _safe_to_write(ctx, left, found.tree, here).issuperset(some):
            if clone.commit(ctx, "HEAD") != found.head:
                raise _Moved
            raise _stop(_CHANGED)
        _do(ctx, found, "restore", f"--source={source}", "--worktree", "--", names=some)


def _do(ctx, found, *args, names):
    if not names:
        return
    if clone.commit(ctx, "HEAD") != found.head:
        raise _Moved
    res = clone.git(ctx, *args, *names)
    if res.rc != 0:
        said = words(res)
        raise _stop(said, Evidence(f"git {args[0]}", res.rc, said))


def _stop(said, evidence=None):
    return SetupError("EMB-82", said, "Settle that, then update again.", evidence=evidence)


# --- the note of what is being finished ------------------------------------------------------
#
# It is kept from before the first write until the files are seen to be right. Without it a file
# that is missing or cut off at the newest commit could be a person's doing. It counts only at the
# commits that it was written for: if a person got out with git, what they do later is theirs.


def git_path(ctx, name):
    """Where git keeps its file ``name`` for this clone, or None when it can't tell."""
    res = clone.git(ctx, "rev-parse", "--git-path", name)
    path = res.out.removesuffix("\n")
    return Path(ctx.repo_root) / path if res.rc == 0 and path else None


def _note(ctx):
    """What the note says, or None without one that can be read."""
    path = git_path(ctx, _NOTE)
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path else None
    except (OSError, ValueError, RecursionError):
        return None


def _names(note, key="names"):
    """The note's files; with "over" those that are only to be named, and never written."""
    try:
        return {*map(str, note[key])}
    except (TypeError, KeyError):
        return set()


def _noted(ctx):
    note = _note(ctx)
    return _names(note) | _names(note, "over")


def _marked(ctx, since=None):
    """``(base, names)``: the commit before the update that stopped, and its files; or None.

    The note counts while the clone is at a commit that it was written for, or was ``since``.
    """
    note, head = _note(ctx), clone.commit(ctx, "HEAD")
    try:
        base, at = note["base"], note["at"]
        if not isinstance(at, list) or (head not in at and since not in at):
            return None
    except (TypeError, KeyError):
        return None
    if not isinstance(base, str) or not re.fullmatch("[0-9a-f]{40,64}", base):
        return None
    if clone.commit(ctx, base) is None or not clone.leads_to(ctx, base, "HEAD"):
        return None
    return base, _names(note)


def _mark(ctx, found):
    marked = _marked(ctx)
    names = {*found.left, *found.noted, *(marked[1] if marked else ())}
    over = _names(_note(ctx), "over") | (set() if marked else _names(_note(ctx)))
    # HEAD can be a third one when another update went on.
    at = {found.head, found.newest, clone.commit(ctx, "HEAD") or found.head}
    note = {"base": found.base, "at": sorted(at), "names": sorted(names)}
    note["over"] = sorted(over - names)
    _save(ctx, note)


def _save(ctx, note):
    if _note(ctx) == note:
        return
    path = git_path(ctx, _NOTE)
    if path is None:
        raise _stop("git didn't say where it keeps its files")
    new = path.with_name(f"{path.name}.{os.getpid()}")
    try:
        new.write_text(json.dumps(note), encoding="utf-8")
        new.replace(path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            new.unlink()
        raise _stop(f"{exc.strerror}: {path}") from exc


def _unmark(ctx):
    path = git_path(ctx, _NOTE)
    if path:
        with contextlib.suppress(OSError):
            path.unlink()
