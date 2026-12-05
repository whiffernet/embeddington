"""Pins on the shipped .mcp.json — the config Claude Code auto-discovers.

The interpreter is the sharp edge (issue #85): a config that launches a different
`python3` off PATH starts a server that cannot import its dependencies. The file names
`mcp/run-server`, a launcher in the clone that picks the server's own `.mcp-venv`
interpreter, and the clone's older `.venv` while an install the previous release made
still has its dependencies there (tests/installer/test_run_server.py runs it).
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MCP_JSON = ROOT / ".mcp.json"


def _server():
    return json.loads(MCP_JSON.read_text())["mcpServers"]["embeddington"]


def test_command_is_the_in_clone_launcher():
    """Not a bare `python3` off PATH (the wrong interpreter on every machine), and not
    `.mcp-venv/bin/python` directly: an update run by the previous release pulls this file
    without building `.mcp-venv`, and the server must still start until the next one."""
    server = _server()
    assert server["command"] == "mcp/run-server"
    assert server["args"] == []
    launcher = ROOT / server["command"]
    assert launcher.is_file() and launcher.stat().st_mode & 0o111 == 0o111


def test_paths_stay_relative_to_the_project_root():
    """Relative resolves against the client's working directory, which for a
    project-scoped .mcp.json is the clone. Absolute paths would have to be generated
    into this committed file, dirtying the tree against `git pull --ff-only`."""
    assert not _server()["command"].startswith("/")


def test_no_variable_expansion_anywhere():
    """An UNSET variable is passed through literally, not as empty and not omitted
    (measured against the client). A literal `${ARANGO_ROOT_PASSWORD}` is non-empty, so
    it passes server.py's emptiness guard AND — because process env beats a .env file
    loaded with override=False — permanently shadows the password the wizard writes to
    mcp/.env. Expansion in this file is therefore banned outright."""
    assert "${" not in MCP_JSON.read_text()


def test_env_block_is_exactly_limited_mode():
    """Limited mode is the one thing this file sets. config.py's defaults already equal
    every other value, and any entry here wins over mcp/.env — so nothing else belongs."""
    assert _server()["env"] == {"EMBEDDINGTON_LIMITED_MODE": "1"}
