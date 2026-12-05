"""The best-effort record of which MCP clients have connected to the server."""

import json
import os
import stat
from datetime import datetime, timedelta, timezone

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


# --- the record stays small (#164 F8) -------------------------------------------------


def test_the_record_keeps_at_most_twenty_clients_evicting_the_oldest(tmp_path):
    env = {"EMBEDDINGTON_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 4, tzinfo=timezone.utc)
    for i in range(25):
        mcp_clients.record_client(f"client-{i:02d}", "1", env=env, now=t0 + timedelta(minutes=i))
    got = mcp_clients.read_clients(env=env)
    assert len(got) == mcp_clients.MAX_CLIENTS == 20
    assert sorted(got) == [f"client-{i:02d}" for i in range(5, 25)], "the oldest five went"


def test_the_client_just_seen_is_kept_even_when_it_is_the_oldest_name(tmp_path):
    env = {"EMBEDDINGTON_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 4, tzinfo=timezone.utc)
    for i in range(20):
        mcp_clients.record_client(f"client-{i:02d}", "1", env=env, now=t0 + timedelta(minutes=i))
    mcp_clients.record_client("client-00", "2", env=env, now=t0 + timedelta(hours=1))
    mcp_clients.record_client("newcomer", "1", env=env, now=t0 + timedelta(hours=2))
    got = mcp_clients.read_clients(env=env)
    assert len(got) == 20
    assert "client-00" in got and "newcomer" in got and "client-01" not in got


def test_long_names_and_versions_are_cut_to_one_hundred_characters(tmp_path):
    env = {"EMBEDDINGTON_HOME": str(tmp_path)}
    mcp_clients.record_client("n" * 300, "v" * 300, env=env)
    ((name, entry),) = mcp_clients.read_clients(env=env).items()
    assert name == "n" * mcp_clients.MAX_NAME_LENGTH and mcp_clients.MAX_NAME_LENGTH == 100
    assert entry["version"] == "v" * 100


def test_an_oversized_file_is_trimmed_on_the_next_record(tmp_path):
    env = {"EMBEDDINGTON_HOME": str(tmp_path)}
    old = {f"c{i}": {"last_seen": f"2026-01-{i + 1:02d}T00:00:00+00:00"} for i in range(30)}
    old["unparseable"] = {"last_seen": "not a time"}
    (tmp_path / mcp_clients.CLIENTS_NAME).write_text(json.dumps(old))
    mcp_clients.record_client("fresh", "1", env=env)
    got = mcp_clients.read_clients(env=env)
    assert len(got) == 20
    assert "fresh" in got and "unparseable" not in got and "c29" in got and "c0" not in got
