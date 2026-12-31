"""A ``git pull`` that stopped halfway: which files it left behind, and how the next update goes on.

When the disk fills, or git can't write in a folder, a pull stops with some files as in the new
version, others deleted and one cut off, while the clone is still at the old commit. git then
takes all of them for a person's edits, and refuses every later pull.

A file counts as left behind only when nothing in it can be a person's: its content, in the folder
and in git's index, is published. What isn't sure is theirs. In somebody's clone nothing here runs
``git reset``, ``clean``, ``checkout``, ``rm`` or ``stash``, and no lock file is removed.
"""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from installer import runlog
from installer.engine import clone, display
from installer.errors import Evidence, SetupError

_SAID_LIMIT = 200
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

    found = _looked(ctx)
    if found is None:
        return 0
    try:
        in_the_way = any(edits_change.looked(ctx))
    except SetupError:  # without git
        return 0
    if in_the_way:
        return 0
    write, back = _sorted_out(ctx, found)
    newest = ("restore", f"--source={found.newest}")
    # git's index first: if writing the files then fails, it still says whose they are.
    _do(ctx, *newest, "--staged", "--", names=write)
    # Not those that are as they should be: on a full disk even they would be cut off.
    todo = [name for name in write if found.here[name] != found.versions[0][name]]
    _do(ctx, *newest, "--worktree", "--", names=todo)
    # git deletes a file only when its index has it. Then the index is as before the first pull.
    entries = [f"{','.join(entry)},{name}" for name, entry in back.items()]
    listed = [word for entry in entries for word in ("--cacheinfo", entry)]
    _do(ctx, "update-index", "--add", "--replace", names=listed)
    nothing = clone.git(ctx, "hash-object", "-t", "tree", os.devnull).out.strip()
    _do(ctx, "restore", f"--source={nothing}", "--worktree", "--", names=[*back])
    _do(ctx, "restore", "--source=HEAD", "--staged", "--", names=[*back])
    gone = [name for name in found.left if name not in found.versions[0] and name not in back]
    _do(ctx, "update-index", "--force-remove", "--", names=gone)
    return len(found.left)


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
    newest: str
    here: dict
    versions: list[dict]


def _looked(ctx):
    """`left_behind`'s answer with what it comes from, or None when nothing was left behind."""
    changed = _changed(ctx)
    if not changed or clone.merging(ctx):
        return None
    head, newest = clone.commit(ctx, "HEAD"), clone.published(ctx)
    if None in (head, newest) or head == newest or not clone.leads_to(ctx, head, newest):
        return None
    names = sorted(changed.keys() & _touched(ctx, head, newest))
    if not names:
        return None
    old = {name: changed[name][0] for name in names}
    index = {name: changed[name][1] for name in names}
    versions = _versions(ctx, head, newest, names)
    old, index, here, *versions = _alike(ctx, old, index, _here(ctx, names), *versions)
    left = _published_here(ctx, names, old, index, here, versions)
    left = _safe_to_write(ctx, left, versions[0], here)
    if not any(map(clone.meets(clone.changes(ctx, head, newest)), left)):
        return None
    return _Found(sorted(left), newest, here, versions)


def _sorted_out(ctx, found):
    """What to do with each file that is left.

    Returns:
        ``(write, back)``: the names to write as the newest version has them, and those to
        delete, each with an entry that a version has for it. The rest is gone already.
    """
    newest, here = found.versions[0], found.here
    write = {name for name in found.left if name in newest}
    # A file where the clone's commit has a folder stops a pull, even when git's index has it.
    # So it is deleted, and the pull brings it.
    folders = _folders(ctx, "HEAD", sorted(write))
    back = {name for name in found.left if name not in newest and here[name]} | folders
    write = {name for name in write - folders if back.isdisjoint(clone.parents(name))}
    back = [name for name in sorted(back) if write.isdisjoint(clone.parents(name))]
    return sorted(write), {
        name: next(v[name] for v in found.versions if name in v) for name in back
    }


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


def _alike(ctx, *found):
    """``found`` without the executable bit where git doesn't look at it (``core.fileMode``)."""
    said = clone.git(ctx, "config", "--type=bool", "--get", "core.fileMode").out.strip()
    if said != "false":
        return found
    return [
        {n: (_FILE, e[1]) if e and e[0] == _PROGRAM else e for n, e in one.items()} for one in found
    ]


# --- writing -----------------------------------------------------------------------------------


def _do(ctx, *args, names):
    if not names:
        return
    res = clone.git(ctx, *args, *names)
    if res.rc != 0:
        said = words(res)
        fix = "Settle that, then update again."
        evidence = Evidence(f"git {args[0]}", res.rc, said)
        raise SetupError("EMB-82", said, fix, evidence=evidence)
