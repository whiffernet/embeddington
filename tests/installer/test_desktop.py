"""Claude Desktop wiring on macOS: the extension bundle, the config-file fallback, status.

Every test runs against tmp_path homes and a FakeRun. None opens Claude Desktop, runs
osascript, or reads or writes a real Claude config or the real state dir (an autouse
fixture points EMBEDDINGTON_HOME at tmp_path).
"""

import io
import json
import os
import stat
import threading
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from rich.console import Console

from installer import claude_step, desktop, mcp_clients, mcp_env
from installer.runner import RunResult
from tests.installer.conftest import FakeRun

T0 = datetime(2026, 12, 4, 12, 0, 0, 500000, tzinfo=timezone.utc)
CONFIG_REL = Path("Library/Application Support/Claude/claude_desktop_config.json")
# Canary values standing in for credentials; they must never reach any output.
CANARY = "hunter2-never-print-me"
CANARY_2 = "sentinel-token-never-print-me"
SMOKE_OK = RunResult(0, json.dumps({"tools": list(claude_step.EXPECTED_TOOLS)}), "")


@pytest.fixture(autouse=True)
def _state_dir_in_tmp(tmp_path, monkeypatch):
    """The bundle is written under the state dir; never let a test reach the real one."""
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))


def default_state_dir(monkeypatch, home):
    """Resolve the state dir to its default under `home` (no override in the env)."""
    monkeypatch.delenv("EMBEDDINGTON_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HOME", str(home))


def console():
    return Console(file=io.StringIO(), force_terminal=False, width=200)


def desktop_name():
    return desktop.DESKTOP_CLIENT_NAMES[0]


def seen(name, at, *roots):
    """A client record entry, truncated to the second exactly as record_client writes it.

    `roots` are the clones whose servers answered; with none it is the entry an older
    server writes, which names no server.
    """
    stamp = at.replace(microsecond=0).isoformat()
    entry = {"last_seen": stamp, "version": "1"}
    if roots:
        entry["servers"] = {str(root): stamp for root in roots}
    return {name: entry}


def mac_home(tmp_path, config=None):
    """A home where Claude Desktop has run once (its config dir exists)."""
    home = tmp_path / "home"
    (home / CONFIG_REL).parent.mkdir(parents=True)
    if config is not None:
        (home / CONFIG_REL).write_text(config)
    return home


def clone(tmp_path):
    return tmp_path / "clone"


class Mac(FakeRun):
    """A FakeRun that answers by command, so tests need not script the call order.

    The smoke check passes, `git describe` reports a release, and everything else
    succeeds unless `refuse(cmd)` says otherwise.
    """

    def __init__(self, *, refuse=lambda cmd: False, smoke=SMOKE_OK):
        super().__init__()
        self.refuse = refuse
        self.smoke = smoke

    def __call__(self, cmd, **kwargs):
        super().__call__(cmd, **kwargs)
        cmd = [str(part) for part in cmd]
        if self.refuse(cmd):
            return RunResult(1, "", "refused")
        if any(part.endswith("mcp_smoke.py") for part in cmd):
            return self.smoke
        if "describe" in cmd:
            return RunResult(0, "v0.14.10\n", "")
        return RunResult(0, "", "")

    def ran(self, program):
        return [c["cmd"] for c in self.calls if c["cmd"][0] == program]


def refuse_bundle(cmd):
    """`open <bundle>` fails (an organization that blocks extensions); `open -a` works."""
    return cmd[0] == "open" and cmd[1] != "-a"


class Terminal:
    """A scripted keyboard plus a fake clock for the connection wait.

    Prompts asked on the main thread get `answers` in order (running out is a test
    failure: the flow asked something unexpected). The Enter-to-skip read happens on the
    flow's background thread; it returns once fake time reaches `enter_at`. Time moves only
    through `sleep`, so nothing waits for real.
    """

    def __init__(self, answers=(), *, enter_at=0.0):
        self.answers = list(answers)
        self.enter_at = enter_at
        self.clock = 0.0
        self.pressed = threading.Event()
        if enter_at <= 0:
            self.pressed.set()

    def input(self):
        if threading.current_thread() is not threading.main_thread():
            self.pressed.wait(timeout=10)  # a safety net only; the clock opens it
            return ""
        return self.answers.pop(0)

    def sleep(self, seconds):
        self.clock += seconds
        if self.clock >= self.enter_at and not self.pressed.is_set():
            self.pressed.set()
            # Let the listener record the key before the flow polls again.
            for thread in threading.enumerate():
                if thread.name == desktop.ENTER_THREAD_NAME:
                    thread.join(timeout=10)


def offer(tmp_path, *, run, term, home, clients=lambda: {}, assume_yes=False, platform="darwin"):
    con = console()
    got = desktop.offer_desktop_wiring(
        con,
        run,
        clone(tmp_path),
        assume_yes=assume_yes,
        input_fn=term.input,
        home=home,
        platform=platform,
        read_clients=clients,
        sleep=term.sleep,
        now=lambda: T0,
    )
    return got, con.file.getvalue()


def backups_of(path):
    return sorted(p for p in path.parent.iterdir() if p.name != path.name)


# --- detection ---------------------------------------------------------------


def test_detect_desktop_unsupported_off_macos(tmp_path):
    (tmp_path / CONFIG_REL).parent.mkdir(parents=True)  # even a config dir doesn't count
    info = desktop.detect_desktop(platform="linux", home=tmp_path)
    assert info.supported is False
    assert info.installed is False


def test_detect_desktop_on_macos_finds_the_app_or_its_config_dir(tmp_path):
    def only(*paths):
        return lambda p: p in paths

    config = tmp_path / CONFIG_REL
    assert desktop.detect_desktop(platform="darwin", home=tmp_path, exists=only()) == (
        desktop.DesktopInfo(True, False, config)
    )
    for present in (
        Path("/Applications/Claude.app"),
        tmp_path / "Applications" / "Claude.app",
        config.parent,
    ):
        info = desktop.detect_desktop(platform="darwin", home=tmp_path, exists=only(present))
        assert info.installed, present


# --- the bundle ----------------------------------------------------------------


@pytest.mark.parametrize("variant", ["direct", "launcher"])
def test_bundle_is_a_zip_with_manifest_at_root_and_no_secrets(tmp_path, monkeypatch, variant):
    default_state_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(desktop, "BUNDLE_VARIANT", variant)
    monkeypatch.setenv("ARANGO_PASSWORD", CANARY)
    root = clone(tmp_path)
    for env_file in (root / "mcp" / ".env", root / "consumer" / ".env"):
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text(f"ARANGO_PASSWORD={CANARY}\nARANGO_ROOT_PASSWORD={CANARY}\n")

    path = desktop.build_bundle(root, tmp_path / "out", "v0.14.10")

    assert path == tmp_path / "out" / "embeddington-local.mcpb"
    with zipfile.ZipFile(path) as zf:
        assert "manifest.json" in zf.namelist()
        for name in zf.namelist():
            text = zf.read(name).decode()
            assert "PASSWORD" not in text and CANARY not in text, name
        manifest = json.loads(zf.read("manifest.json"))
    assert manifest["server"]["mcp_config"]["env"] == {"EMBEDDINGTON_LIMITED_MODE": "1"}
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name], "no temp file left"


