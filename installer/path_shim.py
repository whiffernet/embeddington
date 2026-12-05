"""The ``embeddington`` command on PATH: a tiny shim plus a consent-gated profile edit.

The command itself is a console script inside the clone's venv. A shim at
``~/.local/bin/embeddington`` points at it, so one stable name works from any directory.
Whether ``~/.local/bin`` is on PATH is a separate question, and answering it means editing
a shell profile, which only ever happens after a yes from a person. Unattended runs never
edit one.

Everything here takes ``home`` / ``env`` explicitly so tests never touch the real ones.
"""

import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from installer import ui

SHIM_MARKER = "# embeddington shim"
PROFILE_MARKER = "# added by embeddington"
PROFILE_EXPORT = 'export PATH="$HOME/.local/bin:$PATH"'
BACKUP_INFIX = ".embeddington-bak-"

# Every profile file offer_path_entry can have written, whichever shell or OS it ran on.
# Uninstall checks all of them: the user may have changed shell or machine since.
_PROFILE_NAMES = (".zprofile", ".zshrc", ".bashrc", ".bash_profile")


def shim_dir(home):
    """The directory the shim lives in (``~/.local/bin``)."""
    return Path(home) / ".local" / "bin"


def shim_path(home):
    """Where the shim lives: ``~/.local/bin/embeddington``.

    Args:
        home: the home directory.

    Returns:
        The shim's path. Not created here.
    """
    return shim_dir(home) / "embeddington"


def _shim_text(repo_root):
    target = Path(repo_root).resolve() / ".venv" / "bin" / "embeddington"
    return (
        "#!/bin/sh\n"
        "# embeddington shim — points at the clone below; safe to delete\n"
        f'exec "{target}" "$@"\n'
    )


def write_shim(repo_root, home):
    """Write (or refresh) the shim, atomically and idempotently.

    A file at the shim path that does not carry `SHIM_MARKER` is somebody else's and is
    never overwritten. A shim of ours that points at another clone is repointed.

    Args:
        repo_root: the clone root the shim should execute.
        home: the home directory.

    Returns:
        "written" (created or repointed), "current" (already exactly right), "foreign"
        (a file we did not write is in the way; untouched) or "failed" (the write hit an
        OSError; nothing was changed).
    """
    path = shim_path(home)
    text = _shim_text(repo_root)
    if path.exists() or path.is_symlink():
        try:
            existing = path.read_text()
        except (OSError, UnicodeDecodeError):
            return "foreign"  # unreadable, so not provably ours: leave it alone
        if SHIM_MARKER not in existing:
            return "foreign"
        if existing == text and (path.stat().st_mode & 0o777) == 0o755:
            return "current"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".embeddington-shim.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(text)
            os.chmod(tmp, 0o755)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        return "failed"
    return "written"


def _expand(entry, env):
    """Expand a leading ``~`` against the given env's HOME (not the process's)."""
    if entry == "~" or entry.startswith("~/"):
        home = env.get("HOME") or str(Path.home())
        return Path(home) / entry[2:]
    return Path(entry)


def dir_on_path(directory, env):
    """True iff ``directory`` is one of the entries of ``env["PATH"]``.

    Entries are compared resolved, with ``~`` expanded, so a symlinked or ``~``-spelled
    entry still matches.

    Args:
        directory: the directory to look for.
        env: the environment mapping to read PATH (and HOME) from.

    Returns:
        Whether it is on PATH.
    """
    wanted = _expand(str(directory), env).resolve()
    for entry in env.get("PATH", "").split(os.pathsep):
        if entry and _expand(entry, env).resolve() == wanted:
            return True
    return False


def profile_path(shell, home, platform):
    """The profile file a PATH line belongs in.

    Args:
        shell: "zsh" or "bash".
        home: the home directory.
        platform: "darwin" or "linux" (sys.platform style).

    Returns:
        zsh: ``~/.zprofile`` on macOS, ``~/.zshrc`` on Linux. bash: ``~/.bash_profile`` on
        macOS (Terminal opens login shells), ``~/.bashrc`` on Linux.

    Raises:
        ValueError: for any other shell.
    """
    home = Path(home)
    darwin = platform == "darwin"
    if shell == "zsh":
        return home / (".zprofile" if darwin else ".zshrc")
    if shell == "bash":
        return home / (".bash_profile" if darwin else ".bashrc")
    raise ValueError(f"no profile choice for shell {shell!r}")


def _backup(profile, now):
    """Copy ``profile`` to ``<profile>.embeddington-bak-<YYYYmmddHHMMSS>``."""
    stamp = (now or datetime.now()).strftime("%Y%m%d%H%M%S")
    backup = profile.with_name(profile.name + BACKUP_INFIX + stamp)
    shutil.copy2(profile, backup)
    return backup


