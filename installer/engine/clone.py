"""How the engine asks git about the clone that somebody installed, without getting in anyone's way.

Nothing here changes the clone or uses a network.
"""

from installer.engine import code_news


def git(ctx, *args, **how):
    """Run git in the clone: in English, asking nothing, and with every path taken literally.

    Args:
        ctx: The EngineContext.
        *args: git's arguments.
        **how: More for ``ctx.run``.

    Returns:
        The RunResult. A name that isn't UTF-8 is spelled in it as `os.fsdecode` does.
    """
    # Without optional locks: an update that runs at the same moment would fail on one.
    cmd = ["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(ctx.repo_root), *args]
    env = {**ctx.env, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}
    return ctx.run(cmd, env=env, stdin_devnull=True, errors="surrogateescape", **how)


def commit(ctx, name):
    """The id of the commit that ``name`` stands for, or None."""
    res = git(ctx, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
    return res.out.strip() if res.rc == 0 else None


def leads_to(ctx, older, newer):
    """True when ``older`` is ``newer`` or one of the commits before it."""
    return git(ctx, "merge-base", "--is-ancestor", older, newer).rc == 0


def merging(ctx):
    """True while a merge or cherry-pick that somebody began isn't finished."""
    return any(commit(ctx, name) for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD"))


def published(ctx):
    """The newest commit that is known to be out: a pull's, or the one the news found later."""
    pulled, news = commit(ctx, "@{upstream}"), commit(ctx, code_news.REF)
    if news and (pulled is None or leads_to(ctx, pulled, news)):
        return news
    return pulled


def changes(ctx, older, newer, *only):
    """The names of the files that differ between two commits, the added and deleted ones too."""
    how = ("-r", "-z", "--name-only", "--no-renames", *only)
    return set(git(ctx, "diff-tree", *how, older, newer, exact=True).out.split("\0")) - {""}


def added(ctx, older, newer):
    """The names of the files in ``newer`` that aren't files in ``older``."""
    return changes(ctx, older, newer, "--diff-filter=A")


def meets(names):
    """Whether what has a name stands where one of ``names`` goes, or is one of them.

    Args:
        names: The set of files that change.

    Returns:
        ``meets(name)``: True for one of them, a folder above one, or anything below one.
    """
    folders = {folder for name in names for folder in parents(name)}
    return lambda name: name in names or name in folders or not names.isdisjoint(parents(name))


def parents(name):
    """The folders above ``name``, the outermost first."""
    parts = name.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]