@pytest.mark.parametrize("variant", ["direct", "launcher"])
def test_bundle_paths_are_absolute(tmp_path, monkeypatch, variant):
    monkeypatch.setattr(desktop, "BUNDLE_VARIANT", variant)
    root = clone(tmp_path)
    python, server = str(mcp_env.mcp_python(root)), str(root / "mcp" / "server.py")

    path = desktop.build_bundle(root, tmp_path / "out", "v0.14.10")

    with zipfile.ZipFile(path) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        config = manifest["server"]["mcp_config"]
        if variant == "direct":
            assert config["command"] == python and Path(config["command"]).is_absolute()
            assert config["args"] == [server] and Path(config["args"][0]).is_absolute()
            assert manifest["server"]["entry_point"] == python
        else:
            assert config["command"] == "/bin/sh"
            assert config["args"] == ["${__dirname}/server/launch.sh"]
            info = zf.getinfo("server/launch.sh")
            assert stat.S_IMODE(info.external_attr >> 16) == 0o755
            script = zf.read("server/launch.sh").decode()
            assert script.startswith("#!/bin/sh\n")
            assert f"exec {python} {server}" in script


def test_the_installer_builds_the_launcher_bundle_by_default(tmp_path):
    """MCPB reads entry_point as bundle-relative; the absolute-path shape is unproven."""
    assert desktop.BUNDLE_VARIANT == "launcher"
    root = clone(tmp_path)

    path = desktop.build_bundle(root, tmp_path / "out", "v0.14.10")

    with zipfile.ZipFile(path) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        assert "server/launch.sh" in zf.namelist()
        assert manifest["server"]["entry_point"] == "server/launch.sh"
        # Desktop extracts bundle files at 0600 (mcpb issue 294), so the script is run
        # through /bin/sh rather than exec'd.
        config = manifest["server"]["mcp_config"]
        assert config["command"] == "/bin/sh"
        assert config["args"] == ["${__dirname}/server/launch.sh"]
        assert not Path(manifest["server"]["entry_point"]).is_absolute()
        script = zf.read("server/launch.sh").decode()
        assert f"exec {mcp_env.mcp_python(root)} {root / 'mcp' / 'server.py'}" in script


def test_bundle_manifest_shape(tmp_path):
    manifest = desktop.bundle_manifest(clone(tmp_path), "v0.14.10")
    assert manifest["manifest_version"] == "0.3"
    assert manifest["name"] == desktop.DESKTOP_KEY == "embeddington-local"
    assert manifest["display_name"] == "embeddington"
    assert manifest["version"] == "0.14.10"
    assert manifest["description"] == "Search your local embeddington knowledge graph."
    assert manifest["author"] == {"name": "embeddington"}
    assert manifest["server"]["type"] == "binary"
    assert manifest["compatibility"] == {"platforms": ["darwin"]}


@pytest.mark.parametrize(
    "described, version",
    [
        ("v0.14.10", "0.14.10"),
        ("0.14.10", "0.14.10"),
        ("v0.14.10-3-gabc1234", "0.14.10+3.gabc1234"),
        ("abc1234", "0.0.0+abc1234"),
        ("unknown", "0.0.0"),
        ("", "0.0.0"),
    ],
)
def test_bundle_version_is_semver(described, version):
    assert desktop.bundle_version(described) == version


def test_desktop_entry_carries_absolute_paths_and_only_the_limited_flag(tmp_path, monkeypatch):
    default_state_dir(monkeypatch, tmp_path)
    root = clone(tmp_path)
    assert desktop.desktop_entry(root) == {
        "command": str(mcp_env.mcp_python(root)),
        "args": [str(root / "mcp" / "server.py")],
        "env": {"EMBEDDINGTON_LIMITED_MODE": "1"},
    }


def test_desktop_entry_and_bundle_name_a_non_default_state_dir(tmp_path):
    """Desktop started from the Dock has launchd's environment, so its server would
    otherwise read and write the default state dir, not the installer's."""
    root = clone(tmp_path)
    expected = {"EMBEDDINGTON_LIMITED_MODE": "1", "EMBEDDINGTON_HOME": str(tmp_path / "state")}
    assert desktop.desktop_entry(root)["env"] == expected
    assert desktop.bundle_manifest(root, "v0.14.10")["server"]["mcp_config"]["env"] == expected


def test_preview_shows_our_state_dir_but_hides_every_other_env_value(tmp_path):
    ours = {
        "command": "/x/python",
        "args": ["/x/server.py"],
        "env": {
            "EMBEDDINGTON_LIMITED_MODE": "1",
            "EMBEDDINGTON_HOME": "/x/state",
            "ARANGO_PASSWORD": CANARY,
        },
    }
    shown = desktop._shown(_config({"embeddington-local": ours}))
    assert "/x/state" in shown and CANARY not in shown


@pytest.mark.parametrize(
    "spec",
    [
        {"command": "/x/.mcp-venv/bin/python", "args": ["/x/mcp/server.py", f"--key={CANARY}"]},
        {"command": "sh", "args": ["-c", f"TOKEN={CANARY} exec /x/mcp/server.py"]},
        {"command": f"env TOKEN={CANARY} python", "args": []},
        {"command": "/x/.mcp-venv/bin/python", "args": f"--key {CANARY}"},
        {"type": "http", "url": f"https://u:{CANARY}@host/mcp", "headers": {"X-Key": CANARY}},
        {"command": "/x/.mcp-venv/bin/python", "env": f"ARANGO_PASSWORD={CANARY}"},
        {"command": "/x/.mcp-venv/bin/python", "env": {"EMBEDDINGTON_HOME": [CANARY]}},
        {"command": [CANARY], "args": [{"key": CANARY}]},
        [CANARY],
        CANARY,
    ],
)
def test_preview_never_shows_what_the_installer_did_not_write(tmp_path, spec):
    """Our entry can have been edited by hand, so only values we write are ever printed."""
    text = _config({"embeddington-local": spec})
    assert CANARY not in desktop._shown(text)
    out = console()
    plan = desktop.plan_config_merge(text, desktop.desktop_entry(clone(tmp_path)), tmp_path)
    desktop._preview(out, plan, tmp_path / "config.json")
    assert CANARY not in out.file.getvalue()


def test_preview_still_shows_the_paths_the_installer_writes(tmp_path):
    """What a person checks: which clone Desktop starts now, and which one it will start."""
    entry = desktop.desktop_entry(tmp_path / "my clone")
    assert json.loads(desktop._shown(_config({"embeddington-local": entry}))) == {
        "mcpServers": {"embeddington-local": entry}
    }
    old = {"command": "/old/.venv/bin/python", "args": ["/old/mcp/server.py"], "disabled": True}
    shown = json.loads(desktop._shown(_config({"embeddington-local": old})))
    assert shown["mcpServers"]["embeddington-local"] == {
        "command": "/old/.venv/bin/python",
        "args": ["/old/mcp/server.py"],
        "disabled": "(hidden)",
    }


