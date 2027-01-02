"""embeddington's entries in Claude Code and Claude Desktop on Windows, from inside WSL2.

Both start the server through ``wsl.exe``. Claude Code's settings are read from their file,
because ``claude mcp get`` starts the server to answer, which takes up to half a minute. They
are changed only by its own ``claude.exe``. Claude Desktop has no such program: its file is
written here, and only ever after a person's yes.

Nothing here raises for a Windows that doesn't answer, and nothing prints.
"""

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePath, PureWindowsPath

from installer import desktop, mcp_env
from installer.desktop import DESKTOP_KEY as NAME
from installer.errors import SetupError
from installer.mcp_clients import is_gone, same_folder
from installer.runner import TimeoutExpired
from installer.windows_side import to_linux

OURS, OTHER, ABSENT, UNREADABLE = "ours", "other", "absent", "unreadable"

CHANGE_SECONDS = 120
_ANOTHER_PROGRAM = "another program"
_REMOVE = ["mcp", "remove", NAME, "-s", "user"]
# wsl.exe's options that take a value, by what they name.
_OPTIONS = {
    "-d": "distro",
    "--distribution": "distro",
    "-u": "user",
    "--user": "user",
    "--cd": "folder",
}


@dataclass(frozen=True)
class Entry:
    """What Claude on Windows has under our name.

    Attributes:
        whose: One of these:

            - OURS: it names this system and this user, and its folder is this install or gone.
            - OTHER: any other entry. It is replaced only after a person's yes.
            - ABSENT: there is none.
            - UNREADABLE: that couldn't be found out. Never take it for "there is none".
        right: Whether it is exactly what `words` gives now.
        says: What it is, for a person: "Ubuntu-22.04, user me, /home/me/embeddington", or why
            it can't be read. Empty only for ABSENT. It never has another program's settings,
            but names and folders can hold ``[``, which rich takes for markup.
    """

    whose: str
    right: bool
    says: str


_NONE = Entry(ABSENT, False, "")
# For the states of `windows_side.Seen` that come without facts.
_UNSEEN = {
    "unknown": Entry(UNREADABLE, False, "Windows didn't answer"),
    "no-windows": Entry(UNREADABLE, False, "Linux can't start Windows programs here"),
    "not-wsl2": _NONE,
}


def words(repo_root, place, *, env=None, home=None) -> list[str]:
    """What Claude on Windows has to start, word by word.

    The variables are arguments of ``/usr/bin/env``, because those that are set for ``wsl.exe``
    don't arrive inside.

    Args:
        repo_root: The clone root.
        place: This system's `windows_side.Place`.
        env: As for `mcp_env.server_env`.
        home: As for `mcp_env.server_env`.

    Returns:
        The argv, "wsl.exe" first.
    """
    root = Path(repo_root).absolute()
    return [
        *("wsl.exe", "-d", place.distro, "-u", place.user, "--cd", "/", "--exec", "/usr/bin/env"),
        *(f"{name}={value}" for name, value in mcp_env.server_env(env, home).items()),
        str(mcp_env.mcp_python(root)),
        str(root / "mcp" / "server.py"),
    ]


def _taken_apart(args):
    """The options in front of the command that wsl.exe is given, and the install it starts.

    The install is the folder of the first ``mcp/server.py`` with a full path, or None.
    """
    named, rest = {}, list(args)
    while len(rest) > 1 and rest[0] in _OPTIONS:
        named[_OPTIONS[rest[0]]] = rest[1]
        rest = rest[2:]
    servers = (Path(word) for word in rest if word.startswith("/"))
    found = (path.parents[1] for path in servers if path.parts[-2:] == ("mcp", "server.py"))
    return named.get("distro"), named.get("user"), next(found, None)


