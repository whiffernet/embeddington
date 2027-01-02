"""The ``embeddington`` command on PATH: tiny shims plus a consent-gated profile edit.

The command itself is a console script inside the clone's venv. A shim at
``~/.local/bin/embeddington`` points at it, so one stable name works from any directory.
``embeddington-setup`` gets one too, because much of the installer's advice names it.
Whether ``~/.local/bin`` is on PATH is a separate question, and answering it means editing
a shell profile, which only ever happens after a yes from a person. Unattended runs never
edit one.

Everything here takes ``home`` / ``env`` explicitly so tests never touch the real ones.
"""

import os
import re
import shlex
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from installer import ui

SHIM_MARKER = "# embeddington shim"
PROFILE_MARKER = "# added by embeddington"
PROFILE_EXPORT = 'export PATH="$HOME/.local/bin:$PATH"'
BACKUP_INFIX = ".embeddington-bak-"
COMMAND = "embeddington"
SETUP_COMMAND = "embeddington-setup"
COMMANDS = (COMMAND, SETUP_COMMAND)
# The README's one-line install, which also picks up an install whose folder was moved.
INSTALL_COMMAND = (
    "curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | bash"
)

# Every profile file offer_path_entry can have written, whichever shell or OS it ran on.
# Uninstall checks all of them: the user may have changed shell or machine since.
_PROFILE_NAMES = (".zprofile", ".zshrc", ".bashrc", ".bash_profile")


def shim_dir(home):
    """The directory the shim lives in (``~/.local/bin``)."""
    return Path(home) / ".local" / "bin"


def shim_path(home, command=COMMAND):
    """Where a command's shim lives: ``~/.local/bin/embeddington`` by default.

    Args:
        home: the home directory.
        command: one of `COMMANDS`.

    Returns:
        The shim's path. Not created here.
    """
    return shim_dir(home) / command


def shim_target(repo_root, command=COMMAND):
    """What a shim executes: the clone's console script, ``.venv/bin/embeddington`` by default.

    Args:
        repo_root: the clone root.
        command: one of `COMMANDS`.

    Returns:
        The target's path. It exists only once the package is installed in ``.venv``.
    """
    return Path(repo_root).resolve() / ".venv" / "bin" / command


def _in_quotes(path):
    """A path as it stands between double quotes in a shell script, where these four count."""
    return re.sub(r'([\\"$`])', r"\\\1", str(path))


def _shim_text(repo_root, command):
    target = _in_quotes(shim_target(repo_root, command))
    folder = _in_quotes(Path(repo_root).resolve())
    return (
        "#!/bin/sh\n"
        "# embeddington shim — points at the clone below; safe to delete\n"
        f'if [ ! -x "{target}" ]; then\n'
        "  {\n"
        f"""    printf '%s\\n' "embeddington isn't in {folder} any more."\n"""
        "    echo 'If you moved or deleted that folder, run the installer again. It asks where"
        " the folder is now:'\n"
        f"    echo '  {INSTALL_COMMAND}'\n"
        "  } >&2\n"
        "  exit 127\n"
        "fi\n"
        f'exec "{target}" "$@"\n'
    )


def write_shim(repo_root, home):
    """Write (or refresh) the shims, atomically and idempotently.

    A file at a shim's path that does not carry `SHIM_MARKER` is somebody else's and is
    never overwritten. A shim of ours that points at another clone is repointed.

    Args:
        repo_root: the clone root the shims should execute.
        home: the home directory.

    Returns:
        What became of the ``embeddington`` shim (see `_write_one`). The one for
        ``embeddington-setup`` is a convenience and never changes the answer.
    """
    _write_one(repo_root, home, SETUP_COMMAND)
    return _write_one(repo_root, home, COMMAND)


def _write_one(repo_root, home, command):
    """Write one command's shim.

    Args:
        repo_root: the clone root the shim should execute.
        home: the home directory.
        command: one of `COMMANDS`.

    Returns:
        "written" (created or repointed), "current" (already exactly right), "foreign"
        (a file we did not write is in the way; untouched) or "failed" (the write hit an
        OSError; nothing was changed).
    """
    path = shim_path(home, command)
    text = _shim_text(repo_root, command)
    if path.exists() or path.is_symlink():
        try:
            existing = path.read_text()
        except (OSError, UnicodeDecodeError):
            return "foreign"  # unreadable, so not provably ours: leave it alone
        if SHIM_MARKER not in existing:
            return "foreign"
        if existing == text and (path.stat().st_mode & 0o777) == 0o700:
            return "current"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".embeddington-shim.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(text)
            # 0o700 is owner-only; the execute bit is required (this is a script) and
            # mkstemp created the file 0o600, so there is no permissive window. The
            # nosemgrep waives python.lang.security.audit.insecure-file-permissions
            # (false positive here).
            os.chmod(tmp, 0o700)  # nosemgrep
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