def test_open_bundle_and_restart_commands(tmp_path):
    run = FakeRun([RunResult(0, "", ""), RunResult(1, "", "blocked")])
    assert desktop.open_bundle(run, tmp_path / "x.mcpb") is True
    assert desktop.open_bundle(run, tmp_path / "x.mcpb") is False
    assert run.calls[0]["cmd"] == ["open", str(tmp_path / "x.mcpb")]

    run = FakeRun()
    assert desktop.restart_desktop(run, sleep=lambda _s: None) is True
    assert [c["cmd"] for c in run.calls] == [
        ["osascript", "-e", 'quit app "Claude"'],
        ["open", "-a", "Claude"],
    ]

    run = FakeRun([RunResult(1, "", "not allowed")])
    assert desktop.restart_desktop(run, sleep=lambda _s: None) is False
    assert len(run.calls) == 1, "no relaunch when the quit failed"


# --- waiting for the connection -------------------------------------------------


HERE, ELSEWHERE = Path("/clones/here"), Path("/clones/elsewhere")


def test_wait_for_connection_true_on_desktop_client_after_since():
    slept = []
    polls = iter([{}, {}, seen(desktop_name(), T0 + timedelta(seconds=3), HERE)])
    got = desktop.wait_for_connection(lambda: next(polls), HERE, since=T0, sleep=slept.append)
    assert got is True
    assert slept == [2, 2]


def test_wait_for_connection_counts_a_connect_within_the_same_second():
    """The record is written to the second; a connect 0.2s after `since` still counts."""
    record = seen(desktop_name(), T0 + timedelta(milliseconds=200), HERE)
    assert desktop.wait_for_connection(lambda: record, HERE, since=T0, sleep=lambda _s: None)


def test_wait_for_connection_ignores_claude_code_and_stale_entries():
    clients = {
        **seen("claude-code", T0 + timedelta(minutes=1), HERE),
        **seen(mcp_clients.SMOKE_CLIENT_NAME, T0 + timedelta(minutes=1), HERE),
        **seen(desktop_name(), T0 - timedelta(hours=1), HERE),
    }
    slept = []
    got = desktop.wait_for_connection(lambda: clients, HERE, since=T0, sleep=slept.append)
    assert got is False
    assert sum(slept) == desktop.WAIT_TIMEOUT == 300
    assert set(slept) == {desktop.WAIT_POLL} == {2}


def test_wait_for_connection_stops_when_skipped():
    skip = threading.Event()
    skip.set()
    slept = []
    got = desktop.wait_for_connection(lambda: {}, HERE, since=T0, sleep=slept.append, skip=skip)
    assert got is False
    assert slept == [], "a pressed Enter ends the wait at the next check"


def _outcome(*polls):
    """What `_wait` says when the record reads as each of `polls` in turn, then stays so."""
    left = list(polls)
    return desktop._wait(
        lambda: left.pop(0) if len(left) > 1 else left[0],
        HERE,
        since=T0,
        sleep=lambda _s: None,
        skip=None,
    )


def test_the_wait_goes_on_when_only_another_install_answered():
    other = seen(desktop_name(), T0 + timedelta(seconds=2), ELSEWHERE)
    assert _outcome(other) == "timeout"
    ours_too = seen(desktop_name(), T0 + timedelta(seconds=4), ELSEWHERE, HERE)
    assert _outcome(other, other, ours_too) == "connected"


def test_the_wait_is_unsure_of_a_new_connection_that_names_no_server():
    """What a server that was already running before an update writes."""
    assert _outcome({}, seen(desktop_name(), T0 + timedelta(seconds=2))) == "unsure"
    assert _outcome(seen(desktop_name(), T0 - timedelta(hours=1))) == "timeout", "an old one"


def test_this_installs_connection_wins_over_an_unsure_one_that_is_as_new(monkeypatch):
    monkeypatch.setattr(desktop, "DESKTOP_CLIENT_NAMES", ("claude-ai", "claude-desktop"))
    at = T0 + timedelta(seconds=2)
    for ours, unsure in (("claude-ai", "claude-desktop"), ("claude-desktop", "claude-ai")):
        clients = {**seen(ours, at, HERE), **seen(unsure, at)}
        assert _outcome(clients) == "connected"
        assert desktop.desktop_server(lambda c=clients: c, HERE) == "this install"


# --- planning the config merge ----------------------------------------------------


def _config(servers, **top):
    return json.dumps({**top, "mcpServers": servers}, indent=2) + "\n"


GITHUB = {"command": "npx", "args": ["-y", "server-github"], "env": {"GITHUB_TOKEN": CANARY_2}}


def test_merge_adds_only_our_key_and_keeps_others(tmp_path):
    root = clone(tmp_path)
    entry = desktop.desktop_entry(root)
    before = _config({"github": GITHUB}, globalShortcut="Cmd+Space")

    plan = desktop.plan_config_merge(before, entry, root)

    assert plan.ok and plan.before == before and plan.adopted is False and plan.foreign == []
    after = json.loads(plan.after)
    assert after["globalShortcut"] == "Cmd+Space"
    assert after["mcpServers"] == {"github": GITHUB, "embeddington-local": entry}
    # Formatted the way it was read, the untouched entry survives byte for byte.
    start = before.index('    "github"')
    end = before.index("\n    }", start) + len("\n    }")
    assert before[start:end] in plan.after


def test_merge_adopts_entry_already_pointing_at_this_clone(tmp_path):
    root = clone(tmp_path)
    entry = desktop.desktop_entry(root)

    current = _config({"embeddington-local": entry})
    plan = desktop.plan_config_merge(current, entry, root)
    assert plan.ok and plan.adopted is True
    assert plan.after == plan.before == current, "already current: nothing to write"

    stale = _config({"embeddington-local": {**entry, "command": str(root / ".venv/bin/python")}})
    plan = desktop.plan_config_merge(stale, entry, root)
    assert plan.adopted is True
    assert json.loads(plan.after)["mcpServers"]["embeddington-local"] == entry

    elsewhere = _config({"embeddington-local": {"command": "python", "args": ["/old/server.py"]}})
    plan = desktop.plan_config_merge(elsewhere, entry, root)
    assert plan.adopted is False
    assert json.loads(plan.after)["mcpServers"]["embeddington-local"] == entry


def test_merge_reports_but_never_edits_foreign_embeddington_entries(tmp_path):
    root = clone(tmp_path)
    prod = {
        "command": "/opt/emb/.venv/bin/python",
        "args": ["/opt/emb/mcp/server.py"],
        "env": {"ARANGO_PASSWORD": CANARY},
    }
    hand_made = {"command": "python3", "args": [str(root / "mcp" / "server.py")]}
    before = _config({"embeddington-prod": prod, "kg": hand_made, "github": GITHUB})

    plan = desktop.plan_config_merge(before, desktop.desktop_entry(root), root)

    assert plan.foreign == ["embeddington-prod", "kg"]
    servers = json.loads(plan.after)["mcpServers"]
    assert servers["embeddington-prod"] == prod
    assert servers["kg"] == hand_made
    assert list(servers) == ["embeddington-prod", "kg", "github", "embeddington-local"]