def judge(spec, repo_root, place, *, env=None, home=None) -> Entry:
    """Whose an entry is, and whether it is right.

    Args:
        spec: The value under our name in an ``mcpServers``, or None when there is none.
        repo_root: The clone root.
        place: This system's `windows_side.Place`.
        env: As for `mcp_env.server_env`.
        home: As for `mcp_env.server_env`.

    Returns:
        An `Entry`, never UNREADABLE.
    """
    if spec is None:
        return _NONE
    command = spec.get("command") if isinstance(spec, dict) else None
    args = spec.get("args") if isinstance(spec, dict) else None
    known = isinstance(command, str) and PureWindowsPath(command).name.lower() in ("wsl.exe", "wsl")
    if not known or not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        return Entry(OTHER, False, _ANOTHER_PROGRAM)
    distro, user, folder = _taken_apart(args)
    says = ", ".join(
        [
            distro or "no system named",
            f"user {user}" if user else "no user named",
            str(folder or _ANOTHER_PROGRAM),
        ]
    )
    ours = (
        distro is not None
        and distro.casefold() == place.distro.casefold()
        and user == place.user
        and folder is not None
        and (same_folder(folder, repo_root) or is_gone(folder))
    )
    right = [command, *args] == words(repo_root, place, env=env, home=home)
    return Entry(OURS, right, says) if ours else Entry(OTHER, False, says)


def _settings(run, facts):
    """Claude Code's settings files, the one that counts first: as Windows and as Linux name each.

    Where there is a ``.config.json``, Claude Code (tried with 2.1.358) neither reads nor writes
    ``.claude.json``. Linux' name is None when it has none.
    """
    if facts.claude_config:
        base, names = facts.claude_config, (".config.json", ".claude.json")
    else:
        base, names = facts.profile, (r".claude\.config.json", ".claude.json")
    here = to_linux(run, base)
    for name in names:
        yield str(PureWindowsPath(base) / name), here and here.joinpath(*name.split("\\"))


def _may_be_in_windows(path):
    """Whether a file that Linux doesn't find may be there for Windows, behind a link."""
    folder = path.parent
    return os.path.islink(path) or (os.path.islink(folder) and is_gone(folder))


def code_entry(run, seen, repo_root, **where) -> Entry:
    """Our entry in Claude Code on Windows, read from its settings file.

    Args:
        run: runner.run-compatible callable.
        seen: What `windows_side.look` came to. Without facts the entry is UNREADABLE, and
            ABSENT for "not-wsl2".
        repo_root: The clone root.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        An `Entry`.
    """
    if seen.facts is None:
        return _UNSEEN[seen.state]
    for theirs, path in _settings(run, seen.facts):
        unreadable = Entry(UNREADABLE, False, f"{theirs} can't be read")
        if path is None:
            return unreadable
        try:
            servers = json.loads(path.read_text(encoding="utf-8-sig")).get("mcpServers")
            spec = None if servers is None else servers.get(NAME)
        except FileNotFoundError:
            if _may_be_in_windows(path):
                return unreadable
        except (OSError, ValueError, AttributeError):  # the last one: JSON of another shape
            return unreadable
        else:
            return judge(spec, repo_root, seen.place, **where)
    # Without its folder, the drive may only be missing in Linux.
    return unreadable if is_gone(path.parent) else _NONE


def _claude(run, seen):
    """A callable that runs Windows' ``claude.exe``, or None when Linux can't find one.

    It takes the arguments, and returns False when the program didn't start or didn't end.
    """
    program = to_linux(run, seen.facts.claude) if seen.facts.claude else None
    # From a folder of Linux, a Windows program would start in a network folder.
    folder = to_linux(run, seen.facts.profile)
    if program is None or folder is None:
        return None

    def ask(args):
        how = {"timeout": CHANGE_SECONDS, "own_session": True, "stdin_devnull": True}
        try:
            res = run([str(program), *args], cwd=folder, errors="replace", **how)
        except (OSError, TimeoutExpired):
            return False
        return res.rc != 127  # so `runner.run` says that it isn't there

    return ask


