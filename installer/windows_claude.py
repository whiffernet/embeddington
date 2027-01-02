"""embeddington's entries in Claude Code and Claude Desktop on Windows, from inside WSL2.

Both start the server through ``wsl.exe``. Claude Code's settings are read from their file,
because ``claude mcp get`` starts the server to answer, which takes up to half a minute. They
are changed only by its own ``claude.exe``. Claude Desktop has no such program: its file is
written here, and only ever after a person's yes.

Nothing here raises for a Windows that doesn't answer. Only what asks a person prints: `offer` and
`offer_desktop`. What looks after the entries later (`refresh`, `state`) asks nobody and never
adds one.
"""

import contextlib
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePath, PureWindowsPath

from rich.markup import escape

from consumer import state_paths
from installer import desktop, mcp_env, path_shim, ui, windows_side
from installer.desktop import DESKTOP_KEY as NAME
from installer.engine.files import write_private
from installer.errors import SetupError
from installer.mcp_clients import is_gone, same_folder
from installer.runner import TimeoutExpired
from installer.windows_side import to_linux

OURS, OTHER, ABSENT, UNREADABLE = "ours", "other", "absent", "unreadable"

CHANGE_SECONDS = 120
# How long the server looks for the databases before it greets Claude. Only for Claude on Windows,
# where a break stops WSL2 and with it the databases. Claude Code gives up at 30 s. Measured on
# Windows at GitHub, it connected 27 to 29 s after such a stop with the 15 s of `mcp/config.py`, and
# about 15 s after it with these 5. With WSL2 awake it takes about 5 s either way. A server that
# greets before the databases are there says so at a question, and looks again at the next ones, at
# most every 20 s: a question asked at once had its real answer about 37 s after the start.
_DEADLINE = {"EMBEDDINGTON_STARTUP_DEADLINE": "5"}
_ANOTHER_PROGRAM = "another program"
# What an entry starts, for `question`.
INSTALL, LINUX_PATH, PROGRAM = "install", "linux-path", "program"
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
        starts: INSTALL for an embeddington through wsl.exe, LINUX_PATH for one that Windows can't
            start, because its command is a path of Linux, and PROGRAM for anything else.
        here: Whether it starts this install's folder and names no other system or user. One
            that is OTHER all the same was made by hand or by an older version.
        digest: For OTHER, the SHA-256 of all of it, its settings too: "another program" is all
            that ``says`` has for any of them, and a yes is for one.
    """

    whose: str
    right: bool
    says: str
    starts: str = PROGRAM
    here: bool = False
    digest: str = field(default="", repr=False)


_NONE = Entry(ABSENT, False, "")
# For the states of `windows_side.Seen` that come without facts.
UNSEEN = {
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
    variables = {**mcp_env.LIMITED_ENV, **_DEADLINE, **mcp_env.server_env(env, home)}
    return [
        *("wsl.exe", "-d", place.distro, "-u", place.user, "--cd", "/", "--exec", "/usr/bin/env"),
        *(f"{name}={value}" for name, value in variables.items()),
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
    digest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
    command = spec.get("command") if isinstance(spec, dict) else None
    args = spec.get("args") if isinstance(spec, dict) else None
    known = isinstance(command, str) and PureWindowsPath(command).name.lower() in ("wsl.exe", "wsl")
    listed = isinstance(args, list) and all(isinstance(arg, str) for arg in args)
    if not known or not listed:
        # An npm `claude` of Windows that was started from Linux wrote these.
        folder = _taken_apart(args)[2] if listed and str(command).startswith("/") else None
        if folder:
            says = f"{folder}, by a path that only Linux knows"
            here = same_folder(folder, repo_root)
            return Entry(OTHER, False, says, LINUX_PATH, here, digest)
        return Entry(OTHER, False, _ANOTHER_PROGRAM, digest=digest)
    distro, user, folder = _taken_apart(args)
    says = ", ".join(
        [
            distro or "no system named",
            f"user {user}" if user else "no user named",
            str(folder or _ANOTHER_PROGRAM),
        ]
    )
    this_system = distro is not None and distro.casefold() == place.distro.casefold()
    here = folder is not None and same_folder(folder, repo_root)
    ours = this_system and user == place.user and folder is not None and (here or is_gone(folder))
    here = here and (this_system or distro is None) and user in (place.user, None)
    right = [command, *args] == words(repo_root, place, env=env, home=home)
    starts = INSTALL if folder else PROGRAM
    if ours:
        return Entry(OURS, right, says, starts, here)
    return Entry(OTHER, False, says, starts, here, digest)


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
        return UNSEEN[seen.state]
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


def connect_code(run, seen, repo_root, *, replace=False, adds=True, **where) -> str:
    """Make our entry in Claude Code on Windows the one that `words` gives.

    Whether it worked is read from the settings file: ``claude mcp add`` can exit with 0 and
    have added nothing. When that left no entry at all, it is tried once more. Only an entry that
    was read is removed: the add refuses a name that exists, so one that came since stays.

    Args:
        run: runner.run-compatible callable.
        seen: What `windows_side.look` came to.
        repo_root: The clone root.
        replace: The `Entry` that is OTHER and that a person said yes to replacing: one that isn't
            the same any more stays. True is for whatever is there.
        adds: Whether to add one where there is none. A repair doesn't.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        One of these:

            - "registered": the entry is right. Nothing was run when it already was.
            - "failed": it isn't, and there may be none now: show `by_hand`. Nothing was run when
              ``seen`` has no facts or the settings can't be read.
            - "by-hand": Linux can't run this Claude Code, as with one from npm: show `by_hand`.
            - "other": somebody else's, and not what ``replace`` allows. Nothing was run.
            - "absent": there is none, and ``adds`` is False. Nothing was run.
    """
    entry = code_entry(run, seen, repo_root, **where)
    if seen.facts is None or entry.whose == UNREADABLE:
        return "failed"
    if entry.right:
        return "registered"
    if entry.whose == OTHER and replace is not True and replace != entry:
        return "other"
    if entry.whose == ABSENT and not adds:
        return "absent"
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
    return [" ".join(map(quoted, ["claude", *line])) for line in lines]


def quoted(word):
    """A word as the Command Prompt takes it. It would cut an unquoted one at ``&``, too.

    Args:
        word: Any text.

    Returns:
        The word, in quotes where it needs them.
    """
    if re.fullmatch(r"[\w./:=@+-]+", word, re.ASCII):
        return word
    line = subprocess.list2cmdline([word])
    return line if line.startswith('"') else f'"{line}"'


def connect_shown(run, seen, repo_root, shown, *, adds=True, **where) -> tuple[str, Entry]:
    """`connect_code` on a person's yes, and what Claude Code has afterwards.

    Args:
        run: runner.run-compatible callable.
        seen: What `windows_side.look` came to.
        repo_root: The clone root.
        shown: The `Entry` that the question named, or None for one that named none.
        adds: As for `connect_code`.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        What `connect_code` returns, and the `Entry` that is there now. "other" means that it is
        somebody else's and not ``shown``, also when it came while ours was added.
    """
    done = connect_code(run, seen, repo_root, replace=shown or False, adds=adds, **where)
    now = code_entry(run, seen, repo_root, **where)
    if now.right:
        return "registered", now
    if now.whose == OTHER and now != shown:
        return "other", now
    return ("failed" if done in ("other", "registered") else done), now


def hand_lines(repo_root, seen, entry, *, before=None, **where) -> list[str]:
    """How a person connects Claude Code on Windows without us, line by line.

    Args:
        repo_root: The clone root.
        seen: What `windows_side.look` came to, with a place.
        entry: The `Entry` that is there now.
        before: The one that was there before we tried.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        A heading, `by_hand`'s lines, and what the first of them does. When our try has removed
        the entry and added none, that first, and only the line that adds one.
    """
    heading = "In Windows, open Command Prompt and run:"
    lines = [f"  {line}" for line in by_hand(repo_root, seen.place, **where)]
    if before is not None and before.whose in (OURS, OTHER) and entry.whose == ABSENT:
        gone = (
            f"The old {NAME} entry ({before.says}) is gone: I removed it, but couldn't add the new "
            "one. The command below puts one back, for this embeddington."
        )
        return [gone, heading, lines[-1]]
    first = f"The first line removes the old {NAME} entry. If there is none, it says so: go on."
    if entry.whose == UNREADABLE:
        first = (
            f"I couldn't see what is there now ({entry.says}). The first line removes whatever "
            f"has the name {NAME}."
        )
    return [heading, *lines, first]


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
        theirs: The file, or the folder, as Windows names it.
    """

    path: PurePath
    entry: Entry
    plan: desktop.MergePlan | None
    reached: bool = False
    theirs: str = ""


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