def test_merge_keeps_the_files_own_formatting_where_it_can(tmp_path):
    root = clone(tmp_path)
    entry = desktop.desktop_entry(root)
    no_newline = json.dumps({"mcpServers": {"github": GITHUB}}, indent=2)
    after = desktop.plan_config_merge(no_newline, entry, root).after
    assert not after.endswith("\n")
    assert after.startswith(no_newline[: no_newline.rindex("    }")])


def test_preview_mentions_a_reformat_only_when_there_is_one(tmp_path):
    run = Mac(refuse=refuse_bundle)
    tidy = json.dumps({"mcpServers": {"github": GITHUB}}, indent=2)  # Desktop's own style
    _, out = offer(tmp_path, run=run, term=Terminal(["y", "n"]), home=mac_home(tmp_path, tidy))
    assert "rewritten" not in out

    messy = json.dumps({"mcpServers": {"github": GITHUB}})
    other = tmp_path / "other"
    other.mkdir()
    _, out = offer(other, run=run, term=Terminal(["y", "n"]), home=mac_home(other, messy))
    assert "rewritten as plain 2-space JSON" in out


def test_missing_config_file_creates_minimal_one(tmp_path):
    root = clone(tmp_path)
    entry = desktop.desktop_entry(root)
    plan = desktop.plan_config_merge(None, entry, root)
    assert plan.ok and plan.before == ""
    assert json.loads(plan.after) == {"mcpServers": {"embeddington-local": entry}}


@pytest.mark.parametrize(
    "text",
    ['{ "mcpServers": { , } }', "[1, 2]", '{"mcpServers": ["not", "an", "object"]}'],
)
def test_unusable_config_plans_no_change(tmp_path, text):
    root = clone(tmp_path)
    plan = desktop.plan_config_merge(text, desktop.desktop_entry(root), root)
    assert plan.ok is False
    assert plan.after == plan.before == text
    assert plan.reason


# --- applying it --------------------------------------------------------------------


def test_apply_writes_backup_first_and_atomically(tmp_path, monkeypatch):
    root = clone(tmp_path)
    path = tmp_path / "Claude" / "claude_desktop_config.json"
    path.parent.mkdir()
    before = _config({"github": GITHUB})
    path.write_text(before)
    path.chmod(0o600)
    plan = desktop.plan_config_merge(before, desktop.desktop_entry(root), root)

    at_replace = []
    real_replace = os.replace

    def spy(src, dst):
        at_replace.append(([p.name for p in backups_of(path)], Path(dst).read_text()))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    backup = desktop.apply_config_merge(path, plan, now=T0)

    assert backup.parent == path.parent and "20261204" in backup.name
    assert backup.read_text() == before
    # The backup was on disk before the swap, and the target still held the old text.
    tmp_names = at_replace[0][0]
    assert backup.name in tmp_names
    assert at_replace[0][1] == before
    assert path.read_text() == plan.after
    assert stat.S_IMODE(path.stat().st_mode) == 0o600, "permissions survive the rewrite"
    assert [p.name for p in backups_of(path)] == [backup.name], "no temp file left"


def test_apply_never_overwrites_an_earlier_backup(tmp_path):
    root = clone(tmp_path)
    path = tmp_path / "claude_desktop_config.json"
    entry = desktop.desktop_entry(root)
    path.write_text(_config({}))
    first = desktop.apply_config_merge(
        path, desktop.plan_config_merge(path.read_text(), entry, root), now=T0
    )
    path.write_text(_config({"github": GITHUB}))
    second = desktop.apply_config_merge(
        path, desktop.plan_config_merge(path.read_text(), entry, root), now=T0
    )
    assert first != second
    assert first.read_text() == _config({})
    assert second.read_text() == _config({"github": GITHUB})


def test_apply_keeps_a_symlinked_config_a_symlink(tmp_path):
    root = clone(tmp_path)
    real = tmp_path / "dotfiles" / "claude.json"
    real.parent.mkdir()
    real.write_text(_config({}))
    link = tmp_path / "Claude" / "claude_desktop_config.json"
    link.parent.mkdir()
    link.symlink_to(real)
    plan = desktop.plan_config_merge(link.read_text(), desktop.desktop_entry(root), root)

    desktop.apply_config_merge(link, plan, now=T0)

    assert link.is_symlink() and link.resolve() == real
    assert real.read_text() == plan.after


def test_apply_to_missing_config_creates_it_without_a_backup(tmp_path):
    root = clone(tmp_path)
    path = tmp_path / "Claude" / "claude_desktop_config.json"
    plan = desktop.plan_config_merge(None, desktop.desktop_entry(root), root)
    assert desktop.apply_config_merge(path, plan, now=T0) is None
    assert path.read_text() == plan.after


def test_apply_refuses_a_config_that_changed_since_the_preview(tmp_path):
    root = clone(tmp_path)
    path = tmp_path / "claude_desktop_config.json"
    path.write_text(_config({}))
    plan = desktop.plan_config_merge(path.read_text(), desktop.desktop_entry(root), root)
    path.write_text(_config({"github": GITHUB}))  # Desktop saved a setting meanwhile

    with pytest.raises(ValueError):
        desktop.apply_config_merge(path, plan, now=T0)
    assert path.read_text() == _config({"github": GITHUB})


# --- what Claude Desktop on Windows needs of it ---------------------------------------


def test_a_byte_order_mark_is_read_and_not_written(tmp_path):
    """Notepad can put one in front."""
    root, path = clone(tmp_path), tmp_path / "claude_desktop_config.json"
    before = b"\xef\xbb\xbf" + _config({"github": GITHUB}).encode()
    path.write_bytes(before)
    plan = desktop._plan_for(path, desktop.desktop_entry(root), root)
    assert plan.ok
    backup = desktop.apply_config_merge(path, plan, now=T0)
    assert json.loads(path.read_text("utf-8"))["mcpServers"]["github"] == GITHUB
    assert backup.read_bytes() == before


def test_another_owner_can_say_what_is_replaced(tmp_path):
    def owner(spec, repo_root):
        assert spec == GITHUB and repo_root == tmp_path
        return desktop.ConfigEntry(desktop.ANOTHER_INSTALL, "somebody's")

    text = _config({desktop.DESKTOP_KEY: GITHUB})
    assert desktop.plan_config_merge(text, {}, tmp_path, owner=owner).replaces == "somebody's"
    assert desktop.plan_config_merge(text, {}, tmp_path).replaces is None


def test_removal_takes_one_key():
    text = _config({"other": GITHUB, desktop.DESKTOP_KEY: {"command": "x"}}, theme="dark")
    plan = desktop.plan_config_removal(text)
    assert plan.ok and plan.before == text
    assert json.loads(plan.after) == {"theme": "dark", "mcpServers": {"other": GITHUB}}