def connect_code(run, seen, repo_root, *, replace=False, **where) -> str:
    """Make our entry in Claude Code on Windows the one that `words` gives.

    Whether it worked is read from the settings file: ``claude mcp add`` can exit with 0 and
    have added nothing. When that left no entry at all, it is tried once more. Only an entry that
    was read is removed: the add refuses a name that exists, so one that came since stays.

    Args:
        run: runner.run-compatible callable.
        seen: What `windows_side.look` came to.
        repo_root: The clone root.
        replace: Whether a person said yes to replacing an entry that is OTHER.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        One of these:

            - "registered": the entry is right. Nothing was run when it already was.
            - "failed": it isn't, and there may be none now: show `by_hand`. Nothing was run when
              ``seen`` has no facts or the settings can't be read.
            - "by-hand": Linux can't run this Claude Code, as with one from npm: show `by_hand`.
            - "other": somebody else's, and ``replace`` is False. Nothing was run.
    """
    entry = code_entry(run, seen, repo_root, **where)
    if seen.facts is None or entry.whose == UNREADABLE:
        return "failed"
    if entry.right:
        return "registered"
    if entry.whose == OTHER and not replace:
        return "other"
    claude = _claude(run, seen)
    if claude is None:
        return "by-hand"
    if entry.whose != ABSENT and not claude(_REMOVE):
        return "failed"
    for _ in range(2):
        ended = claude(_add(repo_root, seen.place, **where))
        entry = code_entry(run, seen, repo_root, **where)
        if entry.right:
            return "registered"
        if not ended or entry.whose != ABSENT:
            break
    return "failed"


def remove_code(run, seen, repo_root, **where) -> bool:
    """Take our entry out of Claude Code on Windows, if it is OURS.

    Args:
        run: runner.run-compatible callable.
        seen: What `windows_side.look` came to.
        repo_root: The clone root.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        True when nothing of ours is left, also when nothing was or the entry is OTHER. False
        when it is still there, as with a Claude Code from npm, and when that can't be told:
        without an answer from Windows, or with settings that can't be read.
    """
    entry = code_entry(run, seen, repo_root, **where)
    if entry.whose == OURS:
        claude = _claude(run, seen)
        if claude is None:
            return False
        claude(_REMOVE)
        entry = code_entry(run, seen, repo_root, **where)
    return entry.whose in (ABSENT, OTHER)


def _add(repo_root, place, **where):
    """The arguments that register our entry."""
    return ["mcp", "add", NAME, "--scope", "user", "--", *words(repo_root, place, **where)]


def by_hand(repo_root, place, *, remove_only=False, **where) -> list[str]:
    """The lines a person can run in Windows' Command Prompt.

    Args:
        repo_root: The clone root.
        place: This system's `windows_side.Place`, or None when it isn't known.
        remove_only: Whether only the line that removes the entry is wanted.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        The line that removes the entry, then the one that adds it: `mcp add` refuses a name that
        exists. Without a ``place`` only the first, because the second has to name it.
    """
    lines = [_REMOVE]
    if place is not None and not remove_only:
        lines.append(_add(repo_root, place, **where))
    return [" ".join(map(_quoted, ["claude", *line])) for line in lines]


def _quoted(word):
    """A word as the Command Prompt takes it. It would cut an unquoted one at ``&``, too."""
    if re.fullmatch(r"[\w./:=@+-]+", word, re.ASCII):
        return word
    quoted = subprocess.list2cmdline([word])
    return quoted if quoted.startswith('"') else f'"{quoted}"'


# --- Claude Desktop ------------------------------------------------------------------------

_DESKTOP_FILE = desktop.CONFIG_RELPATH.name


@dataclass(frozen=True)
class DesktopConfigFile:
    """One file, or one folder, that Claude Desktop on Windows may read our entry from.

    Attributes:
        path: The file as Linux finds it. A `PureWindowsPath`, which can't be opened by mistake,
            where Linux has no name for it or where it isn't to be touched.
        entry: Our `Entry` in it.
        plan: The `desktop.MergePlan` that makes the entry right. None for what wasn't looked
            into: a folder in ``Facts.desktop_unseen``, or a Windows that didn't answer.
        reached: Whether Linux can read the file, or see that there is none. Only when it can,
            a plan that isn't ``ok`` is the fault of what is in it.
    """

    path: PurePath
    entry: Entry
    plan: desktop.MergePlan | None
    reached: bool = False


