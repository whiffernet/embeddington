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

In our own sentence about a folder that wasn't looked at (`windows_side.NOT_ON_A_DRIVE`) all of the
path goes, as a network folder can have a drive letter too.

Where a name can have spaces, what follows it on the line can go with it.

Not hidden: an account name shorter than `MIN_NAME` letters on its own, a full name, the
computer's name, a company's name in a log line, a network folder under a drive letter in any
other sentence, and a network path that begins with ``//``, which could be a comment or a path
with a doubled slash. Outside quotes, what follows a comma or a semicolon in the last folder's
name stays. A server whose name is one letter isn't told from a regular expression.
"""

import os
import re
from pathlib import Path
from typing import NamedTuple

from installer.windows_side import NOT_ON_A_DRIVE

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

# Where a path can begin after a letter: `\n` in JSON is a line end.
_LINE = r"(?<=\\[nrt])"
# Our own sentence about a folder that wasn't looked at. A log can have wrapped the line between any
# two of its words.
_NOT_LOOKED_AT = re.compile(
    "".join(rf"(?: ?\r?\n[ \t]{{0,40}}| ){re.escape(word)}" for word in NOT_ON_A_DRIVE.split())
)
# Where the path in front of it can begin: a drive, or two separators.
_BEGINS = re.compile(
    rf"(?:\b|{_LINE})[a-zA-Z]:[/\\]"
    rf"""|(?:(?<![^\s"'(=])|{_LINE})(?P<twice>\\{{2,8}}(?!\\)|//)(?:\?\\+)?"""
)
# What no path has after its beginning: these characters, and a blank before two separators.
_NOT_IN_A_PATH = (*':*?"<>|\r\n', *(blank + twice for blank in " \t" for twice in (r"\\", "//")))

# A network path begins with its separator twice. The separator is one backslash, and two or more
# where the path is inside JSON.
_TWICE = r"(?<!\\)(?P<s>\\{1,8})(?P=s)(?!\\)(?:[?.](?P=s)UNC(?P=s))?"
_SEP = r"(?:(?P=s)(?!\\)|/)"
_WSL = r"wsl(?:\.localhost|\$)(?![\w.-])"
_PART = r"""[^/\\"\[\]:;|=,+*?<>\r\n]"""
_GOES_ON = r"\s(?:isn't|can't|doesn't|wasn't|didn't)\b"
_NETWORK = re.compile(
    # After a letter it is an escape like `\\n`, and after a drive a path with doubled backslashes.
    rf"""(?P<quote>["'])?(?<!\b[a-z]:)(?:(?<!\w)|{_LINE}){_TWICE}"""
    # A server of one letter would be the `\\d` of a regular expression.
    rf"(?!{_WSL})[\w$-][\w.$-]+(?:@\w+)*{_SEP}"
    # In quotes it ends with them, and else where a sentence goes on or at punctuation. Before
    # another separator, a folder can have all that Windows allows.
    rf"(?(quote)[^\r\n]*?(?=\\{{0,8}}(?P=quote)(?!\w)|{_GOES_ON})"
    rf"""|(?:[^/\\:*?"<>|\r\n]+{_SEP})*(?:{_PART}+?(?={_GOES_ON}|(?!{_PART})))?)""",
    re.IGNORECASE,
)
_WSL_HOME = re.compile(
    rf"(?P<lead>{_TWICE}{_WSL}{_SEP}[^/\\\r\n]+{_SEP})"
    rf"(?:(?P<home>home{_SEP})[^\s/\\\"'`:,;<>()]+|(?P<mnt>mnt{_SEP}[a-z]{_SEP}Users{_SEP}){_PART}+)",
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


def _without_folders_not_looked_at(text):
    """``text`` with `NETWORK` for all of the path in front of each `_NOT_LOOKED_AT`.

    It goes from the sentence back to where the path begins, and reads nothing twice. So a path of
    any length goes as a whole, and the time grows only with the length of the text.
    """
    out, done = [], 0
    for words in _NOT_LOOKED_AT.finditer(text):
        before, done = text[done : words.start()], words.end()
        last = max(before.rfind(stop) for stop in _NOT_IN_A_PATH) + 1
        # The `:` of a drive and the `?` of `\\?` are such characters too, a little behind it.
        for begin in _BEGINS.finditer(before, max(0, last - 10)):
            if begin.end() > last:
                before = before[: begin.start()] + (begin["twice"] or "") + NETWORK
                break
        out += (before, words[0])
    return "".join([*out, text[done:]])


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
    text = _without_folders_not_looked_at(text)
    text = _NETWORK.sub(lambda hit: (hit["quote"] or "") + hit["s"] * 2 + NETWORK, text)
    text = _WSL_HOME.sub(lambda hit: hit["lead"] + (hit["home"] or hit["mnt"]) + USER, text)
    text = _OUR_WORDS.sub(_without_account, text)
    text = _WINDOWS_HOME.sub(lambda hit: hit.group("lead") + USER, text)
    text = _ANY_HOME.sub(lambda hit: hit.group("lead") + USER, text)
    for name in who.names:
        text = re.sub(rf"(?<![^\W_]){re.escape(name)}(?![^\W_])", USER, text, flags=re.I)
    return text
