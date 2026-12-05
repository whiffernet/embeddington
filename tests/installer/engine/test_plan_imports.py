"""Plan mode runs on a bare machine with only rich: no heavy client library at import."""

import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BLOCKED = ("qdrant_client", "arango", "httpx", "zstandard")

PROLOGUE = textwrap.dedent(
    """
    import importlib.abc, sys

    class Blocker(importlib.abc.MetaPathFinder):
        def __init__(self, names):
            self.names = set(names)

        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] in self.names:
                raise ImportError(f"blocked: {name}")
            return None

    sys.meta_path.insert(0, Blocker(NAMES))
    """
)


def _run(body, names=BLOCKED):
    code = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r})\n"
        + PROLOGUE.replace("NAMES", repr(set(names)))
        + body
    )
    return subprocess.run(
        [sys.executable, "-I", "-c", code],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        cwd="/",
    )


def test_blocker_really_blocks():
    """RED proof: the blocker bites, so a pass below means something."""
    res = _run("import httpx", names=("httpx",))
    assert res.returncode != 0
    assert "blocked: httpx" in res.stderr


def test_blocker_bites_a_module_that_reaches_a_heavy_client():
    """installer.cli pulls in httpx at import, so plan mode must never import it."""
    res = _run("import installer.cli")
    assert res.returncode != 0
    assert "blocked: httpx" in res.stderr


def test_plan_imports_need_only_stdlib_and_rich():
    res = _run("import installer.engine.plan, installer.engine.paths")
    assert res.returncode == 0, res.stderr


def test_engine_main_imports_without_the_command_or_cli():
    res = _run(
        "import installer.engine.__main__ as m\n"
        "assert 'installer.command' not in sys.modules\n"
        "assert 'installer.cli' not in sys.modules\n"
        "assert 'installer.engine.verbs' not in sys.modules\n"
    )
    assert res.returncode == 0, res.stderr