def own_command(*args):
    """Return a command line that runs this install's ``embeddington``.

    It names the script beside the running Python, because a first install links
    ``embeddington`` onto the PATH only at its end.

    Args:
        *args: What to run it with.

    Returns:
        The script's full path, then ``args``, each quoted for a shell where it needs it.
    """
    return shlex.join((str(_own_script()), *args))


def person_command(*args, env=None):
    """Return a command line for the person's own shell that runs this ``embeddington``.

    It has the short name when the shell finds ``embeddington`` and that is this install.
    Otherwise (the link isn't on the PATH yet, or the name is another program's) it has the
    full path, which always works. A value in it may come from anyone, so every word is
    quoted where a shell would read more into it.

    Args:
        *args: What to run it with.
        env: The environment whose PATH counts (default: this process's).

    Returns:
        ``embeddington ARGS``, or the same with the full path.
    """
    if _shell_finds_us(os.environ if env is None else env):
        return shlex.join((COMMAND, *args))
    return own_command(*args)


def setup_command(*args, env=None):
    """Return a command line for the person's own shell that runs ``embeddington-setup``.

    Args:
        *args: What to run it with.
        env: The environment whose PATH counts (default: this process's).

    Returns:
        ``embeddington-setup ARGS``, or the same with the full path where the shell may not find
        it, as for `person_command`.
    """
    env = os.environ if env is None else env
    name = f"{COMMAND}-setup"
    if _shell_finds_us(env) and shutil.which(name, path=env.get("PATH", "")):
        return shlex.join((name, *args))
    return shlex.join((str(_own_script().with_name(name)), *args))


def approve_command(id, env=None):
    """Return the command that approves a change, as the person can type it.

    Every text that hands the command over takes it from here.

    Args:
        id: The change's id in Pending.
        env: The environment whose PATH counts (default: this process's).

    Returns:
        ``embeddington approve ID``, as `person_command` writes it.
    """
    return person_command("approve", id, env=env)


def _own_script():
    return Path(sys.executable).with_name(COMMAND)


def _shell_finds_us(env):
    """True when ``embeddington`` on the PATH is this install's script or a shim for it."""
    found = shutil.which(COMMAND, path=env.get("PATH", ""))
    if found is None:
        return False
    script = _own_script()
    try:
        if Path(found).samefile(script):
            return True
        text = Path(found).read_text()
    except (OSError, UnicodeDecodeError):
        return False
    # A shim names the clone's folder with its links followed.
    names = (script, script.parent.resolve() / COMMAND)
    return SHIM_MARKER in text and any(f'"{_in_quotes(name)}"' in text for name in names)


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


def backup_path(profile, now=None):
    """Where a backup of ``profile`` taken at ``now`` goes.

    Args:
        profile: the shell profile's path.
        now: the backup's time (default: the local time now).

    Returns:
        ``<profile>.embeddington-bak-<YYYYmmddHHMMSS>``. Not created here.
    """
    stamp = (now or datetime.now()).strftime("%Y%m%d%H%M%S")
    return profile.with_name(profile.name + BACKUP_INFIX + stamp)


def _backup(profile, now):
    """Copy ``profile`` to `backup_path` and return that path."""
    backup = backup_path(profile, now)
    shutil.copy2(profile, backup)
    return backup


class ProfileEditError(OSError):
    """Adding the PATH block to a shell profile failed part way.

    Attributes:
        backup: The copy of the profile saved before the edit, or None when none was made.
    """

    def __init__(self, cause, backup):
        super().__init__(str(cause))
        self.backup = backup


def has_profile_block(profile):
    """True iff ``profile`` already has our two lines, also when the second was edited.

    Args:
        profile: the shell profile's path.

    Returns:
        Whether they are there; False without the file, or when it can't be read.
    """
    try:
        return _has_block(Path(profile).read_bytes())
    except OSError:
        return False


