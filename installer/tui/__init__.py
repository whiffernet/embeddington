"""Terminal front end for the installer: front-end chooser and Textual probe.

This module must not import textual at import time, so that
``choose_front_end`` and ``textual_available`` work when Textual is absent.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

FrontEnd = Literal["tui", "plain", "status"]

_MIN_TEXTUAL = (8, 2)


def textual_available() -> bool:
    """Report whether Textual is importable and at least version 8.2.

    Returns:
        True when ``import textual`` works and its version is >= 8.2.
    """
    try:
        from importlib.metadata import version

        import textual  # noqa: F401

        parts = []
        for piece in version("textual").split(".")[:2]:
            digits = "".join(ch for ch in piece if ch.isdigit())
            parts.append(int(digits or 0))
        return tuple(parts) >= _MIN_TEXTUAL
    except Exception:
        return False


def choose_front_end(
    *,
    plain_flag: bool,
    env: Mapping[str, str],
    stdin_tty: bool,
    stdout_tty: bool,
    textual_ok: bool,
) -> FrontEnd:
    """Pick which front end to run for this terminal.

    Args:
        plain_flag: True when the user asked for the plain wizard.
        env: Environment mapping (``TERM``, ``EMBEDDINGTON_PLAIN``).
        stdin_tty: Whether stdin is a terminal.
        stdout_tty: Whether stdout is a terminal.
        textual_ok: Whether a usable Textual is installed.

    Returns:
        ``"status"`` without a terminal on both sides; ``"plain"`` for the
        plain flag, an empty or ``dumb`` TERM, ``EMBEDDINGTON_PLAIN=1`` or no
        Textual; otherwise ``"tui"``.
    """
    if not (stdin_tty and stdout_tty):
        return "status"
    term = env.get("TERM", "")
    if plain_flag or term in ("", "dumb") or env.get("EMBEDDINGTON_PLAIN") == "1" or not textual_ok:
        return "plain"
    return "tui"