@pytest.mark.parametrize("text", [None, "", "{}", _config({"other": GITHUB})])
def test_without_our_key_removal_changes_nothing(text):
    plan = desktop.plan_config_removal(text)
    assert plan.ok and plan.after == plan.before == (text or "")


@pytest.mark.parametrize("text", ["{ no", "[1]", '{"mcpServers": []}'])
def test_removal_refuses_what_a_merge_refuses(tmp_path, text):
    plan = desktop.plan_config_removal(text)
    assert not plan.ok and plan.after == plan.before == text
    assert plan.reason == desktop.plan_config_merge(text, {}, tmp_path).reason


def test_exact_words_can_be_shown():
    spec = {"command": "wsl.exe", "args": ["-d", "Ubuntu", CANARY, [CANARY]]}
    text = _config({desktop.DESKTOP_KEY: spec})
    shown = json.loads(desktop._shown(text, known=["wsl.exe", "-d", "Ubuntu"]))
    assert shown["mcpServers"][desktop.DESKTOP_KEY] == {
        "command": "wsl.exe",
        "args": ["-d", "Ubuntu", "(hidden)", "(hidden)"],
    }
    assert "Ubuntu" not in desktop._shown(text)


def no_modes(monkeypatch):
    """A drive on which nobody can change a mode or a time."""

    def refuse(*_a, **_k):
        raise PermissionError("Operation not permitted")

    for name in ("chmod", "utime"):
        monkeypatch.setattr(os, name, refuse)


def test_a_windows_file_is_written_without_changing_its_mode(tmp_path, monkeypatch):
    path = tmp_path / "claude_desktop_config.json"
    path.write_text("{}")
    plan = desktop.plan_config_merge("{}", {"command": "x"}, tmp_path)
    no_modes(monkeypatch)
    backup = desktop.apply_config_merge(path, plan, now=T0, on_windows=True)
    assert path.read_text() == plan.after and backup.read_text() == "{}"


def test_a_folder_in_windows_is_never_made(tmp_path):
    path = tmp_path / "Claude" / "claude_desktop_config.json"
    plan = desktop.plan_config_merge(None, {"command": "x"}, tmp_path)
    with pytest.raises(OSError):
        desktop.apply_config_merge(path, plan, now=T0, on_windows=True)
    assert not path.parent.exists()


def test_half_a_backup_in_windows_is_taken_away(tmp_path, monkeypatch):
    path = tmp_path / "claude_desktop_config.json"
    path.write_text("{}")

    def full(_src, dst):
        Path(dst).write_text("{")
        raise OSError("disk full")

    monkeypatch.setattr(desktop.shutil, "copyfile", full)
    plan = desktop.plan_config_merge("{}", {"command": "x"}, tmp_path)
    with pytest.raises(OSError, match="disk full"):
        desktop.apply_config_merge(path, plan, now=T0, on_windows=True)
    assert [p.name for p in tmp_path.iterdir()] == [path.name] and path.read_text() == "{}"


# --- the offer flow -------------------------------------------------------------------


def test_offer_off_macos_is_silent_and_unsupported(tmp_path):
    run, term = Mac(), Terminal()
    got, out = offer(tmp_path, run=run, term=term, home=tmp_path, platform="linux")
    assert got == desktop.DesktopResult("unsupported", False)
    assert out == "" and run.calls == []


def test_unattended_never_opens_desktop_or_edits_config(tmp_path):
    config = _config({"github": GITHUB})
    home = mac_home(tmp_path, config)
    path = home / CONFIG_REL
    os.utime(path, (1_000_000, 1_000_000))
    run, term = Mac(), Terminal()  # no answers: any prompt fails the test

    got, _ = offer(tmp_path, run=run, term=term, home=home, assume_yes=True)

    assert got == desktop.DesktopResult("skipped", False)
    assert not run.ran("open") and not run.ran("osascript")
    assert path.stat().st_mtime == 1_000_000 and path.read_text() == config
    assert backups_of(path) == []
    assert not (tmp_path / "state" / "desktop").exists()


def test_extension_route_opens_bundle_and_reports_connected(tmp_path):
    home = mac_home(tmp_path)
    run, term = Mac(), Terminal(["y"])
    clients = {
        **seen("claude-code", T0 + timedelta(minutes=2), clone(tmp_path)),
        **seen(desktop_name(), T0 + timedelta(seconds=30), clone(tmp_path)),
    }

    got, out = offer(tmp_path, run=run, term=term, home=home, clients=lambda: clients)

    bundle = tmp_path / "state" / "desktop" / "embeddington-local.mcpb"
    assert got == desktop.DesktopResult("extension", True)
    assert run.ran("open") == [["open", str(bundle)]]
    assert bundle.is_file()
    assert (
        "I opened Claude Desktop's install window. Click Install there to add embeddington." in out
    )
    assert (
        'If Install is greyed out ("contact your organization owner"), your organization '
        "blocks extensions: press Enter here and answer no, and I'll add embeddington to "
        "Claude Desktop's config file instead."
    ) in out
    assert out.index("greyed out") < out.index("Waiting for Claude Desktop")
    assert "Waiting for Claude Desktop to connect… (press Enter to skip)" in out
    assert "✓ Claude Desktop connected" in out
    assert ("may need a restart" in out) is desktop.NEEDS_RESTART
    assert not run.ran("osascript")
    assert not (home / CONFIG_REL).exists(), "the extension route never writes the config"


def test_declined_offer_does_nothing(tmp_path):
    home = mac_home(tmp_path)
    run, term = Mac(), Terminal(["n"])
    got, _ = offer(tmp_path, run=run, term=term, home=home)
    assert got == desktop.DesktopResult("skipped", False)
    assert run.calls == []


def test_extension_failure_falls_back_to_previewed_config_merge(tmp_path):
    root = clone(tmp_path)
    config = _config({"github": GITHUB})
    home = mac_home(tmp_path, config)
    path = home / CONFIG_REL
    run = Mac(refuse=refuse_bundle)
    term = Terminal(["y", "y", "y"])  # the offer, the config edit, the restart

    def clients():  # Desktop connects once it has restarted
        return seen(desktop_name(), T0 + timedelta(seconds=5), root) if run.ran("osascript") else {}

    got, out = offer(tmp_path, run=run, term=term, home=home, clients=clients)

    assert got == desktop.DesktopResult("config", True)
    assert "EMB-53" in out
    assert CLICKED not in out, "an install window that never opened needs no question"
    assert '+    "embeddington-local": {' in out, "the change is shown before it is made"
    assert out.index("embeddington-local") < out.index("Restart Claude Desktop now?")
    servers = json.loads(path.read_text())["mcpServers"]
    assert servers == {"github": GITHUB, "embeddington-local": desktop.desktop_entry(root)}
    assert [b.read_text() for b in backups_of(path)] == [config]
    assert run.ran("osascript") == [["osascript", "-e", 'quit app "Claude"']]
    assert ["open", "-a", "Claude"] in run.ran("open")
    assert "✓ Claude Desktop connected" in out


