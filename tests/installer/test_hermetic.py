"""Installer tests never resolve the real state dir (tests/installer/conftest.py)."""

import os
from pathlib import Path

from consumer import state_paths
from installer import cli, mcp_clients


def test_the_state_dir_is_tmp_path_unless_a_test_says_otherwise(tmp_path):
    """Code under test that resolves the state dir from the process environment lands in
    tmp_path, so a forgotten injection can't read or write the real one."""
    assert cli._state_dir() == tmp_path
    assert state_paths.resolve_state_dir(os.environ, Path.home()) == tmp_path
    assert mcp_clients.clients_path().parent == tmp_path