def add_profile_block(profile, *, now=None):
    """Append the marked two-line PATH block to ``profile``, backing it up first.

    Bytes throughout: a profile may be Latin-1 or CRLF, and none of it is ours to
    re-encode. The edit is a true append (preceded by one newline when the file lacks a
    trailing one). Nothing is written when the block is already there, and a missing
    profile is created holding just the block.

    Args:
        profile: the shell profile's path.
        now: datetime override for the backup stamp (tests).

    Returns:
        The backup's path (``<profile>.embeddington-bak-<stamp>``), or None when no backup
        was made: there was no profile, or it already had the block.

    Raises:
        ProfileEditError: the profile could not be read, backed up or appended to; its
            ``backup`` names the copy saved before the failure, if any.
    """
    profile = Path(profile)
    backup = None
    try:
        raw = profile.read_bytes() if profile.exists() else b""
        if _has_block(raw):
            return None
        if profile.exists():
            backup = _backup(profile, now)
        with open(profile, "ab") as fh:
            if raw and not raw.endswith(b"\n"):
                fh.write(b"\n")
            fh.write(f"{PROFILE_MARKER}\n{PROFILE_EXPORT}\n".encode())
    except OSError as exc:
        raise ProfileEditError(exc, backup) from exc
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
    if has_profile_block(profile):
        console.print(f"  {profile} already has the line — open a new terminal.")
        return "added"
    console.print(
        f"  The [bold]embeddington[/bold] command lives in {shim_dir(home)}, which isn't on "
        f"your PATH. I can add these two lines to {profile} (a backup is saved first):\n"
        f"    {PROFILE_MARKER}\n    {PROFILE_EXPORT}"
    )
    if not ui.confirm(console, "Add them?", default=True, input_fn=input_fn):
        return "declined"

    try:
        add_profile_block(profile, now=now)
    except ProfileEditError as exc:
        saved = f" Your original is saved as {exc.backup}." if exc.backup else ""
        console.print(f"[yellow]Couldn't edit {profile}: {exc}.{saved}[/yellow]")
        _manual_instruction(console)
        return "failed"
    console.print(f"  Added to {profile}. Open a new terminal to pick it up.")
    return "added"


def _has_block(raw):
    """Whether our marker stands over a line that names the folder and isn't commented out."""
    lines = [line.strip() for line in raw.splitlines()]
    return any(
        line == PROFILE_MARKER.encode() and b".local/bin" in after and not after.startswith(b"#")
        for line, after in zip(lines, lines[1:], strict=False)
    )


def _strip_block(raw):
    """Remove every exact two-line marked block from bytes; every other byte stays."""
    marker, export = PROFILE_MARKER.encode(), PROFILE_EXPORT.encode()
    lines = raw.splitlines(keepends=True)
    kept, i, removed = [], 0, 0
    while i < len(lines):
        if (
            lines[i].rstrip(b"\r\n") == marker
            and i + 1 < len(lines)
            and lines[i + 1].rstrip(b"\r\n") == export
        ):
            i += 2
            removed += 1
            continue
        kept.append(lines[i])
        i += 1
    return b"".join(kept), removed


def owned_profiles(home):
    """Profiles under ``home`` that hold our exact marked block."""
    found = []
    for name in _PROFILE_NAMES:
        profile = Path(home) / name
        try:
            if _strip_block(profile.read_bytes())[1]:
                found.append(profile)
        except OSError:
            continue
    return found


def owned_shims(home):
    """The shims under ``home`` that carry `SHIM_MARKER` (are ours), as paths."""
    found = []
    for command in COMMANDS:
        path = shim_path(home, command)
        try:
            if path.is_file() and SHIM_MARKER in path.read_text():
                found.append(path)
        except (OSError, UnicodeDecodeError):
            continue
    return found


def owned_items(home):
    """What `remove_shim_and_profile_block` would remove, for the uninstall manifest.

    Args:
        home: the home directory.

    Returns:
        Short descriptions, e.g. ``["~/.local/bin/embeddington", "PATH line in ~/.zshrc"]``;
        empty when embeddington left nothing there.
    """
    items = [str(path) for path in owned_shims(home)]
    items += [f"PATH line in {p}" for p in owned_profiles(home)]
    return items


def remove_shim_and_profile_block(home, now=None, *, profiles=True):
    """Undo `write_shim` and `offer_path_entry`, touching nothing that is not ours.

    A shim goes only if it carries `SHIM_MARKER`. In each profile only the exact
    two-line marked block is removed (after a timestamped backup); every other line and
    their order are left alone.

    Args:
        home: the home directory.
        now: datetime override for the backup stamp (tests).
        profiles: False leaves every shell profile untouched (unattended uninstall).

    Returns:
        Descriptions of what was removed (same wording as `owned_items`).
    """
    removed = []
    for path in owned_shims(home):
        try:
            path.unlink()
            removed.append(str(path))
        except OSError:
            continue
    for profile in owned_profiles(home) if profiles else []:
        try:
            new_raw, _ = _strip_block(profile.read_bytes())
            _backup(profile, now)
            # In place, not replace-by-rename: a symlinked dotfile must stay a symlink.
            with open(profile, "r+b") as fh:
                fh.write(new_raw)
                fh.truncate()
            removed.append(f"PATH line in {profile}")
        except OSError:
            continue
    return removed