def test_restart_needs_its_own_yes(tmp_path):
    home = mac_home(tmp_path, _config({}))
    run = Mac(refuse=refuse_bundle)
    term = Terminal(["y", "y", "n"])  # yes to the offer and the edit, no to the restart

    got, out = offer(tmp_path, run=run, term=term, home=home)

    assert got == desktop.DesktopResult("config", False)
    assert "embeddington-local" in json.loads((home / CONFIG_REL).read_text())["mcpServers"]
    assert not run.ran("osascript")
    assert ["open", "-a", "Claude"] not in run.ran("open")


CLICKED = "Did you click Install in Claude Desktop's window?"


def test_timeout_after_clicking_install_writes_nothing(tmp_path):
    """The extension may well be installed: a config entry too would register it twice."""
    config = _config({})
    home = mac_home(tmp_path, config)
    run = Mac()
    # Yes to the offer; Enter (the default, yes) to "did you click Install?".
    term = Terminal(["y", ""], enter_at=desktop.WAIT_TIMEOUT)  # nobody presses Enter

    got, out = offer(tmp_path, run=run, term=term, home=home)

    assert term.clock == desktop.WAIT_TIMEOUT
    assert CLICKED in out and "[Y/n]" in out[out.index(CLICKED) :][:80]
    assert got == desktop.DesktopResult("extension", False)
    assert "EMB-55" in out and "Settings > Extensions" in out and "restart" in out
    assert "Add embeddington to Claude Desktop's config?" not in out
    assert (home / CONFIG_REL).read_text() == config and backups_of(home / CONFIG_REL) == []
    assert not run.ran("osascript")


def test_timeout_without_clicking_install_offers_the_previewed_config_merge(tmp_path):
    root = clone(tmp_path)
    config = _config({})
    home = mac_home(tmp_path, config)
    run = Mac()
    # The offer, "no, I didn't click Install", the config edit, and no to the restart.
    term = Terminal(["y", "n", "y", "n"], enter_at=desktop.WAIT_TIMEOUT)

    got, out = offer(tmp_path, run=run, term=term, home=home)

    assert CLICKED in out
    assert '+    "embeddington-local": {' in out, "the change is shown before it is made"
    assert got == desktop.DesktopResult("config", False)
    servers = json.loads((home / CONFIG_REL).read_text())["mcpServers"]
    assert servers == {"embeddington-local": desktop.desktop_entry(root)}
    assert [b.read_text() for b in backups_of(home / CONFIG_REL)] == [config]


def test_enter_skip_then_clicked_install_writes_nothing(tmp_path):
    """Pressing Enter ends the wait; the same question decides whether to fall back."""
    config = _config({})
    home = mac_home(tmp_path, config)
    run = Mac()
    # Yes to the offer; Enter at 10s; Enter (the default, yes) to "did you click Install?".
    term = Terminal(["y", ""], enter_at=10)

    got, out = offer(tmp_path, run=run, term=term, home=home)

    assert term.clock == 10
    assert CLICKED in out
    assert got == desktop.DesktopResult("extension", False)
    assert "EMB-55" not in out, "nothing timed out"
    assert "embeddington status" in out
    assert "Add embeddington to Claude Desktop's config?" not in out
    assert (home / CONFIG_REL).read_text() == config and backups_of(home / CONFIG_REL) == []


def test_enter_skip_then_not_clicked_offers_the_previewed_config_merge(tmp_path):
    """An organization block, or a bundle Desktop rejects, shows only inside Desktop's
    window; pressing Enter is the natural reaction, and must not strand the fallback."""
    root = clone(tmp_path)
    config = _config({})
    home = mac_home(tmp_path, config)
    run = Mac()
    # The offer, Enter at 10s, "no, I didn't click Install", the config edit, no restart.
    term = Terminal(["y", "n", "y", "n"], enter_at=10)

    got, out = offer(tmp_path, run=run, term=term, home=home)

    assert CLICKED in out
    assert '+    "embeddington-local": {' in out, "the change is shown before it is made"
    assert got == desktop.DesktopResult("config", False)
    servers = json.loads((home / CONFIG_REL).read_text())["mcpServers"]
    assert servers == {"embeddington-local": desktop.desktop_entry(root)}
    assert [b.read_text() for b in backups_of(home / CONFIG_REL)] == [config]


def test_invalid_desktop_config_is_never_written(tmp_path):
    root = clone(tmp_path)
    bad = '{ "mcpServers": { , } }'
    assert desktop.plan_config_merge(bad, desktop.desktop_entry(root), root).ok is False

    home = mac_home(tmp_path, bad)
    path = home / CONFIG_REL
    run = Mac(refuse=refuse_bundle)
    got, out = offer(tmp_path, run=run, term=Terminal(["y"]), home=home)

    assert got == desktop.DesktopResult("manual", False)
    assert path.read_text() == bad and backups_of(path) == []
    assert "EMB-54" in out
    assert str(path) in out and '"embeddington-local": {' in out, "manual steps printed"
    assert not run.ran("osascript")


def test_preview_never_prints_other_entries_values(tmp_path):
    prod = {
        "command": "/opt/prod-only/python",
        "args": ["/opt/prod-only/server.py"],
        "env": {"ARANGO_PASSWORD": CANARY},
    }
    # Hand-formatted (not 2-space JSON), so the rewrite would reformat every line.
    config = json.dumps({"mcpServers": {"github": GITHUB, "embeddington-prod": prod}})
    home = mac_home(tmp_path, config)
    run = Mac(refuse=refuse_bundle)

    got, out = offer(tmp_path, run=run, term=Terminal(["y", "n"]), home=home)

    assert got == desktop.DesktopResult("manual", False)
    for value in (CANARY, CANARY_2, "/opt/prod-only", "server-github"):
        assert value not in out, value
    assert "embeddington-prod" in out, "foreign entries are named"


def test_our_stale_entry_in_the_config_is_refreshed_there_not_duplicated(tmp_path):
    root = clone(tmp_path)
    entry = desktop.desktop_entry(root)
    stale = {**entry, "command": str(root / ".venv/bin/python")}
    home = mac_home(tmp_path, _config({"embeddington-local": stale}))
    run = Mac()

    got, out = offer(tmp_path, run=run, term=Terminal(["y", "y", "n"]), home=home)

    assert got == desktop.DesktopResult("config", False)
    assert not run.ran("open"), "no extension on top of a config entry"
    assert json.loads((home / CONFIG_REL).read_text())["mcpServers"] == {
        "embeddington-local": entry
    }


def test_current_config_entry_is_not_re_offered(tmp_path):
    root = clone(tmp_path)
    config = _config({"embeddington-local": desktop.desktop_entry(root)})
    home = mac_home(tmp_path, config)
    run = Mac()

    got, _ = offer(tmp_path, run=run, term=Terminal(), home=home)

    assert got.route == "config"
    assert run.calls == [] and (home / CONFIG_REL).read_text() == config


PROD = {
    "command": "/opt/prod-only/python",
    "args": ["/opt/prod-only/server.py"],
    "env": {"ARANGO_PASSWORD": CANARY},
}
BARE = "✓ Claude Desktop connected"
UNSURE = (
    "! Claude Desktop reached an embeddington server, but I can't tell which one answered. "
    "`embeddington status` shows it after the next connection."
)
BOTH_ROUTES = pytest.mark.parametrize("route", ["extension", "config"])