def _manual_instruction(console):
    console.print(
        "  To use the command anywhere, add this line to your shell profile: "
        f"[bold]{PROFILE_EXPORT}[/bold]"
    )


def offer_path_entry(console, *, home, env, platform, assume_yes, input_fn, now=None):
    """Offer to put ``~/.local/bin`` on PATH by appending a marked block to a profile.

    Never edits anything unattended, and never without an explicit yes. The profile is
    backed up first (``<profile>.embeddington-bak-<stamp>``) and only appended to.

    Args:
        console: rich Console.
        home: the home directory.
        env: environment mapping (PATH, SHELL).
        platform: "darwin" or "linux".
        assume_yes: unattended mode; nothing is edited.
        input_fn: prompt reader.
        now: datetime override for the backup stamp (tests).

    Returns:
        "on-path" (nothing to do), "added", "declined", "pending-unattended" (an
        unattended run left the choice for a person) or "failed" (unsupported shell or
        the profile could not be written; a manual instruction was printed).
    """
    if dir_on_path(shim_dir(home), env):
        return "on-path"
    if assume_yes:
        return "pending-unattended"

    shell = Path(env.get("SHELL", "")).name
    if shell not in ("bash", "zsh"):
        _manual_instruction(console)
        return "failed"

    profile = profile_path(shell, home, platform)
    console.print(
        f"  The [bold]embeddington[/bold] command lives in {shim_dir(home)}, which isn't on "
        f"your PATH. I can add these two lines to {profile} (a backup is saved first):\n"
        f"    {PROFILE_MARKER}\n    {PROFILE_EXPORT}"
    )
    if not ui.confirm(console, "Add them?", default=True, input_fn=input_fn):
        return "declined"

    try:
        existing = profile.read_text() if profile.exists() else ""
        if PROFILE_MARKER in existing:
            console.print(f"  {profile} already has the line — open a new terminal.")
            return "added"
        if profile.exists():
            _backup(profile, now)
        if existing and not existing.endswith("\n"):
            existing += "\n"
        profile.write_text(f"{existing}{PROFILE_MARKER}\n{PROFILE_EXPORT}\n")
    except OSError as exc:
        console.print(f"[yellow]Couldn't edit {profile}: {exc}[/yellow]")
        _manual_instruction(console)
        return "failed"
    console.print(f"  Added to {profile}. Open a new terminal to pick it up.")
    return "added"


def _strip_block(text):
    """Remove every exact two-line marked block; every other line stays as it was."""
    lines = text.splitlines(keepends=True)
    kept, i, removed = [], 0, 0
    while i < len(lines):
        if (
            lines[i].rstrip("\r\n") == PROFILE_MARKER
            and i + 1 < len(lines)
            and lines[i + 1].rstrip("\r\n") == PROFILE_EXPORT
        ):
            i += 2
            removed += 1
            continue
        kept.append(lines[i])
        i += 1
    return "".join(kept), removed


def _owned_profiles(home):
    found = []
    for name in _PROFILE_NAMES:
        profile = Path(home) / name
        try:
            if _strip_block(profile.read_text())[1]:
                found.append(profile)
        except (OSError, UnicodeDecodeError):
            continue
    return found


def _owned_shim(home):
    path = shim_path(home)
    try:
        return path.is_file() and SHIM_MARKER in path.read_text()
    except (OSError, UnicodeDecodeError):
        return False


def owned_items(home):
    """What `remove_shim_and_profile_block` would remove, for the uninstall manifest.

    Args:
        home: the home directory.

    Returns:
        Short descriptions, e.g. ``["~/.local/bin/embeddington", "PATH line in ~/.zshrc"]``;
        empty when embeddington left nothing there.
    """
    items = [str(shim_path(home))] if _owned_shim(home) else []
    items += [f"PATH line in {p}" for p in _owned_profiles(home)]
    return items


def remove_shim_and_profile_block(home, now=None):
    """Undo `write_shim` and `offer_path_entry`, touching nothing that is not ours.

    The shim goes only if it carries `SHIM_MARKER`. In each profile only the exact
    two-line marked block is removed (after a timestamped backup); every other line and
    their order are left alone.

    Args:
        home: the home directory.
        now: datetime override for the backup stamp (tests).

    Returns:
        Descriptions of what was removed (same wording as `owned_items`).
    """
    removed = []
    if _owned_shim(home):
        try:
            shim_path(home).unlink()
            removed.append(str(shim_path(home)))
        except OSError:
            pass
    for profile in _owned_profiles(home):
        try:
            new_text, _ = _strip_block(profile.read_text())
            _backup(profile, now)
            profile.write_text(new_text)
            removed.append(f"PATH line in {profile}")
        except OSError:
            continue
    return removed
