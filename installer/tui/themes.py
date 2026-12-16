"""The app's five themes. They change colours only: every theme has the same layout.

The names are the engine's (``settings.THEMES``, re-exported by the bridge as
``THEME_NAMES``), so a theme picked here is one ``ui.theme`` accepts. The colours are the
Global Constraints' palette table.
"""

from __future__ import annotations

from textual.theme import Theme

from installer.tui.bridge import THEME_NAMES

DEFAULT_THEME = "lane-oil"

# name: (primary, secondary, accent, foreground, background, surface, panel, success,
#        warning, error)
_PALETTES = {
    "lane-oil": (
        "#2bb6c4", "#e8873a", "#f2c14e", "#e6edf3", "#0f1720",
        "#16212c", "#1d2b38", "#4cc38a", "#f2c14e", "#ef5d5d",
    ),
    "synthwave": (
        "#ff2a6d", "#05d9e8", "#f9c80e", "#f5e9ff", "#1a0b2e",
        "#241040", "#2e1452", "#3df5a7", "#f9c80e", "#ff3864",
    ),
    "pastel-pop": (
        "#ff6fae", "#8b7cf6", "#7dd3fc", "#ece9f5", "#1c1b22",
        "#24232c", "#2d2b37", "#34d399", "#fbbf24", "#f87171",
    ),
    "phosphor": (
        "#33ff66", "#1fbf4a", "#b6ff9e", "#8cff9e", "#050d05",
        "#081408", "#0c1c0c", "#33ff66", "#e5ff4d", "#ff5c5c",
    ),
    "high-contrast": (
        "#ffff00", "#00ffff", "#ffffff", "#ffffff", "#000000",
        "#000000", "#111111", "#00ff00", "#ffff00", "#ff4040",
    ),
}  # fmt: skip
_FIELDS = (
    "primary",
    "secondary",
    "accent",
    "foreground",
    "background",
    "surface",
    "panel",
    "success",
    "warning",
    "error",
)

THEMES: dict[str, Theme] = {
    name: Theme(name=name, dark=True, **dict(zip(_FIELDS, _PALETTES[name], strict=True)))
    for name in THEME_NAMES
}