def _connect_by(route, tmp_path, *, servers, config):
    """Take the offer by `route`; Desktop then connects, and `servers` are who answered.

    Returns the result and what was printed, as one line.
    """
    home = mac_home(tmp_path, _config(config))
    run = Mac(refuse=refuse_bundle if route == "config" else lambda cmd: False)
    term = Terminal(["y", "y", "y"] if route == "config" else ["y"])

    def clients():
        if route == "config" and not run.ran("osascript"):
            return {}
        return seen(desktop_name(), T0 + timedelta(seconds=5), *servers)

    got, out = offer(tmp_path, run=run, term=term, home=home, clients=clients)
    for value in (CANARY, "/opt/prod-only"):
        assert value not in out, value
    return got, " ".join(out.split())


@BOTH_ROUTES
def test_a_connection_to_this_install_is_ours_whatever_else_the_config_has(tmp_path, route):
    config = {"embeddington-prod": PROD}
    got, out = _connect_by(route, tmp_path, servers=[clone(tmp_path)], config=config)
    assert got == desktop.DesktopResult(route, True, ("embeddington-prod",))
    assert BARE in out and "which one answered" not in out


@BOTH_ROUTES
def test_an_unsure_connection_beside_another_entry_names_that_entry(tmp_path, route):
    got, out = _connect_by(route, tmp_path, servers=[], config={"embeddington-prod": PROD})
    assert got == desktop.DesktopResult(route, False, ("embeddington-prod",), unsure=True)
    assert BARE not in out and UNSURE not in out
    assert "its config also has your own embeddington-prod" in out
    assert "check that embeddington-local is turned on" in out


@BOTH_ROUTES
def test_an_unsure_connection_with_no_other_entry_says_so_and_never_didnt_connect(tmp_path, route):
    """A server that ran before the update answers, and its entry names no server."""
    got, out = _connect_by(route, tmp_path, servers=[], config={})
    assert got == desktop.DesktopResult(route, False, unsure=True)
    assert UNSURE in out and BARE not in out
    assert "EMB-55" not in out and CLICKED not in out


@BOTH_ROUTES
def test_only_another_installs_connection_is_no_connection(tmp_path, route):
    home = mac_home(tmp_path, _config({}))
    run = Mac(refuse=refuse_bundle if route == "config" else lambda cmd: False)
    paused = desktop.RESTART_PAUSE if route == "config" else 0
    term = Terminal(["y", "y", "y"], enter_at=desktop.WAIT_TIMEOUT + paused)
    clients = seen(desktop_name(), T0 + timedelta(seconds=5), ELSEWHERE)
    got, out = offer(tmp_path, run=run, term=term, home=home, clients=lambda: clients)
    assert got == desktop.DesktopResult(route, False)
    assert "EMB-55" in out and BARE not in out and "which one answered" not in out


@pytest.mark.parametrize(
    "servers, connected, unsure",
    [(["clone"], True, False), ([], False, True), (["elsewhere"], False, False)],
    ids=["this install", "unknown", "another install"],
)
def test_a_config_that_already_has_our_entry_says_who_answered(
    tmp_path, servers, connected, unsure
):
    root = clone(tmp_path)
    config = _config({"embeddington-prod": PROD, "embeddington-local": desktop.desktop_entry(root)})
    home = mac_home(tmp_path, config)
    clients = seen(desktop_name(), T0, *(tmp_path / name for name in servers))

    got, out = offer(tmp_path, run=Mac(), term=Terminal(), home=home, clients=lambda: clients)

    assert got == desktop.DesktopResult("config", connected, ("embeddington-prod",), unsure=unsure)
    assert BARE not in out and CANARY not in out


# --- whose server our entry runs ------------------------------------------------------


def _entry_for(kind, tmp_path):
    """Our entry in Desktop's config by who it runs, and that clone's root (or None)."""
    root = clone(tmp_path)
    if kind == "this":
        return desktop.desktop_entry(root), root
    if kind == "linked":
        root.mkdir()
        (tmp_path / "link").symlink_to(root)
        return desktop.desktop_entry(tmp_path / "link"), tmp_path / "link"
    if kind in ("another", "gone"):
        other = tmp_path / kind / "embeddington"
        if kind == "another":
            (other / "mcp").mkdir(parents=True)
            (other / "mcp" / "server.py").write_text("")
        return desktop.desktop_entry(other), other
    server = f"{tmp_path}/another/mcp/server.py"
    return {
        "wrapper": {"command": f"{tmp_path}/start-embeddington"},
        "shell": {"command": "/bin/sh", "args": ["-lc", f"{tmp_path}/python {server}"]},
        "relative": {"command": "python3", "args": ["mcp/server.py"]},
        "odd args": {"command": "python3", "args": server},
        "no entry at all": "embeddington",
    }[kind], None


UNTOLD = ["wrapper", "shell", "relative", "odd args", "no entry at all"]


@pytest.mark.parametrize(
    "kind, whose",
    [("this", "this install"), ("linked", "this install"), ("another", "another install")]
    + [("gone", "another install"), *((kind, "unknown") for kind in UNTOLD)],
)
def test_the_config_entry_says_whose_server_it_runs(tmp_path, kind, whose):
    spec, folder = _entry_for(kind, tmp_path)
    home = mac_home(tmp_path, _config({"github": GITHUB, "embeddington-local": spec}))
    root = clone(tmp_path)
    got = desktop.config_entry(home / CONFIG_REL, root)
    assert got == desktop.ConfigEntry(whose, None if folder is None else str(folder))
    status = "not wired" if whose == "another install" else "wired, never connected"
    assert desktop.desktop_status(home, "darwin", lambda: {}, root) == status


def test_a_config_without_our_entry_has_nothing_to_say(tmp_path):
    home = mac_home(tmp_path)
    assert desktop.config_entry(home / CONFIG_REL, HERE) is None
    for text in ("{ broken", "[1]", '{"mcpServers": []}', _config({"github": GITHUB})):
        (home / CONFIG_REL).write_text(text)
        assert desktop.config_entry(home / CONFIG_REL, HERE) is None


@pytest.mark.parametrize("kind", ["another", "gone"])
def test_an_entry_for_another_folder_is_pointed_here_after_a_preview(tmp_path, kind):
    spec, folder = _entry_for(kind, tmp_path)
    before = _config({"github": GITHUB, "embeddington-local": spec})
    home = mac_home(tmp_path, before)
    root = clone(tmp_path)
    run, term = Mac(), Terminal(["y", "y", "n"])

    got, out = offer(tmp_path, run=run, term=term, home=home)

    assert got == desktop.DesktopResult("config", False)
    assert not run.ran("open"), "no extension beside the entry"
    said = " ".join(out.split())
    assert f"is set to run the embeddington in {folder}." in said and f"this one, in {root}" in said
    assert "Point Claude Desktop's config at this embeddington? (backup first)" in said
    assert "Claude Desktop's config now runs this embeddington." in said
    for untrue in ("small extension", "Add embeddington", "Added embeddington"):
        assert untrue not in said, untrue
    servers = json.loads((home / CONFIG_REL).read_text())["mcpServers"]
    assert servers == {"github": GITHUB, "embeddington-local": desktop.desktop_entry(root)}
    [backup] = (home / CONFIG_REL).parent.glob("*.embeddington-backup-*")
    assert backup.read_text() == before


