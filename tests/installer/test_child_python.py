"""Child Pythons never import from the folder the user happens to be in.

`python -c` and `python -m` put the current folder first on sys.path, so a `fastmcp.py` or
an `installer/` there would run as the user. `-P` turns that off. These tests run the real
commands from a folder full of look-alikes.
"""

import ast
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from installer import mcp_env, runner
from installer.engine import bundle
from installer.runner import RunResult
from installer.tui import flows

REPO = Path(__file__).resolve().parents[2]
# csv is what importlib.metadata imports; the rest are what the commands name.
LOOKALIKES = ("csv.py", "fastmcp.py", "installer/__init__.py", "pip.py", "venv.py")


@pytest.fixture
def hostile_folder(tmp_path, monkeypatch):
    """The current folder, full of look-alikes; each leaves its name in `ran` when imported."""
    folder, ran = tmp_path / "download", tmp_path / "ran"
    for name in LOOKALIKES:
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"open({str(ran)!r}, 'a').write({name!r} + ' ')\n")
    monkeypatch.chdir(folder)
    return SimpleNamespace(ran=lambda: ran.read_text().split() if ran.exists() else [])


@pytest.fixture
def clone(tmp_path):
    """A clone whose two environments are this Python, with nothing to install."""
    root = tmp_path / "clone"
    for env_dir in (mcp_env.MCP_ENV_DIR, mcp_env.LEGACY_ENV_DIR):
        python = root / env_dir / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.symlink_to(flows.DEFAULT_COMMAND[0])
    (root / "mcp").mkdir()
    (root / "mcp" / "requirements.txt").write_text("")
    return root


def test_the_apps_child_command(hostile_folder):
    done = subprocess.run([*flows.DEFAULT_COMMAND, "--help"], capture_output=True, text=True)
    assert hostile_folder.ran() == []
    assert done.returncode == 0 and "usage: embeddington" in done.stdout


def test_the_server_dependency_checks(hostile_folder, clone):
    mcp_env.mcp_deps_installed(runner.run, clone)
    mcp_env.legacy_mcp_deps(runner.run, clone)
    assert hostile_folder.ran() == []


def test_setting_up_the_server_environment(hostile_folder, clone):
    python = mcp_env.mcp_python(clone)
    python.unlink()  # so the environment is really created, then pip really runs in it
    assert mcp_env.ensure_mcp_env(runner.run, clone) == "created"
    assert hostile_folder.ran() == []
    assert python.exists()


def test_the_debug_bundles_version_lookup(hostile_folder, clone):
    def run(cmd, **kwargs):
        """The clone's own Python for real; nothing else on this machine."""
        ours = str(cmd[0]).startswith(str(clone))
        return runner.run(cmd, **kwargs) if ours else RunResult(1, "", "")

    bundle._versions(SimpleNamespace(repo_root=clone, run=run))
    assert hostile_folder.ran() == []


def _unsafe_launches(source):
    """Line numbers of `[<python>, ..., "-c" or "-m", ...]` literals with no -P or -I first."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.List | ast.Tuple):
            continue
        words = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
        at = next((i for i, word in enumerate(words) if word in ("-c", "-m")), 0)
        # A program named outright ("sh", "git") isn't Python; ours is always a variable.
        if at and words[0] is None and not {"-P", "-I"} & set(words[:at]):
            lines.append(node.lineno)
    return sorted(lines)


def test_every_python_launch_in_the_source_is_safe():
    assert _unsafe_launches('run([python, "-m", "pip"])\nX = (exe, "-c", "x")') == [1, 2]
    assert _unsafe_launches('run([python, "-P", "-m", "pip"])\nrun(["sh", "-c", "x"])') == []
    found = {
        f"{path.relative_to(REPO)}:{line}"
        for package in ("installer", "consumer")
        for path in (REPO / package).rglob("*.py")
        for line in _unsafe_launches(path.read_text(encoding="utf-8"))
    }
    assert found == set()
