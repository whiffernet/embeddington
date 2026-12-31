"""The best-effort record of which MCP clients have connected to the server."""

import errno
import fcntl
import json
import multiprocessing
import os
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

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


# --- which install answered (#173) ----------------------------------------------------


LATER = NOW + timedelta(minutes=5)


def _entry(tmp_path):
    return mcp_clients.read_clients(env=_env(tmp_path))["claude-ai"]


def _connect(tmp_path, server, at):
    mcp_clients.record_client("claude-ai", "1", server=server, env=_env(tmp_path), now=at)


def test_two_servers_that_share_a_state_folder_each_keep_their_own_connection(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    _connect(tmp_path, str(one), NOW)
    _connect(tmp_path, str(two), LATER)
    entry = _entry(tmp_path)
    assert entry == {
        "last_seen": LATER.isoformat(),
        "version": "1",
        "servers": {str(one): NOW.isoformat(), str(two): LATER.isoformat()},
    }
    assert mcp_clients.seen_by(entry, one) == (NOW.isoformat(), True)
    assert mcp_clients.seen_by(entry, two) == (LATER.isoformat(), True)
    assert mcp_clients.seen_by(entry, tmp_path / "three") is None


def test_an_entry_keeps_at_most_five_servers_and_drops_the_least_recently_seen(tmp_path):
    for i in range(mcp_clients.MAX_SERVERS):
        _connect(tmp_path, f"/clones/{i}", NOW + timedelta(minutes=i))
    _connect(tmp_path, "/clones/0", NOW + timedelta(hours=1))  # seen again: no longer the oldest
    _connect(tmp_path, "/clones/new", NOW + timedelta(hours=2))
    assert mcp_clients.MAX_SERVERS == 5
    assert set(_entry(tmp_path)["servers"]) == {
        "/clones/0",
        "/clones/2",
        "/clones/3",
        "/clones/4",
        "/clones/new",
    }


def test_an_older_server_writes_the_entry_without_servers_and_the_next_one_goes_on(tmp_path):
    """The old module knows nothing of `servers`, so its write takes them away."""
    _connect(tmp_path, "/clones/new", NOW)
    mcp_clients.record_client("claude-ai", "1", env=_env(tmp_path), now=LATER)
    entry = _entry(tmp_path)
    assert entry == {"last_seen": LATER.isoformat(), "version": "1"}
    assert mcp_clients.seen_by(entry, "/clones/new") == (LATER.isoformat(), False)

    again = LATER + timedelta(minutes=1)
    _connect(tmp_path, "/clones/new", again)
    assert mcp_clients.seen_by(_entry(tmp_path), "/clones/new") == (again.isoformat(), True)


@pytest.mark.parametrize("servers", [None, [], ["/clones/one"], "/clones/one", 7, {}])
def test_servers_that_are_no_mapping_name_no_server(tmp_path, servers):
    entry = {"last_seen": NOW.isoformat(), "version": "1", "servers": servers}
    assert mcp_clients.seen_by(entry, "/clones/one") == (NOW.isoformat(), False)
    (tmp_path / "mcp_clients.json").write_text(json.dumps({"claude-ai": entry}))
    _connect(tmp_path, "/clones/one", LATER)
    assert _entry(tmp_path)["servers"] == {"/clones/one": LATER.isoformat()}


def test_a_symlink_to_the_clone_is_the_same_clone(tmp_path):
    clone, link = tmp_path / "clone", tmp_path / "link"
    clone.mkdir()
    link.symlink_to(clone)
    for recorded, asked in ((clone, link), (link, clone)):
        entry = {"last_seen": NOW.isoformat(), "servers": {str(recorded): NOW.isoformat()}}
        assert mcp_clients.seen_by(entry, asked) == (NOW.isoformat(), True)


def test_two_spellings_of_one_folder_are_one_clone(tmp_path, monkeypatch):
    """A Mac's disk takes ~/Embeddington and ~/embeddington for the same folder."""
    upper, lower = tmp_path / "Embeddington", tmp_path / "embeddington"
    monkeypatch.setattr(
        mcp_clients.os.path, "samefile", lambda a, b: str(a).lower() == str(b).lower()
    )
    assert mcp_clients.same_folder(upper, lower)
    assert not mcp_clients.same_folder(upper, tmp_path / "other")
    entry = {"last_seen": "x", "servers": {str(upper): NOW.isoformat()}}
    assert mcp_clients.seen_by(entry, lower) == (NOW.isoformat(), True)


def test_a_folder_that_is_gone_is_compared_as_it_is_written(tmp_path):
    here, gone = tmp_path / "here", tmp_path / "gone"
    here.mkdir()
    assert mcp_clients.same_folder(gone, f"{gone}/")
    assert not mcp_clients.same_folder(gone, here)
    assert not mcp_clients.same_folder(here, gone)


def test_a_moved_clones_old_connections_are_no_longer_its_own(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    _connect(tmp_path, str(old), NOW)
    old.rename(new)
    entry = _entry(tmp_path)
    assert mcp_clients.seen_by(entry, new) is None
    assert mcp_clients.seen_by(entry, old) == (NOW.isoformat(), True), "compared as it's written"


def test_a_folder_no_path_can_hold_is_only_another_server():
    entry = {"last_seen": NOW.isoformat(), "servers": {"/clones/\0": NOW.isoformat()}}
    assert mcp_clients.seen_by(entry, "/clones/one") is None


def test_an_entry_names_a_gone_folder_only_when_it_surely_is(tmp_path, monkeypatch):
    here = tmp_path / "here"
    here.mkdir()
    (tmp_path / "file").write_text("")

    def gone(*folders):
        return mcp_clients.names_a_gone_folder({"servers": {str(f): NOW for f in folders}})

    assert not gone(here)
    assert gone(tmp_path / "moved") and gone(here, tmp_path / "moved")
    assert gone(tmp_path / "file" / "clone")
    assert not mcp_clients.names_a_gone_folder({}), "it names none"
    assert not mcp_clients.names_a_gone_folder({"servers": ["/moved"]}), "it names none"

    def refuse(path, *args, **kwargs):
        raise PermissionError(13, "Operation not permitted", str(path))

    with monkeypatch.context() as patch:
        patch.setattr(mcp_clients.os, "stat", refuse)
        unsure = gone(here)
    assert not unsure, "a folder we may not look into can still be there"


ROUNDS = 200


def _record_each_round(root, server, start):
    """One of two servers: in every round both record at once, in that round's state folder."""
    mcp_clients.LOCK_WAIT = 30  # a busy machine may stop the other one while it has the lock
    for number in range(ROUNDS):
        env = {"EMBEDDINGTON_HOME": str(root / str(number))}
        start.wait(timeout=30)
        mcp_clients.record_client("claude-ai", "1", server=server, env=env)


def test_two_servers_that_start_at_the_same_moment_both_stay_in_the_record(tmp_path):
    """Claude Desktop starts all its servers together."""
    context = multiprocessing.get_context("spawn")
    start = context.Barrier(2)
    folders = ["/clones/one", "/clones/two"]
    servers = [
        context.Process(target=_record_each_round, args=(tmp_path, folder, start), daemon=True)
        for folder in folders
    ]
    for server in servers:
        server.start()
    for server in servers:
        server.join(timeout=60)
    assert [server.exitcode for server in servers] == [0, 0]
    entries = [
        mcp_clients.read_clients(env=_env(tmp_path / str(number)))["claude-ai"]
        for number in range(ROUNDS)
    ]
    lost = sum(sorted(entry["servers"]) != folders for entry in entries)
    assert lost == 0, f"a note was lost in {lost} of {ROUNDS} rounds"


def test_a_lock_that_someone_else_holds_only_delays_the_write(tmp_path):
    held = os.open(tmp_path, os.O_RDONLY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        begun = time.monotonic()
        mcp_clients.record_client("claude-ai", "1", server="/clones/one", env=_env(tmp_path))
        took = time.monotonic() - begun
    finally:
        os.close(held)
    assert mcp_clients.LOCK_WAIT <= took < 10
    assert "/clones/one" in mcp_clients.read_clients(env=_env(tmp_path))["claude-ai"]["servers"]
    assert os.listdir(tmp_path) == ["mcp_clients.json"], "the lock adds no file"


def test_the_lock_is_free_again_after_a_write(tmp_path):
    mcp_clients.record_client("claude-ai", "1", env=_env(tmp_path), now=NOW)
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def test_a_folder_that_cant_be_locked_is_still_written_to(tmp_path, monkeypatch):
    """Some network disks have no locks."""
    asked = []

    def no_locks(fd, how):
        asked.append(how)
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "flock", no_locks)
    mcp_clients.record_client("claude-ai", "1", env=_env(tmp_path), now=NOW)
    assert "claude-ai" in mcp_clients.read_clients(env=_env(tmp_path))
    assert asked == [fcntl.LOCK_EX | fcntl.LOCK_NB], "it isn't asked for again and again"


def test_the_record_is_written_where_python_has_no_fcntl(tmp_path):
    code = (
        "import sys; sys.modules['fcntl'] = None; from installer import mcp_clients; "
        "mcp_clients.record_client('claude-ai', '1')"
    )
    root = Path(mcp_clients.__file__).resolve().parents[1]
    env = {**os.environ, **_env(tmp_path)}
    subprocess.run([sys.executable, "-c", code], cwd=root, env=env, check=True, timeout=30)
    assert "claude-ai" in mcp_clients.read_clients(env=_env(tmp_path))
