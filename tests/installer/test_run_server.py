"""mcp/run-server, the launcher the in-clone .mcp.json starts the server through.

Each test runs the real script as a subprocess against a tmp clone layout whose
interpreters are stub shell scripts that report which one ran and with what arguments.
"""

import shutil
import subprocess
import sys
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


def _stub(path, label, *, packages=True):
    """A stand-in python; without ``packages`` it can't find the server's (`-c` fails)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    probe = "" if packages else 'case "$*" in *" -c "*) exit 1;; esac\n'
    path.write_text(f'#!/bin/sh\n{probe}printf "%s\\n" "{label}" "$@"\n')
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


def test_a_half_built_mcp_venv_gives_way_to_a_working_legacy_one(tmp_path):
    """Its python runs, but the server's packages never went in: it can't start the server."""
    root = _clone(tmp_path / "clone", mcp_venv=True, venv=True)
    _stub(root / ".mcp-venv" / "bin" / "python", ".mcp-venv", packages=False)
    res = _launch(root, "--flag", cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == [".venv", str(root / "mcp" / "server.py"), "--flag"]


def test_a_half_built_mcp_venv_alone_is_named_with_its_fix(tmp_path):
    root = _clone(tmp_path / "clone", mcp_venv=True, venv=True)
    for env in (".mcp-venv", ".venv"):  # .venv is the installer's own: no server packages
        _stub(root / env / "bin" / "python", env, packages=False)
    res = _launch(root, cwd=root)
    assert res.returncode == 1 and res.stdout == ""
    (line,) = res.stderr.splitlines()
    assert f"{root}/.mcp-venv" in line and "embeddington-setup --repair" in line


def test_the_package_check_never_reads_what_the_client_sends(tmp_path):
    """Standard input carries the client's MCP messages: the check must leave them alone."""
    root = _clone(tmp_path / "clone", mcp_venv=True)
    python = root / ".mcp-venv" / "bin" / "python"
    python.write_text("#!/bin/sh\ncat\n")  # the check and the server both read all they can
    res = subprocess.run(
        [str(root / "mcp" / "run-server")],
        input="hello",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.stdout == "hello"


def test_a_real_python_without_the_servers_packages_is_not_picked(tmp_path):
    root = _clone(tmp_path / "clone")
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(root / ".mcp-venv")], check=True
    )
    res = _launch(root, cwd=tmp_path)
    assert res.returncode == 1 and "--repair" in res.stderr
    # A folder of that name where the client started it doesn't count as the package.
    (tmp_path / "fastmcp").mkdir()
    (tmp_path / "fastmcp" / "__init__.py").write_text("")
    assert _launch(root, cwd=tmp_path).returncode == 1
