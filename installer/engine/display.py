"""Make untrusted text safe to show a person on a terminal.

Text from a pending file, a ``--why`` or the errors journal can come from an unattended
run, from Claude Code, or from a hand edit. On the approval screen it must not be able to
move the cursor, clear or fake lines, retitle the terminal, or restyle itself through Rich
markup. Every engine line a person reads goes through `say`, or through `escaped` where
Rich renders markup. JSON output is left raw: JSON escaping already makes it safe for the
programs that read it.
"""

import unicodedata

from rich.markup import escape

LINE_BREAK = " ⏎ "
# The width a background run prints at. Nobody watches it, and a value that is broken over two
# lines can't be masked. No terminal is this wide, so `installer.ui` knows it by that.
UNBROKEN = 1000
# How long a line of dashes is there.
RULE = 80
# Control (Cc), format (Cf: bidi overrides, zero-width marks) and lone surrogates (Cs).
_DROPPED = frozenset({"Cc", "Cf", "Cs"})
# What str.splitlines() treats as a line boundary.
_BREAKS = frozenset("\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")


def clean(value):
    """Return ``value`` as one line of printable text.

    Line breaks become a visible ``⏎``, a tab becomes a space, and every other control,
    format or surrogate character is removed: C0, DEL, C1 (so ESC and CSI sequences lose
    their lead byte), bidi overrides and zero-width marks.

    Args:
        value: Anything; it is passed through ``str`` first.

    Returns:
        The cleaned string.
    """
    text = str(value).replace("\r\n", "\n")
    out = []
    for ch in text:
        if ch in _BREAKS:
            out.append(LINE_BREAK)
        elif ch == "\t":
            out.append(" ")
        elif unicodedata.category(ch) not in _DROPPED:
            out.append(ch)
    return "".join(out)


def escaped(value):
    """`clean` the text, then escape it for a Rich console that renders markup.

    Args:
        value: Anything; it is passed through ``str`` first.

    Returns:
        Text that Rich prints literally, ``[bold]`` included.
    """
    return escape(clean(value))


def copyable(command):
    """Return ``command`` when a screen can show it exactly as it is, else None.

    A person copies a command from the screen and runs it. One that `clean` has to change (a
    folder's name can hold a line break) would be another command there, so none is offered.

    Args:
        command: The command, or None.

    Returns:
        The same command, or None.
    """
    return command if command and clean(command) == command else None


def one_line(value, *, limit):
    """Normalize free text for storage: one line, no control characters, capped.

    Runs of whitespace (newlines included) become one space, control and format
    characters are removed, and text longer than ``limit`` is cut to ``limit`` characters
    ending in ``…``.

    Args:
        value: Anything; it is passed through ``str`` first.
        limit: The most characters to keep.

    Returns:
        The normalized string.
    """
    kept = "".join(
        " " if ch.isspace() else ch
        for ch in str(value)
        if ch.isspace() or unicodedata.category(ch) not in _DROPPED
    )
    text = " ".join(kept.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def say(console, text):
    """Print one `clean` line: no markup, no highlighting, no emoji codes, no wrapping.

    Args:
        console: A Rich console.
        text: The text to show.
    """
    console.print(clean(text), markup=False, highlight=False, emoji=False, soft_wrap=True)