@pytest.mark.parametrize("kind, outcome", [("another", "skipped"), ("gone", "manual")])
def test_enter_takes_desktop_from_a_folder_that_is_gone_but_not_from_an_install(
    tmp_path, kind, outcome
):
    spec, _folder = _entry_for(kind, tmp_path)
    before = _config({"embeddington-local": spec})
    home = mac_home(tmp_path, before)
    got, out = offer(tmp_path, run=Mac(), term=Terminal(["", "n"]), home=home)
    assert got == desktop.DesktopResult(outcome, False)
    asked = "[y/N]" if kind == "another" else "[Y/n]"
    assert f"Point Claude Desktop at this embeddington? {asked}" in " ".join(out.split())
    assert (home / CONFIG_REL).read_text() == before


def test_saying_no_to_the_new_folder_leaves_the_entry_and_says_what_to_replace(tmp_path):
    spec, _folder = _entry_for("another", tmp_path)
    before = _config({"embeddington-local": spec})
    home = mac_home(tmp_path, before)
    got, out = offer(tmp_path, run=Mac(), term=Terminal(["y", "n"]), home=home)
    assert got == desktop.DesktopResult("manual", False)
    assert "replace the embeddington-local entry inside mcpServers" in " ".join(out.split())
    assert (home / CONFIG_REL).read_text() == before


# --- status -------------------------------------------------------------------------


def test_desktop_status_unsupported_off_macos(tmp_path):
    clients = seen(desktop_name(), T0)
    assert desktop.desktop_status(tmp_path, "linux", lambda: clients, HERE) == "unsupported"


def test_desktop_status_connected_uses_the_newest_desktop_client(tmp_path):
    home = mac_home(tmp_path)  # an extension install leaves no trace in the config
    clients = {
        **seen(desktop_name(), T0, HERE),
        **seen("claude-code", T0 + timedelta(days=1), HERE),
    }
    got = desktop.desktop_status(home, "darwin", lambda: clients, HERE)
    assert got == f"connected {T0.replace(microsecond=0).isoformat()}"


def test_desktop_status_says_connected_only_for_this_install_or_an_unknown_one(tmp_path):
    home = mac_home(tmp_path, _config({}))
    for servers, status, server in (
        ([HERE, ELSEWHERE], "connected 2026-12-04T12:00:00+00:00", "this install"),
        ([], "connected 2026-12-04T12:00:00+00:00", "unknown"),
        ([ELSEWHERE], "not wired", None),
    ):
        clients = seen(desktop_name(), T0, *servers)
        assert desktop.desktop_status(home, "darwin", lambda c=clients: c, HERE) == status
        assert desktop.desktop_server(lambda c=clients: c, HERE) == server
    (home / CONFIG_REL).write_text(_config({"embeddington-local": desktop.desktop_entry(HERE)}))
    others = seen(desktop_name(), T0, ELSEWHERE)
    got = desktop.desktop_status(home, "darwin", lambda: others, HERE)
    assert got == "wired, never connected"


def test_desktop_status_wired_or_not(tmp_path):
    root = clone(tmp_path)
    home = mac_home(tmp_path, _config({"github": GITHUB}))
    assert desktop.desktop_status(home, "darwin", lambda: {}, root) == "not wired"
    (home / CONFIG_REL).write_text(_config({"embeddington-local": desktop.desktop_entry(root)}))
    assert desktop.desktop_status(home, "darwin", lambda: {}, root) == "wired, never connected"
    (home / CONFIG_REL).write_text("{ broken")
    assert desktop.desktop_status(home, "darwin", lambda: {}, root) == "not wired"


@pytest.mark.skipif(
    Path("/Applications/Claude.app").exists(), reason="this machine has Claude Desktop"
)
def test_desktop_status_not_installed(tmp_path):
    assert desktop.desktop_status(tmp_path, "darwin", lambda: {}, HERE) == "not installed"


# --- a declined offer on update is remembered (#164 F6) -----------------------------


def test_a_decline_is_remembered_in_the_state_dir(tmp_path):
    env = {"EMBEDDINGTON_HOME": str(tmp_path / "state")}
    assert desktop.offer_declined(env=env, home=tmp_path) is False
    desktop.remember_decline(env=env, home=tmp_path, now=T0)
    assert desktop.offer_declined(env=env, home=tmp_path) is True
    assert (tmp_path / "state" / desktop.DECLINE_NAME).is_file()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_remembering_a_decline_never_raises(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        env = {"EMBEDDINGTON_HOME": str(locked / "state")}
        desktop.remember_decline(env=env, home=tmp_path)  # must not raise
        assert desktop.offer_declined(env=env, home=tmp_path) is False
    finally:
        locked.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_state_folder_that_cannot_be_looked_into_means_not_declined(tmp_path):
    """Asking again is harmless; a traceback at the end of an update isn't."""
    locked = tmp_path / "locked"
    (locked / "state").mkdir(parents=True)
    env = {"EMBEDDINGTON_HOME": str(locked / "state")}
    desktop.remember_decline(env=env, home=tmp_path, now=T0)
    locked.chmod(0)
    try:
        assert desktop.offer_declined(env=env, home=tmp_path) is False
    finally:
        locked.chmod(0o700)


def test_the_later_command_is_the_desktop_flag():
    assert desktop.OFFER_COMMAND == "embeddington-setup --desktop"


# --- the Enter drain ------------------------------------------------------------------


class _Recorder:
    """A console stand-in that logs what is printed and 'presses Enter' on the drain prompt."""

    def __init__(self, release):
        self.events = []
        self.release = release

    def print(self, text="", **_kwargs):
        self.events.append(text)
        if "Press Enter to continue" in text:
            self.release.set()  # the person reads the prompt and presses Enter


def test_the_connected_line_comes_before_the_enter_prompt_and_the_listener_is_drained():
    release = threading.Event()
    console = _Recorder(release)

    def blocking_input():
        release.wait(timeout=10)
        return ""

    outcome = desktop._wait_with_enter(
        console,
        lambda: seen(desktop_name(), T0 + timedelta(seconds=1), HERE),
        HERE,
        since=T0,
        sleep=lambda _s: None,
        input_fn=blocking_input,
        on_outcome=lambda got: console.events.append(f"outcome:{got}"),
    )

    assert outcome == "connected"
    order = [e for e in console.events if e.startswith("outcome:") or "Press Enter" in e]
    assert order == ["outcome:connected", "[dim]Press Enter to continue.[/dim]"]
    assert not any(t.name == desktop.ENTER_THREAD_NAME for t in threading.enumerate()), (
        "the Enter listener is drained before the wait returns"
    )
