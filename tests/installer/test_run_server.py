"""mcp/run-server, the launcher the in-clone .mcp.json starts the server through.

Each test runs the real script as a subprocess against a tmp clone layout whose
interpreters are stub shell scripts that report which one ran and with what arguments.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).resolve().parents[2] / "mcp" / "run-server"

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX sh")


def _clone(root, *, mcp_venv=False, venv=False):
    """A clone holding the launcher and, optionally, a stub in each environment."""
    (root / "mcp").mkdir(parents=True)
    shutil.copy2(LAUNCHER, root / "mcp" / "run-server")
    (root / "mcp" / "server.py").write_text("# never run: the stub interpreters stand in\n")
    for present, env in ((mcp_venv, ".mcp-venv"), (venv, ".venv")):
        if present:
            _stub(root / env / "bin" / "python", env)
    return root


def _stub(path, label):
    path.parent.mkdir(parents=True)
    path.write_text(f'#!/bin/sh\nprintf "%s\\n" "{label}" "$@"\n')
    path.chmod(0o755)


def _launch(root, *args, cwd):
    return subprocess.run(
        [str(root / "mcp" / "run-server"), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_the_launcher_is_tracked_executable():
    assert LAUNCHER.is_file()
    assert LAUNCHER.stat().st_mode & 0o111 == 0o111
    assert LAUNCHER.read_text().startswith("#!/bin/sh\n")


def test_prefers_the_servers_own_environment(tmp_path):
    root = _clone(tmp_path / "clone", mcp_venv=True, venv=True)
    res = _launch(root, "--flag", cwd=tmp_path)  # started from outside the clone
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == [".mcp-venv", str(root / "mcp" / "server.py"), "--flag"]


def test_falls_back_to_the_legacy_venv(tmp_path):
    """An install the previous release made has its server deps in .venv until the next
    update builds .mcp-venv; the in-clone server must keep starting meanwhile."""
    root = _clone(tmp_path / "clone", venv=True)
    res = _launch(root, cwd=root)
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == [".venv", str(root / "mcp" / "server.py")]


def test_an_mcp_venv_python_that_cannot_run_is_skipped(tmp_path):
    root = _clone(tmp_path / "clone", mcp_venv=True, venv=True)
    (root / ".mcp-venv" / "bin" / "python").chmod(0o644)
    res = _launch(root, cwd=root)
    assert res.stdout.splitlines()[0] == ".venv"


def test_fails_cleanly_with_neither_environment(tmp_path):
    root = _clone(tmp_path / "clone")
    res = _launch(root, cwd=root)
    assert res.returncode == 1
    assert res.stdout == ""
    lines = res.stderr.splitlines()
    assert len(lines) == 1 and "embeddington-setup" in lines[0]


def test_resolves_its_root_from_its_own_location_with_spaces(tmp_path):
    root = _clone(tmp_path / "My Clone", mcp_venv=True)
    res = subprocess.run(
        ["mcp/run-server"], cwd=root, capture_output=True, text=True, timeout=30
    )  # exactly how a project-scoped .mcp.json starts it: relative, from the clone
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == [".mcp-venv", str(root / "mcp" / "server.py")]