def desktop_entry(repo_root, place, **where) -> dict:
    """The entry that Claude Desktop on Windows gets.

    Args:
        repo_root: The clone root.
        place: This system's `windows_side.Place`.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        ``{"command": "wsl.exe", "args": [...]}``.
    """
    command, *args = words(repo_root, place, **where)
    return {"command": command, "args": args}


def _identity(path):
    """What two names of one file have in common: its folder on the disk, and its name there.

    A junction can look like a link to Linux, or like a folder with the same inode. The file's
    own inode won't do: a write gives one of two hard links a new file.
    """
    real = Path(os.path.realpath(path))
    try:
        folder = os.stat(real.parent)
    except OSError:
        return str(real)
    return (folder.st_dev, folder.st_ino, real.name) if folder.st_ino else str(real)


def _desktop_places(run, seen):
    """Claude Desktop's file in each of its folders, or None for it: ``(folder, path)``.

    One that two folders lead to comes once.
    """
    known = set()
    for folder in seen.facts.desktop_dirs if seen.facts else ():
        here = to_linux(run, folder)
        path = here and here / _DESKTOP_FILE
        identity = _identity(path) if path else folder
        if identity not in known:
            known.add(identity)
            yield folder, path


def desktop_files(run, seen) -> list[Path]:
    """Claude Desktop's config files that Linux has a name for. They may not exist.

    None doesn't mean that Claude Desktop isn't installed: `desktop_entries` tells.

    Args:
        run: runner.run-compatible callable.
        seen: What `windows_side.look` came to.

    Returns:
        ``claude_desktop_config.json`` in each of ``Facts.desktop_dirs``.
    """
    return [path for _folder, path in _desktop_places(run, seen) if path]


def _planned(path, spec, repo_root, owner):
    """The plan for one file, where "it isn't there" is only said of a folder that is."""
    text, error = desktop._read_config(path)
    if text is None and not error and (_may_be_in_windows(path) or is_gone(path.parent)):
        error = "can't be read"
    if error:
        return desktop.MergePlan(False, "", "", False, [], error)
    return desktop.plan_config_merge(text, spec, repo_root, owner=owner)


def _opens(path):
    """Whether Linux can open a file at all, whatever is in it."""
    try:
        path.open("rb").close()
    except OSError:
        return False
    return True


def desktop_configs(run, seen, repo_root, **where) -> list[DesktopConfigFile]:
    """Everything that is known about our entry in Claude Desktop on Windows. Changes nothing.

    Args:
        run: runner.run-compatible callable.
        seen: What `windows_side.look` came to.
        repo_root: The clone root.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        First one for each of ``Facts.desktop_dirs``, then one for each of
        ``Facts.desktop_unseen``. Without facts a single one that says why. So it is empty only
        when Claude Desktop isn't installed in Windows, or for "not-wsl2".
    """
    if seen.facts is None:
        if seen.state == "not-wsl2":
            return []
        path = PureWindowsPath(r"%APPDATA%\Claude") / _DESKTOP_FILE
        return [DesktopConfigFile(path, _UNSEEN[seen.state], None)]

    def owner(spec, root):
        entry = judge(spec, root, seen.place, **where)
        whose = desktop.ANOTHER_INSTALL if entry.whose == OTHER else desktop.THIS_INSTALL
        return desktop.ConfigEntry(whose, entry.says)

    found = []
    for folder, path in _desktop_places(run, seen):
        if path is None:
            path = PureWindowsPath(folder) / _DESKTOP_FILE
            plan = desktop.MergePlan(False, "", "", False, [], "can't be read from Linux")
        else:
            ours = desktop_entry(repo_root, seen.place, **where)
            plan = _planned(path, ours, repo_root, owner)
        if plan.ok:
            spec = desktop._load(plan.before).get("mcpServers", {}).get(NAME)
            entry = judge(spec, repo_root, seen.place, **where)
        else:
            entry = Entry(UNREADABLE, False, f"{path} {plan.reason}")
        reached = plan.ok or (isinstance(path, Path) and _opens(path))
        found.append(DesktopConfigFile(path, entry, plan, reached))
    for folder in seen.facts.desktop_unseen:
        says = f"{folder} isn't on a drive of this PC, so I didn't look there"
        unseen = Entry(UNREADABLE, False, says)
        found.append(DesktopConfigFile(PureWindowsPath(folder), unseen, None))
    return found


