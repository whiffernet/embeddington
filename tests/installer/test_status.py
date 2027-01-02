"""collect_status: the contract `embeddington status --json` prints. Read-only, tmp_path only."""

import fcntl
import io
import json
import os
import stat
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from rich.console import Console

from installer import background, claude_step, mcp_clients, mcp_env, status
from installer.claude_step import Registration
from installer.engine import edits_change, history
from installer.engine.code_news import HALFWAY
from installer.runner import RunResult
from tests.installer.conftest import FakeRun
from tests.installer.test_cli import ALL_GOOD, Recorder, make_deps

ALL = frozenset({"qdrant", "arango", "embed"})
UP = replace(ALL_GOOD, services=ALL, services_known=True, stores_read=True)
KEYS = {"schema", "install_path", "version", "stack", "updates", "claude", "fix", "notices", "run"}


def claude_on_path(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    exe = bin_dir / "claude"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return str(bin_dir)


def collect(tmp_path, *, rec=None, path="", overrides=None, platform="linux", repo_root=None):
    deps = make_deps(rec or Recorder(state=UP))
    deps.update(overrides or {})
    env = {"PATH": path, "EMBEDDINGTON_HOME": str(tmp_path / "state")}
    run = FakeRun([RunResult(0, "v1.2.3\n", "")])
    return status.collect_status(
        deps, run=run, repo_root=repo_root or tmp_path, env=env, home=tmp_path, platform=platform
    )


def test_all_keys_present_and_json_serializable(tmp_path):
    got = collect(tmp_path)
    assert set(got) == KEYS
    assert got["schema"] == status.STATUS_SCHEMA == 1
    assert set(got["stack"]) == {
        "docker",
        "qdrant",
        "arango",
        "embed",
        "stores_populated",
        "network_open",
    }
    assert set(got["updates"]) == {"last", "tier", "days", "schedule"}
    assert set(got["claude"]) == {
        "code",
        "code_connected",
        "code_settings",
        "desktop",
        "mcp_python",
        "mcp_python_ok",
        "last_connected",
    }
    assert got["install_path"] == str(tmp_path)
    assert got["version"] == "v1.2.3"
    assert got["claude"]["desktop"] == "unsupported"
    json.dumps(got)


def test_healthy_stack_has_nothing_to_fix(tmp_path):
    got = collect(tmp_path)
    assert got["stack"] == {
        "docker": "running",
        "qdrant": "running",
        "arango": "running",
        "embed": "running",
        "stores_populated": True,
        "network_open": False,
    }
    assert got["fix"] == [] and got["notices"] == []


def _stuck(tmp_path, count, waiting=None, why=None):
    record = {"at": "2020-01-01T00:00:00Z", "pull": "failed"}
    own_edits = {"own_edits": lambda: (count, waiting, why)}
    return collect(tmp_path, rec=Recorder(state=UP, update_record=record), overrides=own_edits)


@pytest.mark.parametrize(
    ("waiting", "todo"),
    [
        ("edits-aside-0a1b2c", ("approve edits-aside-0a1b2c, then: ", "embeddington update")),
        (None, ("run: ", "embeddington propose edits-aside")),
    ],
)
def test_edits_that_keep_new_code_out(tmp_path, waiting, todo):
    got = _stuck(tmp_path, 3, waiting)
    assert got["updates"]["code_stuck"] == "edits"
    (line,) = [line for line in got["fix"] if "new code" in line]
    assert line.startswith("Your own edits in 3 files keep new code out. To set them aside, run: ")
    assert todo[0] in line and line.endswith(todo[1])
    assert status.code_line(got) == line


def test_the_line_about_edits_is_found_however_it_is_worded(monkeypatch):
    monkeypatch.setattr(edits_change, "OWN_EDITS", "Edits of yours in ")
    line = edits_change.keep_out(3)
    assert line.startswith("Edits of yours in 3 files")
    assert status.code_line({"fix": ["Something else", line]}) == line


@pytest.mark.parametrize(
    ("why", "todo"),
    [
        ("This clone isn't on a branch.", "To see why, run: embeddington news"),
        (None, "To try again, run: embeddington update"),
    ],
    ids=["something else", "offline, or since the edits were set aside"],
)
def test_new_code_that_did_not_come_for_another_reason(tmp_path, why, todo):
    got = _stuck(tmp_path, 0, why=why)
    assert got["updates"]["code_stuck"] == "other"
    line = f"The last update couldn't bring new code. {todo}"
    assert line in got["fix"]
    assert status.code_line(got) == line


def test_an_update_that_stopped_halfway(tmp_path):
    record = {"at": "2020-01-01T00:00:00Z", "pull": "failed"}
    asked = {"own_edits": lambda: (0, None, None), "halfway_line": lambda: HALFWAY}
    got = collect(tmp_path, rec=Recorder(state=UP, update_record=record), overrides=asked)
    line = HALFWAY
    assert got["updates"]["code_stuck"] == "other"
    assert line in got["fix"] and status.code_line(got) == line


@pytest.mark.parametrize("pull", ["ok", "failed"])
def test_a_file_that_a_stopped_update_may_have_cut_off(tmp_path, pull):
    """While the code is stuck, the line about that comes first."""
    record = {"at": "2020-01-01T00:00:00Z", "pull": pull}
    said = "An update stopped halfway. The new code is here, but 1 file differs from it"
    asked = {"own_edits": lambda: (0, None, None), "unsure_line": lambda: said}
    got = collect(tmp_path, rec=Recorder(state=UP, update_record=record), overrides=asked)
    assert set(got) == KEYS
    assert (said in got["fix"]) == (pull == "ok") == (status.code_line(got) == said)


@pytest.mark.parametrize("pull", ["ok", None])
def test_code_that_is_not_stuck_is_not_in_the_document(tmp_path, pull):
    record = {"at": "2020-01-01T00:00:00Z", **({"pull": pull} if pull else {})}
    asked = {"own_edits": lambda: pytest.fail("asked git about the clone")}
    got = collect(tmp_path, rec=Recorder(state=UP, update_record=record), overrides=asked)
    assert "code_stuck" not in got["updates"]
    assert not any("new code" in line for line in got["fix"])
    assert status.code_line(got) is None


@pytest.mark.parametrize("doc", [None, {}, {"fix": None}, {"fix": [3, "Something else"]}])
def test_a_document_without_a_line_about_the_code(doc):
    assert status.code_line(doc) is None


def test_unreachable_docker_reports_unknown_not_down(tmp_path):
    rec = Recorder(
        state=replace(UP, containers_running=False, embed_running=False, docker_reachable=False)
    )
    got = collect(tmp_path, rec=rec)
    assert got["stack"]["docker"] == "not answering"
    assert got["stack"]["qdrant"] == got["stack"]["arango"] == got["stack"]["embed"] == "unknown"
    assert got["stack"]["stores_populated"] is None
    assert any("Start Docker" in line for line in got["fix"])


def test_failed_compose_ps_is_unknown_not_down(tmp_path):
    rec = Recorder(state=replace(UP, services=frozenset(), services_known=False))
    got = collect(tmp_path, rec=rec)
    assert got["stack"]["qdrant"] == got["stack"]["arango"] == got["stack"]["embed"] == "unknown"


def test_only_arango_down_does_not_blame_qdrant(tmp_path):
    rec = Recorder(
        state=replace(UP, services=frozenset({"qdrant", "embed"}), containers_running=False)
    )
    got = collect(tmp_path, rec=rec)
    assert got["stack"]["qdrant"] == "running"
    assert got["stack"]["arango"] == "down"
    assert got["stack"]["embed"] == "running"
    assert got["stack"]["stores_populated"] is None  # the stack isn't fully up
    assert any("embeddington start" in line for line in got["fix"])


def test_stopped_stack_points_at_start(tmp_path):
    rec = Recorder(
        state=replace(
            UP,
            services=frozenset(),
            containers_running=False,
            embed_running=False,
            stores_read=False,
        )
    )
    got = collect(tmp_path, rec=rec)
    assert got["stack"]["qdrant"] == got["stack"]["embed"] == "down"
    assert any("embeddington start" in line for line in got["fix"])
    assert not any("graph looks empty" in line for line in got["fix"])


def test_running_stack_with_empty_stores_says_false(tmp_path):
    got = collect(tmp_path, rec=Recorder(state=replace(UP, stores_populated=False)))
    assert got["stack"]["stores_populated"] is False
    assert any("graph looks empty" in line for line in got["fix"])


def test_running_stack_with_unreadable_stores_says_none(tmp_path):
    got = collect(
        tmp_path, rec=Recorder(state=replace(UP, stores_populated=False, stores_read=False))
    )
    assert got["stack"]["stores_populated"] is None
    assert not any("graph looks empty" in line for line in got["fix"])


def test_updates_section_and_schedule(tmp_path):
    rec = Recorder(state=UP, update_record={"at": "2020-01-01T00:00:00Z", "version": "v1"})
    got = collect(
        tmp_path,
        rec=rec,
        overrides={"cron_present": lambda: True, "cron_time": lambda: "07:30"},
    )
    assert got["updates"]["last"] == "2020-01-01T00:00:00Z"
    assert got["updates"]["tier"] == "very-stale"
    assert got["updates"]["schedule"] == "cron 07:30"
    assert any("embeddington update" in line for line in got["fix"])
    assert collect(tmp_path)["updates"]["schedule"] is None


def test_claude_not_installed_when_no_binary_on_path(tmp_path):
    called = []
    got = collect(tmp_path, overrides={"registration": lambda: called.append(1)})
    assert got["claude"]["code"] == "not installed"
    assert got["claude"]["mcp_python_ok"] is None
    assert called == []


@pytest.mark.parametrize("platform, there", [("wsl2", False), ("linux", True)])
def test_a_claude_of_windows_is_not_one_inside_wsl2(tmp_path, monkeypatch, platform, there):
    monkeypatch.setattr(status.shutil, "which", lambda _name, path=None: "/mnt/c/npm/claude")
    code = collect(tmp_path, platform=platform)["claude"]["code"]
    assert (code != "not installed") is there


def test_claude_installed_but_not_registered(tmp_path):
    got = collect(tmp_path, path=claude_on_path(tmp_path))
    assert got["claude"]["code"] == "not registered"
    assert got["claude"]["mcp_python_ok"] is None


def test_registered_with_this_clones_interpreter_is_ok(tmp_path):
    python = mcp_env.mcp_python(tmp_path)
    python.parent.mkdir(parents=True)
    python.write_text("")
    got = collect(
        tmp_path,
        path=claude_on_path(tmp_path),
        overrides={"registration": lambda: Registration(str(python), "server.py", None)},
    )
    assert got["claude"]["code"] == "registered"
    assert got["claude"]["mcp_python"] == str(python)
    assert got["claude"]["mcp_python_ok"] is True


def test_registered_interpreter_that_is_gone_or_elsewhere_is_not_ok(tmp_path):
    other = tmp_path / "other-python"
    other.write_text("")
    for wired in (str(tmp_path / "gone"), str(other)):
        got = collect(
            tmp_path,
            path=claude_on_path(tmp_path),
            overrides={"registration": lambda wired=wired: Registration(wired, "", None)},
        )
        assert got["claude"]["mcp_python_ok"] is False
        assert any("different or missing Python" in line for line in got["fix"])


def _registered(tmp_path, connected=None, **kw):
    python = mcp_env.mcp_python(tmp_path)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("")
    entry = Registration(str(python), "server.py", connected)
    overrides = {"registration": lambda: entry}
    return collect(tmp_path, path=claude_on_path(tmp_path), overrides=overrides, **kw)


def test_not_registered_says_how_to_add_it(tmp_path):
    got = collect(tmp_path, path=claude_on_path(tmp_path))
    advice = [line for line in got["fix"] if "Claude Code" in line]
    assert len(advice) == 1 and "embeddington-setup --repair" in advice[0]
    # No Claude Code, or already registered: nothing to say.
    assert not any("Claude Code" in line for line in collect(tmp_path)["fix"])
    assert not any("Claude Code" in line for line in _registered(tmp_path)["fix"])


def test_registered_but_failing_points_at_the_check(tmp_path):
    got = _registered(tmp_path, connected=False)
    assert got["claude"]["code"] == "registered" and got["claude"]["code_connected"] is False
    assert any("can't start" in line and "embeddington check" in line for line in got["fix"])
    assert _registered(tmp_path, connected=True)["claude"]["code_connected"] is True


def test_status_names_the_settings_file_it_asked_about(tmp_path):
    """Claude Code reads its settings from the home folder it was started with, so an answer
    for another home folder has to say so in full."""
    env = {}
    own = claude_step.settings_file(env, tmp_path, account_home=tmp_path)
    assert own == "~/.claude.json"
    other = claude_step.settings_file(env, tmp_path / "other", account_home=tmp_path)
    assert other == str(tmp_path / "other" / ".claude.json")
    env = {"CLAUDE_CONFIG_DIR": "/srv/claude"}
    assert claude_step.settings_file(env, tmp_path, account_home=tmp_path) == (
        "/srv/claude/.claude.json"
    )
    # With a `.config.json` in its config folder, Claude Code uses that one.
    for folder, env, home in (
        (tmp_path / ".claude", {}, "~/.claude"),
        (tmp_path / "conf", {"CLAUDE_CONFIG_DIR": str(tmp_path / "conf")}, tmp_path / "conf"),
    ):
        folder.mkdir()
        (folder / ".config.json").write_text("{}")
        got = claude_step.settings_file(env, tmp_path, account_home=tmp_path)
        assert got == f"{home}/.config.json"
    (tmp_path / ".claude" / ".config.json").unlink()
    # Tests run with a home of their own, so the status names it in full.
    assert _registered(tmp_path)["claude"]["code_settings"] == str(tmp_path / ".claude.json")


@pytest.mark.parametrize(
    "connected, says",
    [
        (True, "registered in ~/.claude.json, connected"),
        (False, "registered in ~/.claude.json, but it can't connect"),
        (None, "registered in ~/.claude.json"),
    ],
)
def test_render_says_where_it_is_registered_and_where_to_look(tmp_path, connected, says):
    got = _registered(tmp_path, connected=connected)
    got["claude"]["code_settings"] = "~/.claude.json"
    out = io.StringIO()
    status.render_status(Console(file=out, force_terminal=False, width=200), got)
    lines = [line.strip() for line in out.getvalue().splitlines()]
    row = next(line for line in lines if line.startswith("Claude Code:"))
    assert row.endswith(says)
    look = lines[lines.index(row) + 1]
    assert "/mcp" in look and "embeddington-local" in look


def test_last_connected_is_the_newest_client(tmp_path):
    env = {"EMBEDDINGTON_HOME": str(tmp_path / "state")}
    for name, stamp in (("a", "2026-01-01T00:00:00+00:00"), ("b", "2026-03-01T00:00:00+00:00")):
        path = mcp_clients.clients_path(env=env, home=tmp_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(path.read_text()) if path.exists() else {}
        data[name] = {"last_seen": stamp, "version": None}
        path.write_text(json.dumps(data))
    assert collect(tmp_path)["claude"]["last_connected"] == "2026-03-01T00:00:00+00:00"


def _record(tmp_path, servers=None, *, client="claude-ai", stamp="2026-12-04T17:35:00+00:00"):
    """Put one client on record, answered by `servers`; None is what an older server writes."""
    path = mcp_clients.clients_path(env={"EMBEDDINGTON_HOME": str(tmp_path / "state")})
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"last_seen": stamp, "version": "1"}
    if servers is not None:
        entry["servers"] = {str(server): stamp for server in servers}
    path.write_text(json.dumps({client: entry}))
    return stamp


@pytest.mark.parametrize("client", ["claude-ai", "claude-code"])
def test_last_connected_leaves_out_what_only_another_install_answered(tmp_path, client):
    """On Linux too: the one line there that another clone's connection changes."""
    stamp = _record(tmp_path, [tmp_path], client=client)
    assert collect(tmp_path)["claude"]["last_connected"] == stamp
    _record(tmp_path, None, client=client)
    assert collect(tmp_path)["claude"]["last_connected"] == stamp, "one that names no server counts"
    _record(tmp_path, ["/clones/elsewhere"], client=client)
    assert collect(tmp_path)["claude"]["last_connected"] is None


@pytest.mark.parametrize(
    "servers, server, words",
    [
        (["."], "this install", "connected 25 min ago"),
        (None, "unknown", "connected 25 min ago, but I can't tell to which embeddington"),
        (["/clones/elsewhere"], None, "not wired (optional)"),
    ],
    ids=["this install", "unknown", "another install"],
)
def test_desktop_says_which_install_it_connected_to(tmp_path, servers, server, words):
    (tmp_path / "Library/Application Support/Claude").mkdir(parents=True)  # Desktop has run
    _record(tmp_path, servers and [tmp_path / name for name in servers])
    got = collect(tmp_path, platform="darwin")
    assert got["claude"].get("desktop_server") == server
    assert ("desktop_server" in got["claude"]) is got["claude"]["desktop"].startswith("connected")
    assert got["schema"] == 1

    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    status.render_status(out, got, now=NOW)
    [line] = [x.strip() for x in out.file.getvalue().splitlines() if "Claude Desktop:" in x]
    assert line.split(" ", 3)[3] == words


def test_no_clients_means_none(tmp_path):
    assert collect(tmp_path)["claude"]["last_connected"] is None


def test_render_status_prints_without_markup_errors(tmp_path):
    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    status.render_status(out, collect(tmp_path))
    text = out.file.getvalue()
    assert "v1.2.3" in text and "Stack" in text


def test_desktop_reads_the_config_and_the_client_record_on_macos(tmp_path):
    from installer import desktop

    config = tmp_path / "Library/Application Support/Claude/claude_desktop_config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"mcpServers": {"embeddington-local": {}}}))
    assert collect(tmp_path, platform="darwin")["claude"]["desktop"] == "wired, never connected"

    env = {"EMBEDDINGTON_HOME": str(tmp_path / "state")}
    path = mcp_clients.clients_path(env=env, home=tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = "2026-12-04T12:00:00+00:00"
    path.write_text(json.dumps({desktop.DESKTOP_CLIENT_NAMES[0]: {"last_seen": stamp}}))
    got = collect(tmp_path, platform="darwin")
    assert got["claude"]["desktop"] == f"connected {stamp}"

    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    status.render_status(out, got)
    assert "Claude Desktop: " in out.file.getvalue()


@pytest.mark.parametrize("there", [True, False], ids=["another clone", "a folder that is gone"])
def test_a_desktop_entry_for_another_folder_leads_to_the_offer(tmp_path, there):
    from installer import desktop

    other = tmp_path / "other"
    if there:
        (other / "mcp").mkdir(parents=True)
        (other / "mcp" / "server.py").write_text("")
    config = tmp_path / desktop.CONFIG_RELPATH
    config.parent.mkdir(parents=True)
    servers = {"embeddington-local": desktop.desktop_entry(other)}
    config.write_text(json.dumps({"mcpServers": servers}))
    got = collect(tmp_path, platform="darwin")
    assert got["claude"]["desktop"] == "not wired"
    assert any("embeddington-setup --desktop" in line for line in got["fix"])


def test_render_status_leaves_desktop_out_where_it_does_not_exist(tmp_path):
    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    status.render_status(out, collect(tmp_path))
    assert "Claude Desktop" not in out.file.getvalue()


def test_an_installed_but_unwired_desktop_gets_a_fix_line(tmp_path):
    (tmp_path / "Library/Application Support/Claude").mkdir(parents=True)  # Desktop has run
    got = collect(tmp_path, platform="darwin")
    assert got["claude"]["desktop"] == "not wired"
    assert any("embeddington-setup --desktop" in line for line in got["fix"])


def test_no_desktop_fix_line_off_macos_or_when_not_installed(tmp_path):
    assert not any("--desktop" in line for line in collect(tmp_path)["fix"])
    got = collect(tmp_path, platform="darwin")  # no app, no config dir: not installed
    if got["claude"]["desktop"] == "not installed":  # a Mac running this has /Applications
        assert not any("--desktop" in line for line in got["fix"])


NOW = datetime(2026, 12, 4, 18, 0, 0, tzinfo=timezone.utc)


def _ago(**delta):
    return (NOW - timedelta(**delta)).isoformat()


@pytest.mark.parametrize(
    "ago, words",
    [
        (timedelta(seconds=0), "just now"),
        (timedelta(seconds=59), "just now"),
        (timedelta(seconds=60), "1 min ago"),
        (timedelta(minutes=25), "25 min ago"),
        (timedelta(minutes=59, seconds=59), "59 min ago"),
        (timedelta(hours=1), "1 h ago"),
        (timedelta(hours=23, minutes=59), "23 h ago"),
        (timedelta(hours=24), "yesterday"),
        (timedelta(hours=47, minutes=59), "yesterday"),
        (timedelta(hours=48), "2 days ago"),
        (timedelta(days=9), "9 days ago"),
        (timedelta(seconds=-30), "just now"),  # a clock a little ahead is not "in the future"
    ],
)
def test_relative_time_boundaries(ago, words):
    assert status.relative_time(_ago(seconds=ago.total_seconds()), now=NOW) == words


def test_relative_time_reads_zulu_and_naive_stamps_and_gives_up_gracefully():
    assert status.relative_time("2026-12-04T17:35:00Z", now=NOW) == "25 min ago"
    assert status.relative_time("2026-12-04T17:35:00", now=NOW) == "25 min ago"  # taken as UTC
    assert status.relative_time("not a time", now=NOW) is None
    assert status.relative_time(None, now=NOW) is None


def test_human_status_says_when_in_friendly_words_but_json_keeps_the_iso(tmp_path):
    from installer import desktop

    env = {"EMBEDDINGTON_HOME": str(tmp_path / "state")}
    (tmp_path / "Library/Application Support/Claude").mkdir(parents=True)
    path = mcp_clients.clients_path(env=env, home=tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = _ago(minutes=25)
    entry = {"last_seen": stamp, "servers": {str(tmp_path): stamp}}
    path.write_text(json.dumps({desktop.DESKTOP_CLIENT_NAMES[0]: entry}))
    rec = Recorder(state=UP)
    rec.update_record = {"at": _ago(hours=3), "mode": "update"}
    got = collect(tmp_path, rec=rec, platform="darwin")

    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    status.render_status(out, got, now=NOW)
    text = out.file.getvalue()
    assert "Claude Desktop: ✓ connected 25 min ago\n" in text
    assert "Last client connection: 25 min ago" in text
    assert "last ran 3 h ago" in text
    assert "2026-12-04T" not in text and "0d ago" not in text

    assert got["claude"]["desktop"] == f"connected {stamp}"
    assert got["claude"]["last_connected"] == stamp
    assert got["updates"]["last"] == _ago(hours=3)
    assert got["schema"] == 1 and set(got) == KEYS


def test_status_label_shows_installed_time(tmp_path):
    assert status.SCHEDULE_LABEL == "{name} {time}"
    on = {"cron_present": lambda: True}
    got = collect(tmp_path, overrides={**on, "cron_time": lambda: "21:05"})
    assert got["updates"]["schedule"] == "cron 21:05"
    # a line whose time we can't read still reads as scheduled, without inventing a time
    assert (
        collect(tmp_path, overrides={**on, "cron_time": lambda: None})["updates"]["schedule"]
        == "cron (time unknown)"
    )


@pytest.mark.parametrize(
    "name, time, label",
    [
        ("launchd", "06:00", "launchd 06:00"),
        ("launchd", None, "launchd (time unknown)"),
        ("cron", "06:00", "cron 06:00"),
    ],
)
def test_status_label_names_the_scheduler(tmp_path, name, time, label):
    overrides = {
        "cron_present": lambda: True,
        "cron_time": lambda: time,
        "scheduler": lambda: name,
    }
    assert collect(tmp_path, overrides=overrides)["updates"]["schedule"] == label


def test_status_label_is_none_when_the_scheduler_finds_nothing(tmp_path):
    """One read decides: a crontab that answered a moment ago doesn't name a scheduler."""
    overrides = {"cron_present": lambda: True, "scheduler": lambda: None}
    assert collect(tmp_path, overrides=overrides)["updates"]["schedule"] is None


# --- releases (issue 179) ------------------------------------------------------------------


def _release_state(tmp_path, **held):
    from consumer.releases import state as state_mod

    state_dir = tmp_path / "state"
    state_mod.save(
        state_dir,
        state_mod.ReleaseState(
            held={
                name: state_mod.HeldRelease(name, mode, "c0ffee", last)
                for name, (mode, last) in held.items()
            }
        ),
    )
    (state_dir / "newest_release").write_text("brazil\n")
    return state_dir


def _backup(state_dir, name):
    folder = state_dir / "releases" / "backups" / name
    folder.mkdir(parents=True)
    (folder / "backup.json").write_text('{"created": "2026-11-01T00:00:00+00:00"}')
    return folder


def test_a_single_release_install_with_nothing_kept_has_no_releases_key(tmp_path):
    assert "releases" not in collect(tmp_path)


def test_status_lists_the_held_releases_the_default_and_the_newest(tmp_path):
    _release_state(
        tmp_path,
        brazil=("follow-current", {"outcome": "updated"}),
        australia=("pinned", {"outcome": "up-to-date"}),
    )
    got = collect(tmp_path)
    assert got["schema"] == 1
    releases = got["releases"]
    assert (releases["held"], releases["default"], releases["newest"]) == (
        ["australia", "brazil"],
        "current",
        "brazil",
    )
    assert releases["repeated_failures"] == [] and releases["kept"] == []
    json.dumps(got)


def test_status_says_when_a_release_failed_the_same_way_runs_in_a_row(tmp_path):
    """R90: ``code`` is the EMB code (as ``releases list`` says it); the class is error_class."""
    failing = {
        "outcome": "failed",
        "error_code": "URLError",
        "error_module": "urllib.error",
        "repeats": 3,
    }
    # A store client's own ConnectionError is not a failed download: the module decides.
    store_down = {
        "outcome": "failed",
        "error_code": "ConnectionError",
        "error_module": "qdrant_client.http.exceptions",
        "repeats": 2,
    }
    once = {"outcome": "failed", "error_code": "FileNotFoundError"}
    _release_state(
        tmp_path,
        brazil=("follow-current", failing),
        canada=("pinned", store_down),
        zurich=("pinned", once),
    )
    got = collect(tmp_path)
    assert got["releases"]["repeated_failures"] == [
        {
            "release": "brazil",
            "code": "EMB-41",
            "error_class": "URLError",
            "message": None,
            "repeats": 3,
        },
        {
            "release": "canada",
            "code": "EMB-99",
            "error_class": "ConnectionError",
            "message": None,
            "repeats": 2,
        },
    ]
    assert any("brazil failed the same way 3 updates in a row" in line for line in got["fix"])
    out = Console(file=io.StringIO(), force_terminal=False, width=200)
    status.render_status(out, got)
    assert "brazil failed the same way 3 updates in a row" in out.file.getvalue()


def test_status_shows_the_backups_still_kept_even_after_an_undo(tmp_path):
    state_dir = tmp_path / "state"
    folder = _backup(state_dir, "migrate-20261101T000000Z")
    got = collect(tmp_path)
    (kept,) = got["releases"]["kept"]
    assert kept["path"] == str(folder) and kept["kind"] == "migrate backup"
    assert got["releases"]["held"] == [] and got["releases"]["install"] == "single-release"
    out = Console(file=io.StringIO(), force_terminal=False, width=200)
    status.render_status(out, got)
    assert "migrate-20261101T000000Z" in out.file.getvalue()
    assert "follows the single-release feed" in out.file.getvalue()


def test_a_release_state_holding_nothing_says_so(tmp_path):
    _release_state(tmp_path)
    got = collect(tmp_path)
    assert got["releases"]["install"] == "releases" and got["releases"]["held"] == []
    out = Console(file=io.StringIO(), force_terminal=False, width=200)
    status.render_status(out, got)
    assert "no release is held" in out.file.getvalue()


def test_a_damaged_release_state_is_reported_not_raised(tmp_path):
    path = tmp_path / "state" / "releases" / "state.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    got = collect(tmp_path)
    assert got["releases"]["held"] is None
    assert any("EMB-92" in line for line in got["fix"])


def test_status_shows_the_releases_an_interrupted_install_has_still_to_add(tmp_path):
    """R84: the run after it adds them; until then status names them."""
    from installer import pending_adds

    state_dir = _release_state(tmp_path, brazil=("follow-current", {"outcome": "added"}))
    pending_adds.write(state_dir, ["zurich"])
    got = collect(tmp_path)
    assert got["releases"]["pending_adds"] == ["zurich"]
    assert any(
        "zurich" in line and line.endswith("Run: embeddington update") for line in got["fix"]
    )
    out = Console(file=io.StringIO(), force_terminal=False, width=200)
    status.render_status(out, got)
    assert "Still to add: zurich" in out.file.getvalue()


def test_status_never_names_a_held_release_as_still_to_add(tmp_path):
    """NB2: a run that added a release but couldn't rewrite the record leaves its name there
    (only a note says so); status names only the ones not held."""
    from installer import pending_adds

    state_dir = _release_state(tmp_path, brazil=("follow-current", {"outcome": "added"}))
    pending_adds.write(state_dir, ["brazil", "zurich"])
    assert collect(tmp_path)["releases"]["pending_adds"] == ["zurich"]

    pending_adds.write(state_dir, ["brazil"])
    got = collect(tmp_path)
    assert got["releases"]["pending_adds"] == []
    assert not any("stopped before it added" in line for line in got["fix"])
    out = Console(file=io.StringIO(), force_terminal=False, width=200)
    status.render_status(out, got)
    assert "Still to add" not in out.file.getvalue()


def test_status_of_an_install_stopped_before_its_first_release_was_held(tmp_path):
    from installer import pending_adds

    pending_adds.write(tmp_path / "state", ["brazil"])
    got = collect(tmp_path)
    releases = got["releases"]
    assert (releases["install"], releases["held"], releases["pending_adds"]) == (
        "releases",
        [],
        ["brazil"],
    )
    assert any(line.endswith("Run: embeddington-setup") for line in got["fix"])


def test_status_reads_the_kept_backups_where_drop_keeps_them(tmp_path, monkeypatch):
    """R90: one source of truth for the backups folder."""
    from consumer.releases import drop

    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setattr(drop, "backups_dir", lambda _state_dir: elsewhere)
    (elsewhere / "migrate-20261101T000000Z").mkdir(parents=True)
    (elsewhere / "migrate-20261101T000000Z" / "backup.json").write_text(
        '{"created": "2026-11-01T00:00:00+00:00"}'
    )
    (kept,) = collect(tmp_path)["releases"]["kept"]
    assert kept["path"].startswith(str(elsewhere))


# ---- who can connect --------------------------------------------------------------------


def _old_install(tmp_path):
    """An install made before ports were local-only: its .env has no line about them."""
    env = tmp_path / "consumer" / ".env"
    env.parent.mkdir()
    env.write_text("ARANGO_ROOT_PASSWORD=CANARY\n")


def _shown(got):
    out = io.StringIO()
    status.render_status(Console(file=out, width=400, no_color=True), got)
    return out.getvalue()


@pytest.mark.parametrize(
    ("is_open", "said"),
    [
        (False, "Network:  only this computer can connect"),
        (True, "Network:  other computers can connect too"),
        (None, None),
    ],
)
def test_status_says_who_can_connect(tmp_path, is_open, said):
    got = collect(tmp_path, overrides={"network_open": lambda: is_open})
    assert got["stack"]["network_open"] is is_open
    assert (said in _shown(got)) if said else ("Network:" not in _shown(got))


def test_an_older_install_gets_the_notice_until_its_owner_chooses(tmp_path):
    _old_install(tmp_path)
    got = collect(tmp_path)
    assert [n["id"] for n in got["notices"]] == ["local-ports"]
    assert "settings set stack.network_access on" in got["notices"][0]["text"]
    assert got["notices"][0]["text"] in _shown(got)
    assert got["fix"] == []  # nothing is wrong

    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "state" / "settings.toml").write_text('[stack]\nnetwork_access = "off"\n')
    assert collect(tmp_path)["notices"] == []


def test_containers_still_open_are_a_thing_to_fix(tmp_path):
    _old_install(tmp_path)
    got = collect(tmp_path, overrides={"network_open": lambda: True})
    assert got["notices"] == []
    assert any("can still connect" in line for line in got["fix"])


@pytest.fixture
def last_run(tmp_path, monkeypatch):
    """Write what a background run leaves in the state folder; no process is made."""
    monkeypatch.setattr(background, "_REPO_ROOT", tmp_path / "clone")
    held = []

    def write(*, result=None, running=False):
        place = background.folder(tmp_path / "state")
        described = {"flow": "install", "started_at": "2026-12-05T12:00:00+00:00"}
        (place / "run.lock").write_text(json.dumps(described))
        steps = ("check", "docker", "stack", "graph")
        lines = [json.dumps({"step": s, "state": "start"}) for s in steps]
        (place / "progress.jsonl").write_text("\n".join(lines) + "\n")
        ended = datetime(2026, 12, 5, 12, 10, tzinfo=timezone.utc).timestamp()
        os.utime(place / "progress.jsonl", (ended, ended))  # where a stopped run got to
        if result is not None:
            (place / "result.json").write_text(json.dumps(result))
            os.utime(place / "result.json", (ended, ended))
        if running:
            fd = os.open(place / "run.lock", os.O_RDONLY)
            held.append(fd)
            fcntl.flock(fd, fcntl.LOCK_EX)

    yield write
    for fd in held:
        os.close(fd)


def rendered(tmp_path):
    out = Console(file=io.StringIO(), force_terminal=False, width=300)
    status.render_status(out, collect(tmp_path))
    return [line.strip() for line in out.file.getvalue().splitlines() if "Run:" in line]


def test_no_background_run_is_null_and_prints_nothing(tmp_path):
    assert collect(tmp_path)["run"] is None
    assert rendered(tmp_path) == []


def test_a_finished_run_is_in_the_document_without_its_own_status(tmp_path, last_run):
    result = {"schema": 1, "kind": "install-result", "ok": True, "status": {"run": "running"}}
    last_run(result=result)
    run = collect(tmp_path)["run"]
    finished_at = run.pop("finished_at")
    assert finished_at.endswith("+00:00")
    assert run == {
        "flow": "install",
        "state": "finished",
        "step": "graph",
        "number": 4,
        "of": 10,
        "started_at": "2026-12-05T12:00:00+00:00",
        "last_line": None,
        "log": str(tmp_path / "state" / "run.log"),
        "result": {"schema": 1, "kind": "install-result", "ok": True},
        "go_on_with": None,
    }


def test_a_run_that_is_going_gets_one_line(tmp_path, last_run):
    last_run(running=True)
    assert rendered(tmp_path) == [
        "Run:      an install is running in the background, step 4 of 10 (graph)"
    ]


@pytest.mark.parametrize(
    ("result", "how"),
    [
        (None, "stopped before it finished"),
        ({"kind": "install-result", "ok": False, "exit_code": 1}, "failed"),
        ({"kind": "install-result", "error": {"code": "EMB-73"}}, "failed"),
    ],
    ids=["stopped", "failed", "error-card"],
)
def test_a_run_that_did_not_go_well_gets_one_line(tmp_path, last_run, result, how):
    last_run(result=result)
    log = tmp_path / "state" / "run.log"
    assert rendered(tmp_path) == [f"Run:      ✗ the last background install {how}; see {log}"]


def test_a_stopped_run_says_how_to_go_on(tmp_path, last_run):
    last_run()
    go_on = collect(tmp_path)["run"]["go_on_with"]
    assert go_on.endswith("embeddington install")
    out = Console(file=io.StringIO(), force_terminal=False, width=40)
    status.render_status(out, collect(tmp_path))
    assert f"To go on, run: {go_on}\n" in out.file.getvalue()  # in one piece, to copy


@pytest.mark.parametrize("exit_code", [0, 3], ids=["done", "waiting"])
def test_a_run_that_went_well_prints_nothing(tmp_path, last_run, exit_code):
    last_run(result={"kind": "install-result", "ok": True, "exit_code": exit_code})
    assert rendered(tmp_path) == []


def ran(tmp_path, began, *, ok=True, seconds=60):
    """Add a history entry for a run that began at ``began`` (minutes after 12:00)."""
    started = datetime(2026, 12, 5, 12, tzinfo=timezone.utc) + timedelta(minutes=began)
    history.record(
        tmp_path / "state",
        flow="update",
        ok=ok,
        code=None,
        started=started,
        finished=started + timedelta(seconds=seconds),
        actor="nightly",
        points=None,
        entities=None,
    )


FAILED = {"kind": "install-result", "ok": False, "exit_code": 1}


@pytest.mark.parametrize("result", [FAILED, None], ids=["failed", "stopped"])
def test_a_good_run_later_ends_the_line(tmp_path, last_run, result):
    last_run(result=result)
    ran(tmp_path, 20)
    ran(tmp_path, 30, ok=False)
    assert rendered(tmp_path) == []
    assert collect(tmp_path)["run"]["state"] == ("finished" if result else "stopped")


@pytest.mark.parametrize("result", [FAILED, None], ids=["failed", "stopped"])
def test_a_good_run_before_it_leaves_the_line(tmp_path, last_run, result):
    last_run(result=result)
    ran(tmp_path, -20)
    ran(tmp_path, 20, ok=False)
    assert len(rendered(tmp_path)) == 1


@pytest.mark.parametrize("result", [FAILED, None], ids=["failed", "stopped"])
def test_a_failed_runs_own_entry_does_not_end_its_line(tmp_path, last_run, result):
    """Its update went well and a later step failed or was cut off; that entry began before
    the run's end, or before a stopped run's last step was written."""
    last_run(result=result)
    ran(tmp_path, 9, seconds=61)
    assert len(rendered(tmp_path)) == 1


@pytest.mark.parametrize(
    "line",
    [
        '{"ok": true}',
        '{"ok": true, "at": "soon", "seconds": 1}',
        '{"ok": true, "at": "2026-12-05T13:00:00", "seconds": 1}',
        '{"ok": true, "at": "2026-12-05T13:00:00+00:00"}',
        '{"ok": true, "at": "2026-12-05T13:00:00+00:00", "seconds": "long"}',
        '{"ok": true, "at": "2026-12-05T13:00:00+00:00", "seconds": 1e300}',
        "not json",
    ],
    ids=["no-time", "odd-time", "no-zone", "no-length", "odd-length", "huge-length", "not-json"],
)
def test_a_run_whose_time_cannot_be_read_leaves_the_line(tmp_path, last_run, line):
    last_run(result=FAILED)
    (tmp_path / "state" / "history.jsonl").write_text(line + "\n")
    assert len(rendered(tmp_path)) == 1


def test_a_stopped_run_whose_end_cannot_be_told_keeps_its_line(tmp_path, last_run):
    last_run()
    (tmp_path / "state" / "background" / "progress.jsonl").unlink()
    ran(tmp_path, 20)
    assert len(rendered(tmp_path)) == 1


# --- a release whose data is gone from the stores (#266) -----------------------------------


def _collect_emptied(tmp_path, gone, **state):
    _release_state(tmp_path, brazil=("follow-current", {}), zurich=("pinned", {}))
    held = replace(UP, release_install=True, releases_held=("brazil", "zurich"))
    return collect(tmp_path, rec=Recorder(state=replace(held, releases_emptied=gone, **state)))


def test_status_names_the_release_that_is_gone_and_what_brings_it_back(tmp_path):
    got = _collect_emptied(tmp_path, ("zurich",))
    assert got["releases"]["emptied"] == ["zurich"]
    assert got["stack"]["stores_populated"] is True  # the other one is there
    (line,) = [line for line in got["fix"] if "zurich" in line]
    assert "is gone from your stores" in line and line.endswith("Run: embeddington update")
    shown = _shown(got)
    assert "Graph:    populated, but the data of zurich is gone" in shown and line in shown


def test_status_says_one_thing_when_everything_is_gone(tmp_path):
    got = _collect_emptied(tmp_path, ("brazil", "zurich"), stores_populated=False)
    assert len(got["fix"]) == 1 and "brazil, zurich" in got["fix"][0]
    assert "Graph:    empty" in _shown(got)


def test_status_with_every_release_there_says_nothing_of_it(tmp_path):
    got = _collect_emptied(tmp_path, ())
    assert got["releases"]["emptied"] == [] and got["fix"] == []
    assert "Graph:    populated\n" in _shown(got)


@pytest.mark.parametrize("how", [{}, {"stores_read": False}])
def test_status_doesnt_call_a_release_gone_or_there_when_nobody_knows(tmp_path, how):
    got = _collect_emptied(tmp_path, None, **how)
    assert got["releases"]["emptied"] is None and got["fix"] == []
    if not how:
        assert "Graph:    populated (not every release could be checked)" in _shown(got)


def test_a_release_that_stays_gone_isnt_also_told_as_one_that_keeps_failing(tmp_path):
    last = {"outcome": "failed", "error_code": "ReleaseEmptied", "repeats": 3}
    last["error_module"] = "consumer.releases.errors"
    _release_state(tmp_path, brazil=("follow-current", last))
    held = replace(UP, release_install=True, releases_held=("brazil",))
    got = collect(tmp_path, rec=Recorder(state=replace(held, releases_emptied=("brazil",))))
    assert got["releases"]["repeated_failures"][0]["code"] == "EMB-44"
    assert len(got["fix"]) == 1


@pytest.mark.parametrize("state", ["not installed", "not wired"])
def test_claude_desktop_is_a_choice_and_never_a_fault(tmp_path, state):
    """`embeddington check` calls it optional, so status shows no red mark for it."""
    got = collect(tmp_path)
    got["claude"]["desktop"] = state
    out = Console(file=io.StringIO(), force_terminal=False, width=300)
    status.render_status(out, got)
    [line] = [x.strip() for x in out.file.getvalue().splitlines() if "Claude Desktop:" in x]
    assert line == f"Claude Desktop: – {state} (optional)"


@pytest.mark.parametrize("folder, ok", [("link", True), ("other", False)])
def test_a_linked_folder_is_still_this_clones_python(tmp_path, folder, ok):
    (tmp_path / "python3").write_text("")
    for name in ("clone", "other"):
        python = tmp_path / name / ".mcp-venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.symlink_to(tmp_path / "python3")  # a venv's python is a link to one program
    (tmp_path / "link").symlink_to(tmp_path / "clone")
    found = tmp_path / folder / ".mcp-venv" / "bin" / "python"
    got = collect(
        tmp_path,
        repo_root=tmp_path / "clone",
        path=claude_on_path(tmp_path),
        overrides={"registration": lambda: Registration(str(found), "server.py", None)},
    )
    assert got["claude"]["mcp_python_ok"] is ok


def test_another_program_in_our_environment_isnt_its_python(tmp_path):
    from installer import mcp_env

    own = mcp_env.mcp_python(tmp_path)
    assert mcp_env.is_own_python(own, tmp_path)  # also when it isn't there
    assert not mcp_env.is_own_python(own.with_name("pip"), tmp_path)