def is_hidden(path) -> bool:
    """Whether Linux doesn't find a file that Windows may have, as when its drive isn't mounted.

    Args:
        path: A `DesktopConfigFile.path`.

    Returns:
        False for one that Linux finds and may not open, or that something keeps open.
    """
    if not isinstance(path, Path):
        return True
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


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
        An entry that is ABSENT is a file that has none of our name, or that isn't there though
        its folder is. What can't be read or wasn't looked into is UNREADABLE.
    """
    if seen.facts is None:
        if seen.state == "not-wsl2":
            return []
        path = PureWindowsPath(r"%APPDATA%\Claude") / _DESKTOP_FILE
        return [DesktopConfigFile(path, UNSEEN[seen.state], None, theirs=str(path))]

    def owner(spec, root):
        entry = judge(spec, root, seen.place, **where)
        whose = desktop.ANOTHER_INSTALL if entry.whose == OTHER else desktop.THIS_INSTALL
        return desktop.ConfigEntry(whose, entry.says)

    found = []
    for folder, path in _desktop_places(run, seen):
        theirs = PureWindowsPath(folder) / _DESKTOP_FILE
        if path is None:
            path = theirs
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
        found.append(DesktopConfigFile(path, entry, plan, reached, str(theirs)))
    for folder in seen.facts.desktop_unseen:
        says = f"{folder} {windows_side.NOT_ON_A_DRIVE}, so I didn't look there"
        unseen = Entry(UNREADABLE, False, says)
        found.append(DesktopConfigFile(PureWindowsPath(folder), unseen, None, theirs=folder))
    return found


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


def remove_desktop(run, seen, repo_root, *, now, shown=None, **where) -> list[Path]:
    """Take our entry out of Claude Desktop's files on Windows, where it is OURS.

    Only for after a person's yes. What can't be read stays as it is: `desktop_configs` names it.

    Args:
        run: runner.run-compatible callable.
        seen: What `windows_side.look` came to.
        repo_root: The clone root.
        now: Aware datetime for the backups' names.
        shown: The files the person said yes to, as `DesktopConfigFile.theirs` (default: all).
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        The backup of each file that was changed.

    Raises:
        SetupError: As `write_desktop`.
    """
    ours = [
        (config.path, desktop.plan_config_removal(config.plan.before), "take embeddington out of")
        for config in desktop_configs(run, seen, repo_root, **where)
        if config.entry.whose == OURS and (shown is None or config.theirs in shown)
    ]
    return [backup for backup in write_desktop(ours, now=now) if backup]


# --- what is there, and the questions ------------------------------------------------------

CODE, DESKTOP = "Claude Code on Windows", "Claude Desktop on Windows"
_NOT_THERE = ("not-offered", "not-offered")
# Why nothing was connected, for `Offered.why`.
SERVER, PACKAGES, CHOSEN, UNATTENDED = "server", "packages", "chosen", "unattended"


def later(*args, env=None) -> str:
    """How a person connects Claude on Windows another time, as the end of a sentence.

    Args:
        *args: What `embeddington-setup` is run with (default: ``--repair``).
        env: The environment whose PATH counts (default: this process's).

    Returns:
        It says which terminal, as other messages send a person to Windows' Command Prompt.
    """
    command = path_shim.setup_command(*(args or ("--repair",)), env=env)
    return _in_linux(command)


def _in_linux(command, when=""):
    """A command as the end of a sentence, with the terminal it is for."""
    return f"run {when}in your Linux (WSL2) terminal: {command}"


@dataclass(frozen=True)
class Found:
    """One Claude on Windows, as a person is asked about it.

    Attributes:
        name: `CODE` or `DESKTOP`.
        there: Whether it is installed. None when that can't be told; ``entry.says`` has why.
        entry: Our `Entry` in it. Of Claude Desktop's files, the one that says most: one that
            can't be read, else somebody else's, else one that isn't right.
        path: The program, for Claude Code.
        by_script: Whether Claude Code is npm's, which Linux can't run.
        unseen: Claude Desktop's folders that weren't looked into, in the words of `Entry.says`.
        outdated: The `Entry` that is OURS and not right, also when ``entry`` is another file's.
    """

    name: str
    there: bool | None
    entry: Entry
    path: str | None = None
    by_script: bool = False
    unseen: tuple[str, ...] = ()
    outdated: Entry | None = None


@dataclass(frozen=True)
class Offered:
    """What came of offering both, for the receipt.

    Attributes:
        code: registered | current | declined | by-hand | failed | held | outdated | not-offered.
            "held" is one that is there and wasn't asked about, "outdated" the same with an entry
            that `Found.outdated` has, and "not-offered" one that isn't there.
        desktop: config | current | declined | failed | held | outdated | not-offered.
        unseen: Why Windows couldn't be looked at, else empty.
        why: For "held" and "outdated", and for "current" where the server failed: SERVER,
            PACKAGES, CHOSEN or UNATTENDED.
        folders: `Found.unseen` of Claude Desktop.
    """

    code: str
    desktop: str
    unseen: str = ""
    why: str = ""
    folders: tuple[str, ...] = ()


def find(run, seen, repo_root, **where) -> tuple[Found, Found]:
    """Claude Code and Claude Desktop on Windows, each with our entry. Changes nothing.

    Args:
        run: runner.run-compatible callable.
        seen: What `windows_side.look` came to.
        repo_root: The clone root.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        A `Found` for each.
    """
    if seen.facts is None:
        unsure = UNSEEN[seen.state]
        there = False if unsure is _NONE else None
        return Found(CODE, there, unsure), Found(DESKTOP, there, unsure)
    program = seen.facts.claude or seen.facts.claude_script
    code = Found(CODE, False, _NONE)
    if program:
        entry = code_entry(run, seen, repo_root, **where)
        old = _outdated([entry])
        code = Found(CODE, True, entry, program, not seen.facts.claude, outdated=old)
    return code, _found_desktop(desktop_configs(run, seen, repo_root, **where))


def _outdated(entries):
    """The first entry that is OURS and isn't right, or None."""
    return next((entry for entry in entries if entry.whose == OURS and not entry.right), None)


def _found_desktop(configs):
    """The `Found` in `desktop_configs`, for a Windows that answered."""
    unseen = tuple(config.entry.says for config in configs if not config.plan)
    entries = [config.entry for config in configs if config.plan]
    if not entries:
        if unseen:
            entry = Entry(UNREADABLE, False, "; ".join(unseen))
            return Found(DESKTOP, None, entry, unseen=unseen)
        return Found(DESKTOP, False, _NONE)
    order = (UNREADABLE, OTHER, ABSENT, OURS)
    worst = min(entries, key=lambda entry: (order.index(entry.whose), entry.right))
    return Found(DESKTOP, True, worst, unseen=unseen, outdated=_outdated(entries))


def question(found) -> str:
    """What a person is asked about one Claude on Windows.

    Args:
        found: A `Found` that is there.

    Returns:
        The question. For an entry that is OTHER it says whose it is: only a yes to that replaces
        it. It can hold ``[``, which rich takes for markup.
    """
    name, entry = found.name, found.entry
    if entry.whose != OTHER:
        return f"Connect {name} to embeddington?"
    if entry.starts == INSTALL:
        return f"{name} runs the embeddington in {entry.says}. Use this one instead?"
    if entry.starts == LINUX_PATH:
        folder = entry.says.rpartition(",")[0]
        return (
            f"{name} has an old entry for the embeddington in {folder}. It can't work, because "
            "Windows can't start it that way. Replace it with one for this embeddington?"
        )
    return f"{name} has another program under the name {NAME}. Use this embeddington instead?"


def beforehand(found) -> str:
    """What a person should know before they say yes, where a yes doesn't connect by itself.

    Args:
        found: A `Found` that is there.

    Returns:
        Part of a sentence, or an empty text.
    """
    if found.entry.whose == UNREADABLE and found.name == DESKTOP:
        return f"{found.entry.says}, so the install can't change it, and shows you what to do"
    if found.entry.whose == UNREADABLE:
        return f"{found.entry.says}, so the install can only show you how to do it yourself"
    if found.by_script:
        return "the install can't change this one itself, and shows you two lines to run"
    return ""


def held(both, why) -> Offered:
    """The `Offered` of a run that didn't get to ask.

    Args:
        both: What `find` returned.
        why: SERVER, PACKAGES, CHOSEN or UNATTENDED.

    Returns:
        An `Offered` that has what is there.
    """
    code, found = both
    if code.there is None:
        return Offered(*_NOT_THERE, unseen=code.entry.says)

    def end(one):
        if not one.there:
            return "not-offered"
        return "outdated" if one.outdated else "current" if one.entry.right else "held"

    ends = (end(one) for one in both)
    return Offered(*ends, why=why, folders=found.unseen)


def silence_line(unseen, env=None) -> str:
    """What is said when Windows couldn't be looked at.

    Args:
        unseen: Why, as in ``Entry.says``.
        env: As for `later`.

    Returns:
        One line. It can hold ``[``, which rich takes for markup.
    """
    so = f"{unseen}, so I couldn't look for Claude there."
    if unseen == UNSEEN["no-windows"].says:
        return (
            f"{so} WSL2 has a setting for that in /etc/wsl.conf: take away enabled=false under "
            f"[interop] and restart Windows. Then {later(env=env)}"
        )
    return f"{so} To connect it later, {later(env=env)}"


def offer(
    console, run, repo_root, *, platform, input_fn, now, seen=None, ctx=None, home=None
) -> Offered:
    """Offer a person to connect each Claude on Windows. Without their yes nothing changes.

    Only for a run with somebody at the keyboard, and once the server has passed its check.

    Args:
        console: rich Console.
        run: runner.run-compatible callable.
        repo_root: The clone root.
        platform: What `context.this_platform` says.
        input_fn: Prompt reader.
        now: Aware datetime, for the backup of Claude Desktop's file.
        seen: What `windows_side.look` came to (default: it looks now).
        ctx: The EngineContext for the change to Claude Desktop's file (default: the real one).
        home: The Linux home directory (default: Path.home()).

    Returns:
        An `Offered`.
    """
    if seen is None:
        seen = windows_side.look(run, platform=platform)
    if seen.facts is None:
        if seen.state == "not-wsl2":
            return Offered(*_NOT_THERE)
        says = UNSEEN[seen.state].says
        _say(console, silence_line(says))
        return Offered(*_NOT_THERE, says)
    where = {"env": ctx.env, "home": home or ctx.home} if ctx else {"home": home}
    found, on_desktop = find(run, seen, repo_root, **where)
    code = _offer_code(console, run, seen, repo_root, input_fn, found, **where)
    if code != "not-offered":
        told(**where)  # connected, a no, or the lines to do it by hand
    how = {"platform": platform, "input_fn": input_fn, "now": now}
    done = offer_desktop(console, run, repo_root, **how, seen=seen, ctx=ctx, home=home)
    return Offered(code, done, folders=on_desktop.unseen)


def _say(console, *lines):
    """Print lines as they are, each in one piece so that it can be copied."""
    for line in lines:
        console.print(line, markup=False, highlight=False, soft_wrap=True)


def _ask(console, found, input_fn):
    """Ask `question`. Enter never replaces somebody else's entry."""
    return ui.confirm(
        console,
        escape(question(found)),
        default=found.entry.whose != OTHER,
        input_fn=input_fn,
    )


def _offer_code(console, run, seen, repo_root, input_fn, found, **where):
    """Claude Code's part of `offer`: its outcome for `Offered`."""
    if not found.there:
        return "not-offered"
    while True:
        if found.entry.right:
            console.print(f"[green]✓[/green] {CODE} already has embeddington.")
            return "current"
        known = beforehand(found)
        if known:
            _say(console, f"{CODE}: {known}.")
        else:
            runs = " ".join(words(repo_root, seen.place, **where))
            _say(console, f"{CODE} would get one entry, {NAME}, that runs:", f"  {runs}")
        if not _ask(console, found, input_fn):
            return "declined"
        shown = found.entry if found.entry.whose == OTHER else None
        done, entry = connect_shown(run, seen, repo_root, shown, **where)
        if done == "registered":
            console.print(f"[green]✓[/green] {CODE} is connected, in every directory.")
            return done
        if done != "other":
            break
        _say(console, f"The {NAME} entry of {CODE} has changed meanwhile, so I left it alone.")
        found = replace(found, entry=entry)
    if not known:
        _say(console, f"I couldn't connect {CODE} myself.")
    _say(console, *hand_lines(repo_root, seen, entry, before=found.entry, **where))
    return done


def offer_desktop(
    console, run, repo_root, *, platform, input_fn, now, seen=None, ctx=None, home=None
) -> str:
    """Claude Desktop's part of `offer`. Its file changes only by approving ``desktop-config``.

    Args:
        console: As for `offer`, and so are the others.
        run: runner.run-compatible callable.
        repo_root: The clone root.
        platform: What `context.this_platform` says.
        input_fn: Prompt reader.
        now: Aware datetime.
        seen: What `windows_side.look` came to, with facts (default: it looks now).
        ctx: The EngineContext.
        home: The Linux home directory.

    Returns:
        ``Offered.desktop``. "declined" can leave the change waiting in Pending.
    """
    from installer.engine import pending
    from installer.engine.context import EngineContext

    if seen is None:
        seen = windows_side.look(run, platform=platform)
    ctx = ctx or EngineContext.production(repo_root)
    if home is not None:
        ctx = replace(ctx, home=Path(home))
    ctx = replace(
        ctx, run=run, platform=platform, console=console, input_fn=input_fn, now=lambda: now
    )
    kind = "desktop-config"
    _code, found = find(run, seen, repo_root, env=ctx.env, home=ctx.home)
    if not found.there:
        if found.there is None:
            _say(console, *pending.left_out(ctx, kind, {}))
        return "not-offered"
    if found.entry.right:
        console.print(f"[green]✓[/green] {DESKTOP} already has embeddington.")
        _say(console, *pending.left_out(ctx, kind, {}))
        return "current"
    if known := beforehand(found):
        _say(console, f"{DESKTOP}: {known}.")
    if not _ask(console, found, input_fn):
        return "declined"
    try:
        waiting = pending.propose(ctx, kind, {}, why=f"Connect {DESKTOP} to embeddington.")
        if waiting.status != "pending":  # somebody did it meanwhile
            return "current"
        done = pending.approve(ctx, waiting.id)
    except pending.NeedsPerson as err:
        _say(console, str(err))
        return "declined"
    except SetupError as err:
        ui.show_error(console, err)
        return "failed"
    return "config" if done.status == "applied" else "declined"


# --- updates, moves and the status ---------------------------------------------------------


@dataclass(frozen=True)
class Refreshed:
    """What an update or a move found and did about Claude on Windows.

    Attributes:
        code: current | refreshed | failed | by-hand | absent | other | unreadable | unknown.
            "absent" is also a Claude Code that isn't installed. After "failed" there may be no
            entry any more.
        desktop: current | out-of-date | absent | other | unreadable | unknown. Its file is only
            looked at.
        code_says: Why, for a code that is "unreadable" or "unknown".
        desktop_says: The same for Claude Desktop.
        hand: For "failed" and "by-hand", what `hand_lines` gives.
        unseen: `Found.unseen` of Claude Desktop.
        asked: False where Linux can't start Windows programs, so that both are "unknown".
    """

    code: str
    desktop: str
    code_says: str = ""
    desktop_says: str = ""
    hand: tuple[str, ...] = ()
    unseen: tuple[str, ...] = ()
    asked: bool = True


# In the state dir: an entry that a repair is taking out, from before it does until `told`. It has
# `Entry.says`.
_TAKEN_OUT = "windows_claude_taken_out"


def _taken_out(env=None, home=None):
    """Where `_TAKEN_OUT` is."""
    env = os.environ if env is None else env
    return state_paths.resolve_state_dir(env, Path.home() if home is None else home) / _TAKEN_OUT


def _lost(code, **where):
    """The entry that an earlier repair took out and nobody was told of, or None.

    Args:
        code: The `Found` of Claude Code. With an entry in it, nothing is lost.
        **where: ``env`` and ``home``, as for `words`.
    """
    if not code.there or code.entry.whose != ABSENT:
        return None
    try:
        return Entry(OURS, False, _taken_out(**where).read_text(encoding="utf-8"), INSTALL)
    except (OSError, UnicodeDecodeError):
        return None


def needs_repair(code, **where) -> bool:
    """Whether `refresh` has something to do or to tell about Claude Code.

    Args:
        code: The `Found` of Claude Code.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        True for an entry that is out of date, and for one that an earlier repair lost.
    """
    return bool(code.outdated or _lost(code, **where))


def told(**where) -> None:
    """Take away the note of an entry that a repair lost, so that no later run tells of it.

    It goes when the lines were printed in front of a person, when an entry is back, or when a
    person said no. Lines for a program count once it has them. Never raises.

    Args:
        **where: ``env`` and ``home``, as for `words`.
    """
    with contextlib.suppress(OSError):  # better said twice than never
        _taken_out(**where).unlink(missing_ok=True)


def _found_later(run, repo_root, platform, where):
    """`windows_side.look` and `find` for an entry made earlier: ``(seen, code, desktop)``.

    A file that can't be read because `wslpath` gave no answer counts as a silent Windows.
    """
    seen = windows_side.look(run, platform=platform, env=where.get("env"))
    both = find(run, seen, repo_root, **where)
    if windows_side.silence(**windows_side.LOOK):
        unknown = UNSEEN["unknown"]
        both = [
            replace(one, there=None, entry=unknown)
            if one.there and one.entry.whose == UNREADABLE
            else one
            for one in both
        ]
    return seen, *both


def refresh(run, repo_root, *, platform, on_stop=None, **where) -> Refreshed:
    """Repair our entry in Claude Code on Windows, and look at Claude Desktop's.

    Only an entry that is OURS is repaired. None is ever added, so one that an earlier repair lost
    stays away until a person connects it. Until `told`, that is "failed" here each time.

    Args:
        run: runner.run-compatible callable.
        repo_root: The clone root.
        platform: What `context.this_platform` says.
        on_stop: Given a `Refreshed` when somebody stops the repair after it began to change
            something: what they have to hear before the run ends.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        A `Refreshed`.
    """
    seen, code, on_desktop = _found_later(run, repo_root, platform, where)

    def came_to(word, says="", before=None, now=None):
        hand = hand_lines(repo_root, seen, now, before=before, **where) if before else ()
        return Refreshed(
            word,
            "out-of-date" if on_desktop.outdated else _came_to(on_desktop),
            says,
            on_desktop.entry.says if on_desktop.entry.whose == UNREADABLE else "",
            tuple(hand),
            on_desktop.unseen,
            seen.state != "no-windows",
        )

    lost = _lost(code, **where)
    if lost:
        return came_to("failed", before=lost, now=code.entry)
    if code.entry.whose in (OURS, OTHER):
        told(**where)  # there is one again
    if not code.outdated:
        word = _came_to(code)
        return came_to(word, code.entry.says if word in ("unreadable", "unknown") else "")

    changing = False

    def watched(cmd, **how):
        nonlocal changing
        if cmd[0] != "wslpath" and not changing:
            changing = True
            with contextlib.suppress(OSError):
                write_private(_taken_out(**where), code.entry.says)
        return run(cmd, **how)

    try:
        done, now = connect_shown(watched, seen, repo_root, None, adds=False, **where)
    except KeyboardInterrupt:
        now = code_entry(run, seen, repo_root, **where) if changing else code.entry
        if changing and not now.right and on_stop:
            on_stop(came_to("failed", before=code.entry, now=now))
        raise
    if changing and now.whose in (OURS, OTHER):
        told(**where)
    if done not in ("failed", "by-hand"):
        return came_to("refreshed" if done == "registered" else done)
    if not changing and windows_side.silence(**windows_side.LOOK):
        return came_to("unknown", UNSEEN["unknown"].says)
    return came_to(done, before=code.entry, now=now)


def _came_to(found):
    """A `Found` in the words of `Refreshed`, for one that needs no repair."""
    if found.there is None:
        return "unknown"
    return "current" if found.entry.right else found.entry.whose


def repair_lines(done) -> list[str]:
    """What a person has to do themselves after a repair that didn't work.

    An entry may be gone by then, so these are for right after the repair: a run can stop before
    its receipt.

    Args:
        done: The `Refreshed`.

    Returns:
        Lines as `refresh_lines` has them, empty for anything but "by-hand" and "failed".
    """
    if done.code == "by-hand":
        first = f"{CODE} has an old {NAME} entry, and I can't change this Claude Code myself."
    elif done.code == "failed":
        first = f"I couldn't repair the {NAME} entry of {CODE}."
    else:
        return []
    return [first, *done.hand]


def refresh_lines(done, *, moved=None) -> list[str]:
    """What an update or a move says about a `Refreshed`, besides the repair.

    Args:
        done: The `Refreshed`.
        moved: After a move, the command that runs ``embeddington`` in the new folder, as a shell
            takes it. Then an entry is likely to be wrong, so what couldn't be looked at is said
            too where that lasts: every update would repeat it, and `state` has it.

    Returns:
        Lines to print as they are, each in one piece: they have commands to copy. They can hold
        ``[``, which rich takes for markup. Empty when there is nothing to tell.
    """
    lines = []
    # Folders that weren't looked into have lines of their own, below.
    silent = [
        (name, says)
        for name, came_to, says in (
            (CODE, done.code, done.code_says),
            (DESKTOP, done.desktop, "" if done.unseen else done.desktop_says),
        )
        if came_to == "unknown" and says
    ]
    if done.asked or moved:
        if len(silent) == 2:
            lines.append(f"Windows:  {silent[0][1]}, so I couldn't check Claude there.")
        else:
            lines += [f"{name}: {_unchecked(says)}" for name, says in silent]
    if done.code == "unreadable":
        lines.append(f"{CODE}: {_unchecked(done.code_says)}")
    if done.desktop == "unreadable":
        lines.append(f"{DESKTOP}: {_unchecked(done.desktop_says)}")
    if moved:
        if silent and done.asked:
            lines.append(
                f"If you use Claude on Windows, {_in_linux(f'{moved} update', 'this later ')}"
            )
        lines += [f"{DESKTOP}: {says}." for says in done.unseen]
    if done.desktop == "out-of-date":
        lines.append(
            f"{DESKTOP} has an old {NAME} entry. I change it only with your yes: "
            f"{propose_line(moved)}"
        )
    return lines


def _unchecked(says):
    """The end of a line about a Claude whose entry isn't known."""
    return f"{says}, so I couldn't check its {NAME} entry."


def propose_line(command=None, env=None) -> str:
    """How a person repairs our entry in Claude Desktop on Windows.

    Args:
        command: After a move, the command that runs ``embeddington`` in the new folder.
        env: As for `later`.

    Returns:
        The end of a sentence, with the command.
    """
    words = ("propose", "desktop-config")
    if command:
        return _in_linux(" ".join((command, *words)))
    return _in_linux(path_shim.person_command(*words, env=env))


_GONE = "a repair took the old entry out and couldn't add the new one"
_CANNOT_ASK = "Linux can't start Windows programs here, or the Windows drive isn't at /mnt/c"


def state(run, repo_root, *, platform, clients, **where) -> dict | None:
    """Claude on Windows for the status document. Changes nothing, never raises.

    Args:
        run: runner.run-compatible callable.
        repo_root: The clone root.
        platform: What `context.this_platform` says.
        clients: The record of MCP clients, as `mcp_clients.read_clients` returns it.
        **where: ``env`` and ``home``, as for `words`.

    Returns:
        None outside WSL2. Else a dict with:

            - code: registered | out of date | not registered | another install | not installed |
              can't be read | unknown | can't be asked.
            - desktop: The same words, or "connected <ISO time>" for an entry that is right and
              that Claude Desktop has used.
            - code_says, desktop_says: Whose the entry is, or why it isn't known. Only there
              when there is something to say. For "not registered" that is a repair that lost
              the entry, as long as nobody was told.
            - code_by_hand: True for an "out of date" that only a person can repair.
            - desktop_unseen: A sentence for each folder that wasn't looked into, if any.
            - desktop_server: `desktop.desktop_server`'s answer while ``desktop`` is connected.
    """
    seen, code, on_desktop = _found_later(run, repo_root, platform, where)
    if seen.state == "not-wsl2":
        return None
    found = {}
    for key, one in (("code", code), ("desktop", on_desktop)):
        found[key], says = _in_a_word(one, seen)
        if says:
            found[f"{key}_says"] = says
    if code.outdated and code.by_script:
        found["code_by_hand"] = True
    if _lost(code, **where):
        found["code_says"] = _GONE
    if on_desktop.unseen:
        found["desktop_unseen"] = list(on_desktop.unseen)
    only_unseen = on_desktop.there is None and on_desktop.unseen
    last = desktop._desktop_seen(clients, repo_root)
    if last and (found["desktop"] == "registered" or only_unseen):
        found["desktop"] = f"connected {max(last)[2]}"
        found["desktop_server"] = desktop.desktop_server(lambda: clients, repo_root)
    return found


def _in_a_word(found, seen):
    """The word `state` has for a `Found`, and what there is to say about it."""
    entry = found.outdated or found.entry
    if found.outdated:
        return "out of date", entry.says
    if seen.state == "no-windows":
        return "can't be asked", _CANNOT_ASK
    if found.there is None:
        return "unknown", "" if found.unseen else entry.says
    if not found.there:
        return "not installed", ""
    if entry.whose == UNREADABLE:
        return "can't be read", entry.says
    if entry.whose == OTHER:
        return "another install", entry.says
    return ("registered" if entry.right else "not registered"), ""


@dataclass(frozen=True)
class Described:
    """One Claude on Windows in the words a person reads, in the status, the doctor and the app.

    Attributes:
        mark: "ok", "bad" (ours, and wrong), "choice" (fine as it is) or "unsure".
        text: Its state. It can hold ``[``, which rich takes for markup.
        fix: What to do about it as a whole sentence with the command, or an empty text.
        unseen: A sentence for each of Claude Desktop's folders that wasn't looked into.
    """

    mark: str
    text: str
    fix: str = ""
    unseen: tuple[str, ...] = ()


def described(windows, part, ago, *, env=None) -> Described | None:
    """What a person reads about one Claude on Windows.

    Args:
        windows: What `state` returned.
        part: "code" or "desktop".
        ago: Callable from an ISO time to words such as "2 h ago", or to None.
        env: As for `later`.

    Returns:
        A `Described`, or None for a Claude that isn't installed.
    """
    word, says = windows.get(part) or "unknown", windows.get(f"{part}_says", "")
    name = CODE if part == "code" else DESKTOP
    unseen = tuple(f"{one}." for one in windows.get("desktop_unseen", ()) if part == "desktop")
    if word == "not installed":
        return None
    if word.startswith("connected "):
        when = ago(word.removeprefix("connected "))
        text = f"connected {when}" if when else "connected"
        if windows.get("desktop_server") == desktop.UNKNOWN_SERVER:
            text += desktop.UNSURE_WHICH
        return Described("ok", text, unseen=unseen)
    if word == "registered":
        never = ", never connected" if part == "desktop" else ""
        return Described("ok", f"{word}{never}", unseen=unseen)
    if word == "not registered":
        how = later(*(() if part == "code" else ("--desktop",)), env=env)
        if says:
            leave = path_shim.person_command("update", env=env)
            fix = (
                f"To connect {name} again, {how} (if you don't want that, run {leave} there "
                "once, and this red mark goes away)"
            )
            return Described("bad", f"{word}: {says}", fix, unseen)
        fix = f"To use the graph from {name} too, {how}"
        return Described("choice", f"{word} (optional)", fix, unseen)
    if word == "out of date":
        how = propose_line(env=env)
        if part == "code":
            how = _in_linux(path_shim.person_command("update", env=env))
        fix = f"{name} has an old {NAME} entry. To repair it, {how}"
        if windows.get("code_by_hand") and part == "code":
            fix = (
                f"{name} has an old {NAME} entry, and I can't change this Claude Code myself. To "
                f"see the two lines that repair it, {later(env=env)}"
            )
        return Described("bad", f"{word}: it runs {says}", fix, unseen)
    if word == "another install":
        text = f"{word}: {says}"
        if says.endswith(_ANOTHER_PROGRAM):
            text = f"another program has the name {NAME}"
        return Described("choice", text, unseen=unseen)
    # A reason that has the word already, as "<file> can't be read", is enough.
    text = says if says.endswith(word) else ": ".join(filter(None, (word, says)))
    return Described("unsure", text, unseen=unseen)
