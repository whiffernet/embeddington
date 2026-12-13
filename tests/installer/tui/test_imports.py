"""The app reaches the engine through one door: an AST scan of installer/tui's imports.

Rules (ruling R2):

(a) No module under installer/tui imports ``subprocess``, ``installer.runner``,
    ``installer.cli``, ``installer.engine.appliers`` or ``installer.engine.release_changes``.
(b) Only ``bridge.py`` and ``flows.py`` import ``installer.*`` modules outside
    ``installer.tui``; every other module gets engine names re-exported from the bridge.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TUI = ROOT / "installer" / "tui"
BANNED = (
    "subprocess",
    "installer.runner",
    "installer.cli",
    "installer.engine.appliers",
    "installer.engine.release_changes",
)
DOORS = ("bridge.py", "flows.py")


def _package_of(path: Path) -> list[str]:
    """The package a file belongs to: ``installer/tui/control/home.py`` -> installer.tui.control.

    A package's ``__init__.py`` belongs to that package, so both cases drop the last part.
    """
    return list(path.relative_to(ROOT).with_suffix("").parts)[:-1]


def imported_names(source: str, path: Path) -> list[str]:
    """Every module name a source file imports, relative imports resolved.

    ``from a.b import c`` yields ``a.b.c`` (``c`` may be a module), so a banned module is
    caught whichever way it is spelled.
    """
    names = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = _package_of(path)
                base = base[: len(base) - (node.level - 1)]
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            names.extend(f"{module}.{alias.name}" for alias in node.names)
    return names


def _matches(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith(prefix + ".")


def violations(source: str, path: Path) -> list[str]:
    """The rule breaks in one file, as readable strings."""
    found = []
    door = path.name in DOORS and path.parent == TUI
    for name in imported_names(source, path):
        if any(_matches(name, banned) for banned in BANNED):
            found.append(f"{path.name}: imports {name} (banned in installer/tui)")
        elif not door and _matches(name, "installer") and not _matches(name, "installer.tui"):
            found.append(f"{path.name}: imports {name} (only bridge.py and flows.py may)")
    return found


def test_tui_imports_only_through_bridge():
    files = sorted(TUI.rglob("*.py"))
    assert len(files) >= 6, files  # the scan really ran over the app
    broken = [v for f in files for v in violations(f.read_text(), f)]
    assert broken == []


def test_the_scan_catches_each_kind_of_break():
    screen = TUI / "control" / "home.py"
    source = "\n".join(
        [
            "import subprocess",
            "from installer.engine import display",
            "from installer import cli",
            "from ...engine import appliers",
            "from .. import bridge",
            "from installer.tui.bridge import one_line",
        ]
    )
    assert violations(source, screen) == [
        "home.py: imports subprocess (banned in installer/tui)",
        "home.py: imports installer.engine.display (only bridge.py and flows.py may)",
        "home.py: imports installer.cli (banned in installer/tui)",
        "home.py: imports installer.engine.appliers (banned in installer/tui)",
    ]


def test_the_doors_may_import_the_engine_but_never_the_banned_modules():
    bridge = TUI / "bridge.py"
    assert violations("from installer.engine import pending", bridge) == []
    assert violations("from installer.engine import release_changes", bridge) == [
        "bridge.py: imports installer.engine.release_changes (banned in installer/tui)"
    ]
    assert violations("import subprocess", TUI / "flows.py") == [
        "flows.py: imports subprocess (banned in installer/tui)"
    ]
