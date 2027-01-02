"""embeddington's entry in Claude Code on Windows, seen and changed from inside WSL2.

Claude Code there starts the server through ``wsl.exe``. Its settings are read from their file,
because ``claude mcp get`` starts the server to answer, which takes up to half a minute. They
are changed only by its own ``claude.exe``.

Nothing here raises for a Windows that doesn't answer, and nothing prints.
"""

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from installer import mcp_env
from installer.desktop import DESKTOP_KEY as NAME
from installer.mcp_clients import is_gone, same_folder
from installer.runner import TimeoutExpired
from installer.windows_side import to_linux

OURS, OTHER, ABSENT, UNREADABLE = "ours", "other", "absent", "unreadable"

CHANGE_SECONDS = 120
_SETTINGS = ".claude.json"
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


def _settings(run, seen):
    """Claude Code's settings file: as Windows names it, and where Linux finds it, or None."""
    theirs = PureWindowsPath(seen.facts.claude_config or seen.facts.profile) / _SETTINGS
    return str(theirs), to_linux(run, str(theirs))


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
    theirs, path = _settings(run, seen)
    unreadable = Entry(UNREADABLE, False, f"{theirs} can't be read")
    if path is None:
        return unreadable
    try:
        servers = json.loads(path.read_text(encoding="utf-8-sig")).get("mcpServers")
        spec = None if servers is None else servers.get(NAME)
    except FileNotFoundError:
        # Without its folder, the drive may only be missing in Linux.
        return unreadable if is_gone(path.parent) else _NONE
    except (OSError, ValueError, AttributeError):  # the last one: JSON of another shape
        return unreadable
    return judge(spec, repo_root, seen.place, **where)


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
            run([str(program), *args], cwd=folder, errors="replace", **how)
        except (OSError, TimeoutExpired):
            return False
        return True

    return ask


def connect_code(run, seen, repo_root, *, replace=False, **where) -> str:
    """Make our entry in Claude Code on Windows the one that `words` gives.

    Whether it worked is read from the settings file: ``claude mcp add`` can exit with 0 and
    have added nothing. When that left no entry at all, it is tried once more.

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
    if not claude(_REMOVE):  # `mcp add` refuses a name that exists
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
