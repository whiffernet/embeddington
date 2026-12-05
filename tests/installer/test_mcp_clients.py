"""The best-effort record of which MCP clients have connected to the server."""

import os
import stat
from datetime import datetime, timezone

import pytest

from installer import mcp_clients

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def _env(tmp_path):
    return {"EMBEDDINGTON_HOME": str(tmp_path)}


def test_record_then_read_round_trips(tmp_path):
    mcp_clients.record_client("claude-ai", "1.2.3", env=_env(tmp_path), now=NOW)
    clients = mcp_clients.read_clients(env=_env(tmp_path))
    assert clients["claude-ai"]["version"] == "1.2.3"
    assert datetime.fromisoformat(clients["claude-ai"]["last_seen"]) == NOW
    assert mcp_clients.clients_path(env=_env(tmp_path)) == tmp_path / "mcp_clients.json"


def test_record_overwrites_same_client_keeps_others(tmp_path):
    env = _env(tmp_path)
    mcp_clients.record_client("claude-ai", "1", env=env, now=NOW)
    mcp_clients.record_client("claude-code", None, env=env, now=NOW)
    later = datetime(2026, 12, 5, tzinfo=timezone.utc)
    mcp_clients.record_client("claude-ai", "2", env=env, now=later)
    clients = mcp_clients.read_clients(env=env)
    assert set(clients) == {"claude-ai", "claude-code"}
    assert clients["claude-ai"]["version"] == "2"
    assert clients["claude-code"]["version"] is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unwritable_state_dir_never_raises(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        env = {"EMBEDDINGTON_HOME": str(locked / "state")}
        mcp_clients.record_client("claude-ai", "1", env=env, now=NOW)
        assert mcp_clients.read_clients(env=env) == {}
    finally:
        locked.chmod(stat.S_IRWXU)


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '{"a": "str"}'])
def test_corrupt_file_reads_as_empty(tmp_path, content):
    (tmp_path / "mcp_clients.json").write_text(content)
    assert mcp_clients.read_clients(env=_env(tmp_path)) == {}


def test_record_over_corrupt_file_recovers(tmp_path):
    (tmp_path / "mcp_clients.json").write_text("{not json")
    mcp_clients.record_client("claude-ai", "1", env=_env(tmp_path), now=NOW)
    assert "claude-ai" in mcp_clients.read_clients(env=_env(tmp_path))


def test_the_smoke_check_is_never_recorded(tmp_path):
    from installer import mcp_clients

    mcp_clients.record_client(mcp_clients.SMOKE_CLIENT_NAME, "0", env={}, home=tmp_path)
    assert not mcp_clients.clients_path(env={}, home=tmp_path).exists()
    assert mcp_clients.read_clients(env={}, home=tmp_path) == {}
