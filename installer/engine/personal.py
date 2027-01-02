r"""Hide who a debug bundle came from: the home folder and the account name.

A bundle gets attached to public issues. Its secrets are masked in `installer.engine.bundle`;
this module takes out the person. The home folder becomes ``~``, so a path still says where
things are, and the account name becomes ``<user>`` wherever it stands as a word of its own.
Any other ``/Users/NAME`` or ``/home/NAME`` becomes ``/Users/<user>``, which also covers a
runtime's own view of the folder (``/host_mnt/Users/NAME``), someone else's home on the same
computer, and a path that was cut short in the middle of the name. In a folder of Windows the
whole name goes, with its spaces.

Another account is hidden only where our own words name it: as `windows_claude.Entry.says` writes
it (``Debian, user NAME, /home/...``) and in the ``-u NAME`` that wsl.exe gets. A network path
(``\\server\share\folder``) becomes ``\\<network folder>``. One into another WSL system
(``\\wsl.localhost\SYSTEM``) says where things are, so there only the home's name goes.

Where a name can have spaces, what follows it up to the next slash or punctuation can go with it.

Not hidden: an account name shorter than `MIN_NAME` letters on its own, a full name, the
computer's name, and a company's name in a log line.
"""

import os
import re
from pathlib import Path
from typing import NamedTuple

HOME = "~"
USER = "<user>"
NETWORK = "<network folder>"
MIN_NAME = 3
# Account names that point at nobody, and words the bundle can't be read without: hiding
# every "root" would hide Arango's own user.
NOT_PERSONAL = frozenset(
    "root admin administrator user ubuntu debian ec2-user runner node docker "
    "embeddington qdrant arango embed claude".split()
)
# The name starts with a letter or a digit, so `~/home/.local` is no one's home.
_ANY_HOME = re.compile(
    r"""(?P<lead>(?:/|(?<=:)\\{1,2})(?:Users|home)(?:/|\\{1,2}))(?!Shared\b)[^\W_][^\s/\\"'`:,;<>()]*"""
)

# A name in Windows can have spaces and apostrophes, so it goes on until the next slash, or until
# a character that no name there can have.
_WINDOWS_HOME = re.compile(
    r"""(?P<lead>(?:\b[a-z]:(?:/|\\{1,2})|/mnt/[a-z]/)Users(?:/|\\{1,2}))(?!Shared\b)"""
    r"""[^/\\"\[\]:;|=,+*?<>\r\n]+""",
    re.IGNORECASE,
)

# A network path begins with its separator twice. The separator is one backslash, and two or more
# where the path is inside JSON.
_TWICE = r"(?<!\\)(?P<s>\\+)(?P=s)(?!\\)(?:[?.](?P=s)UNC(?P=s))?"
_WSL = r"wsl(?:\.localhost|\$)(?P=s)"
_PART = r"""[^/\\"\[\]:;|=,+*?<>\r\n]"""
_NETWORK = re.compile(
    rf"{_TWICE}(?!{_WSL}|\.+(?P=s))[\w.$-]+(?P=s)(?!\\)(?:{_PART}+(?P=s)(?!\\))*{_PART}+?"
    # The last name ends where one of our sentences about the folder goes on.
    rf"(?=\s+(?:isn't|can't|doesn't|wasn't|didn't|and)\b|(?!{_PART})|\Z)",
    re.IGNORECASE,
)
_WSL_HOME = re.compile(
    rf"(?P<lead>{_TWICE}{_WSL}[^\\]+(?P=s))"
    rf"(?:(?P<home>home(?P=s))[^\s/\\\"'`:,;<>()]+|(?P<mnt>mnt(?P=s)[a-z](?P=s)Users(?P=s)){_PART}+)",
    re.IGNORECASE,
)
# "user" stands in many sentences, so only what follows in our own words counts.
_OUR_WORDS = re.compile(
    r"""(?P<lead>, user )(?P<name>[^\s,<]+)(?=, (?:[/~<]|another program))"""
    r"""|(?P<u>(?<![\w-])-u(?: |\\*",\s*\\*"))(?P<arg>[^\s,"\\<]+)(?=(?: |\\*",\s*\\*")--cd\b)"""
)


class Person(NamedTuple):
    """What identifies the person whose machine this is."""

    homes: tuple[str, ...]  # longest first
    names: tuple[str, ...]


def _read_account():
    """This process's account as ``(name, home)``; empty strings when it has no entry."""
    try:
        import pwd

        entry = pwd.getpwuid(os.getuid())
    except (ImportError, KeyError):  # a container can run as a uid with no account
        return "", ""
    return entry.pw_name, entry.pw_dir


_account = _read_account


def person(ctx):
    """Work out whose machine this is, from the context and the account itself.

    ``HOME`` can point somewhere other than the account's own home folder, so both count,
    and so does the path a symlinked home folder really is.

    Args:
        ctx: The EngineContext.

    Returns:
        A Person.
    """
    account, account_home = _account()
    homes = set()
    for home in (str(ctx.home), ctx.env.get("HOME", ""), account_home):
        if home:
            homes.update({home.rstrip("/"), os.path.realpath(home)})
    names = {account, ctx.env.get("USER", ""), ctx.env.get("LOGNAME", "")}
    names.update(Path(home).name for home in homes if Path(home).parent.name in ("Users", "home"))
    return Person(
        homes=tuple(sorted((h for h in homes if len(h) > 1), key=lambda h: (-len(h), h))),
        names=tuple(
            sorted(n for n in names if len(n) >= MIN_NAME and n.lower() not in NOT_PERSONAL)
        ),
    )


def _without_account(hit):
    """A match of `_OUR_WORDS` without the account, unless its name points at nobody."""
    name = hit["name"] or hit["arg"]
    return hit[0] if name.lower() in NOT_PERSONAL else (hit["lead"] or hit["u"]) + USER


def hide(text, who):
    """Replace the person's home folder and account name in ``text``, and network folders.

    Run it after the secrets are masked, never before: a password can hold the account
    name, and one that has been changed is no longer recognised.

    Args:
        text: Any text.
        who: The `Person` to hide.

    Returns:
        The text with ``~``, ``<user>`` and ``<network folder>`` in their place. Hiding twice
        changes nothing.
    """
    for home in who.homes:
        # Not in the middle of a longer path, nor at the start of a longer name.
        text = re.sub(rf"(?<![\w.~-]){re.escape(home)}(?![\w-]|\.\w)", HOME, text)
    text = _NETWORK.sub(lambda hit: hit["s"] * 2 + NETWORK, text)
    text = _WSL_HOME.sub(lambda hit: hit["lead"] + (hit["home"] or hit["mnt"]) + USER, text)
    text = _OUR_WORDS.sub(_without_account, text)
    text = _WINDOWS_HOME.sub(lambda hit: hit.group("lead") + USER, text)
    text = _ANY_HOME.sub(lambda hit: hit.group("lead") + USER, text)
    for name in who.names:
        text = re.sub(rf"(?<![^\W_]){re.escape(name)}(?![^\W_])", USER, text, flags=re.I)
    return text