def desktop_entries(run, seen, repo_root, **where) -> list[tuple[PurePath, Entry]]:
    """Our entry in each of Claude Desktop's files on Windows. Changes nothing.

    Args:
        run: runner.run-compatible callable.
        seen: What `windows_side.look` came to.
        repo_root: The clone root.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        ``(path, entry)`` for each of `desktop_configs`. ABSENT is a file that has no entry of
        our name, or isn't there though its folder is. What can't be read or wasn't looked into
        is UNREADABLE, and its path may be a `PureWindowsPath`. An empty list means that Claude
        Desktop isn't installed in Windows.
    """
    configs = desktop_configs(run, seen, repo_root, **where)
    return [(config.path, config.entry) for config in configs]


def write_desktop(changes, *, now, again=None) -> list[Path | None]:
    """Write planned changes to Claude Desktop's files on Windows, each with a backup.

    Args:
        changes: ``(path, plan, doing)`` for each file. Every plan is ``ok``, and ``doing`` is
            what is done, in front of the file's name: "take embeddington out of".
        now: Aware datetime for the backups' names.
        again: The command that tries it again, for the error.

    Returns:
        Each file's backup. None for one that didn't exist, or that an earlier write has changed
        already, because it is the same file under another name.

    Raises:
        SetupError: EMB-82 when one couldn't be written. It names that file, which wasn't changed,
            and those that were changed before it.
    """
    made = []
    for path, plan, doing in changes:
        backup = None
        if made and desktop._read_config(path)[0] == plan.after:
            made.append(None)
            continue
        try:
            backup = desktop._backup_path(path, now)
            made.append(desktop.apply_config_merge(path, plan, now=now, on_windows=True))
        except (OSError, ValueError) as exc:
            said = [
                f"Couldn't {doing} {path}: {exc.__class__.__name__}. I didn't change that file."
            ]
            if backup and os.path.exists(backup):
                said.append(f"Your original is also saved as {backup}.")
            for (written, *_), saved in zip(changes, made, strict=False):
                kept = f"; its original is saved as {saved}" if saved else ""
                said.append(f"{written} was already changed{kept}.")
            quit_first = (
                "Quit Claude Desktop in Windows completely, also its icon next to the clock"
            )
            if isinstance(exc, UnicodeError):
                fix = (
                    f"{path} has a character that can't be written: half of a pair, such as "
                    "\\ud83d alone. Take it out, then try again."
                )
            elif isinstance(exc, ValueError):  # from `desktop.apply_config_merge`
                fix = f"Another program changed {path} meanwhile. {quit_first}, then try again."
            else:
                fix = f"{quit_first}, and make sure you can write {path}. Then try again."
            raise SetupError("EMB-82", " ".join(said), fix, fix_command=again) from exc
    return made


def remove_desktop(run, seen, repo_root, *, now, **where) -> list[Path]:
    """Take our entry out of Claude Desktop's files on Windows, where it is OURS.

    Only for after a person's yes. What can't be read stays as it is: `desktop_entries` names it.

    Args:
        run: runner.run-compatible callable.
        seen: What `windows_side.look` came to.
        repo_root: The clone root.
        now: Aware datetime for the backups' names.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        The backup of each file that was changed.

    Raises:
        SetupError: As `write_desktop`.
    """
    ours = [
        (config.path, desktop.plan_config_removal(config.plan.before), "take embeddington out of")
        for config in desktop_configs(run, seen, repo_root, **where)
        if config.entry.whose == OURS
    ]
    return [backup for backup in write_desktop(ours, now=now) if backup]
