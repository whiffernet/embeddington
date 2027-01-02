"""CLI flow: flag parsing, doctor exit codes, step ordering, error rendering."""

import contextlib
import io
import json
import os
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rich.console import Console

from installer import cli, errors, handover, path_shim, runner, stack
from installer.claude_step import WiringResult
from installer.desktop import DesktopResult
from installer.engine import history
from installer.runner import RunResult
from installer.state import InstallState
from installer.windows_claude import Refreshed
from tests.installer.test_windows_side import small_drive
from tests.installer.test_windows_task import ENV

ALL_GOOD = InstallState(True, True, True, True, True, True, arango_accepted=True)
FRESH = InstallState(False, False, False, False, False, False)


def console():
    return Console(file=io.StringIO(), force_terminal=False, width=100)


class Recorder:
    """Stub step functions that record call order."""

    def __init__(self, state=FRESH, fail_at=None, update_record=None):
        self.order = []
        self.state = state
        self.fail_at = fail_at
        # What the staleness record says. None = nothing recorded, which is the state every
        # install predating the feature is in.
        self.update_record = update_record
        self.recorded_pull = []
        # Whether this box has the MCP server's dependencies installed at all.
        self.mcp_deps = True
        # Whether the clone's old .venv has them (an install from before .mcp-venv).
        self.legacy_mcp_deps = False
        # The installed fastmcp, the versions the server needs, and whether it is one.
        self.fastmcp = ("4.2.12", ">=4.2.11,<5", True)
        self.shim_calls = []
        self.proposed = []
        # The Claude Desktop offer: calls made, what it returns, a remembered decline.
        self.desktop_calls = []
        self.desktop_result = DesktopResult("extension", True)
        self.desktop_declined = False

    def step(self, name, ret=None):
        def _step(*args, **kwargs):
            self.order.append(name)
            if name == self.fail_at:
                raise errors.SetupError("EMB-31", "compose died", "fix it")
            return ret

        return _step

    def _record(self, name):
        """Log a call and return None (for deps whose return value the test overrides)."""
        self.order.append(name)
        return None


def make_deps(rec):
    """The dependency bundle main() threads through the flow."""
    from installer.runner import RunResult

    deps = {
        # Unattended runs queue changes for a person; here nothing is ever queued.
        "propose": lambda kind, params, why: rec.proposed.append((kind, params, why)),
        "waiting": lambda: [],
        "detect_state": rec.step("state", rec.state),
        "run_preflight": rec.step("preflight", []),
        "git_pull": rec.step("git_pull", RunResult(0, "", "")),
        "own_edits": lambda **_how: (0, None, None),
        "left_behind": lambda: [],
        "finish_halfway": lambda: 0,
        "settle_halfway": lambda _names, _since: None,
        "halfway_line": lambda: None,
        "unsure_line": lambda: None,
        "withdraw": lambda _kind, _reason: None,
        "ensure_docker": rec.step("docker"),
        "ensure_env": rec.step("env"),
        "read_password": rec.step("password", "pw"),
        "own_containers": lambda: None,
        "compose_up": rec.step("compose"),
        "key_note_told": lambda: None,
        "wait_for_stores": rec.step("wait_for_stores"),
        "wait_for_services": rec.step("wait"),
        "run_import": rec.step(
            "import",
            {
                "mode": "baseline",
                "applied": 0,
                "cursor": "abc",
                "baseline": {"tag": "t", "points": 1, "entities": 1, "edges": 1},
                "adopted_from": None,
            },
        ),
        "proof_of_life": rec.step("proof", (152_194, 41_000)),
        "claude_wiring": rec.step("claude", WiringResult("installed", "verified", "registered")),
        "ensure_claude_wiring": rec.step(
            "claude_wiring", WiringResult("present", "verified", "refreshed")
        ),
        "refresh_windows_claude": lambda _say: Refreshed("absent", "absent"),
        "windows_claude_told": lambda: None,
        "windows_claude_state": lambda: None,
        "smoke_test_server": lambda: ("ok", ""),
        "largest_release_disk": lambda: None,  # the release index isn't read here
        "network_open": lambda: False,  # what the containers publish; compose isn't asked here
        "network_notice": lambda: None,
        "registration": lambda: None,
        "desktop_status": lambda: "unsupported",
        "desktop_server": lambda: "this install",
        "desktop_before_move": lambda: "unsupported",
        "install_cron": rec.step("install_cron", "skipped-unattended"),
        "refresh_cron": rec.step("refresh_cron", "unchanged"),
        "run_uninstall": rec.step("uninstall", 0),
        "git_head": rec.step("git_head", "OLDSHA"),
        "git_has_commit": lambda _sha: False,
        "git_changed_files": lambda _pre: rec._record("git_changed_files") or [],
        "resync_venv": rec.step("resync_venv", RunResult(0, "", "")),
        "mcp_deps_installed": lambda: rec._record("mcp_deps_installed") or rec.mcp_deps,
        "legacy_mcp_deps": lambda: rec.legacy_mcp_deps,
        "resync_mcp_deps": rec.step("resync_mcp_deps", "synced"),
        "fastmcp_version": lambda: rec.fastmcp,
        "merge_env": rec.step("merge_env", []),
        "index_absent": lambda: rec._record("index_absent") or False,
        "cron_present": lambda: rec._record("cron_present") or False,
        "cron_time": lambda: None,
        "schedule_unknown": lambda: "",
        "asks_windows": lambda: False,
        "move_due": lambda: False,
        "scheduler": lambda: "cron" if deps["cron_present"]() else None,
        "record_install_path": lambda: rec._record("record_install") or True,
        "record_update": lambda mode, pull_ok=None: (
            rec.recorded_pull.append(pull_ok) or rec._record("record_update") or True
        ),
        "read_update_record": lambda: rec.update_record,
        # Never the real ~/.local/bin or a real shell profile.
        "write_shim": lambda: rec.shim_calls.append("write") or "current",
        "offer_path_entry": lambda console, assume_yes, input_fn: (
            rec.shim_calls.append(("offer", assume_yes)) or "on-path"
        ),
        # Whether <clone>/.venv/bin/embeddington (the shim's target) exists.
        "command_target_present": lambda: True,
        # Claude Desktop on an interactive update, and `embeddington-setup --desktop`.
        "has_terminal": lambda: True,
        "offer_desktop": lambda console, input_fn: (
            rec.desktop_calls.append("offer") or rec.desktop_result
        ),
        "desktop_only": lambda console, input_fn: (
            rec.desktop_calls.append("only") or rec.desktop_result
        ),
        "desktop_declined": lambda: rec.desktop_declined,
        "remember_desktop_decline": lambda: rec.desktop_calls.append("remember"),
    }
    return deps


def run_main(argv, rec):
    return cli.main(argv, console=console(), deps=make_deps(rec), input_fn=lambda: "")


def test_fresh_install_runs_steps_in_order():
    rec = Recorder(state=FRESH)
    assert run_main(["--yes"], rec) == 0
    assert rec.order == [
        "state",
        "preflight",
        "docker",
        "env",
        "password",
        "compose",
        "wait",
        "import",
        "proof",
        "record_update",
        "claude",
        "install_cron",
        "record_install",
    ]


def test_step_failure_prints_the_code_and_exits_1():
    rec = Recorder(state=FRESH, fail_at="compose")
    assert run_main(["--yes"], rec) == 1


def test_doctor_mode_mutates_nothing_and_exit_reflects_state():
    healthy = Recorder(state=ALL_GOOD)
    assert run_main(["--check"], healthy) == 0
    # read-only steps only; the crontab is read to show the schedule
    assert healthy.order == ["state", "preflight", "cron_present"]

    broken = Recorder(state=InstallState(True, False, True, True, True, True))
    assert run_main(["--check"], broken) == 1

    embed_dead = Recorder(state=InstallState(True, True, False, True, True, True))
    assert run_main(["--check"], embed_dead) == 1  # a dead embed is NOT healthy


def test_existing_install_with_yes_defaults_to_update():
    rec = Recorder(state=ALL_GOOD)
    assert run_main(["--yes"], rec) == 0
    # Update now applies container/config drift too (idempotent), not just data.
    assert "git_pull" in rec.order
    assert "import" in rec.order and "compose" in rec.order


def test_update_flow_runs_full_sequence_in_order():
    from rich.console import Console

    con = Console(record=True, width=200)
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    # A pull that changed mcp/ and pyproject so venv-resync fires and the mcp hint shows.
    deps["git_changed_files"] = lambda _pre: ["pyproject.toml", "mcp/server.py"]
    assert cli.main([], console=con, deps=deps, input_fn=lambda: "u") == 0
    # compose + wait now run on Update (the whole point), and after git_pull.
    assert rec.order.index("git_pull") < rec.order.index("compose")
    assert rec.order.index("compose") < rec.order.index("wait")
    assert rec.order.index("wait") < rec.order.index("import")
    assert "resync_venv" in rec.order  # pyproject changed
    assert "merge_env" in rec.order
    # mcp/ changed -> the receipt must carry the restart hint (end-to-end, not just the renderer).
    assert "reopen Claude Desktop" in con.export_text()


@pytest.mark.parametrize(
    "argv, state, runtime, done",
    [
        (["--update", "--yes"], ALL_GOOD, True, ["state"]),
        (["--yes"], FRESH, True, ["state"]),
        (["--repair", "--yes"], ALL_GOOD, True, ["state"]),
        (["--yes"], FRESH, False, ["state", "preflight", "docker"]),
    ],
    ids=["update", "install", "repair", "a runtime that had to be started"],
)
def test_another_copys_containers_stop_it_before_anything_changes(argv, state, runtime, done):
    rec = Recorder(state=state)
    deps = make_deps(rec)

    def not_ours():
        if runtime or "docker" in rec.order:
            raise errors.SetupError("EMB-39", "They belong to another copy.", "Use that one.")

    deps["own_containers"] = not_ours
    ran = console()
    assert cli.main(argv, console=ran, deps=deps, input_fn=lambda: "") == 1
    assert [step for step in rec.order if step != "read_update_record"] == done


def test_an_updates_printed_receipt_is_word_for_word_what_it_was(monkeypatch):
    """`on_receipt` gets the same words; what a person reads must not move by a space."""
    monkeypatch.setattr(path_shim, "_shell_finds_us", lambda _env: True)
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["git_changed_files"] = lambda _pre: ["pyproject.toml", "mcp/server.py"]
    deps["compose_up"] = lambda _console: True
    deps["network_notice"] = lambda: "Only this computer can connect now. [on]"
    deps["waiting"] = lambda: [("Update every night at 06:00", "ab12")]
    con = console()
    assert cli.main(["--update", "--yes"], console=con, deps=deps) == 0
    text = con.file.getvalue()
    assert text[text.index("─ Receipt ─") :].split("\n", 1)[1] == (
        "  Data:     restored baseline — 152,194 vectors · 41,000 entities\n"
        "  One-time upgrades applied:\n"
        "  Deps:     re-synced (dependencies changed in this update)\n"
        "  Code:     Claude search tools updated — your data works now; reopen Claude Desktop "
        "(Claude Code \n"
        "auto-loads) to use the new code\n"
        "  Claude:   registration repointed at this clone\n"
        "  Claude tools: server answered and lists every tool\n"
        "  Command:   embeddington status | update | start | check\n"
        + "─" * 41 + " Waiting for you " + "─" * 42 + "\n"
        "  Nothing below was changed. Approve each in your own terminal:\n"
        "  Update every night at 06:00 — embeddington approve ab12\n"
        f"  Qdrant:   {stack.KEY_NOTE}\n"
        "  Network:  Only this computer can connect now. [on]\n"
    )  # fmt: skip


@pytest.mark.parametrize("made", [True, False], ids=["new key", "old key"])
def test_an_update_that_stops_after_the_start_still_tells_of_qdrants_new_key(made):
    """The containers ask for it already, and no later run says so again."""
    rec = Recorder(state=ALL_GOOD, fail_at="wait")
    deps = make_deps(rec)
    deps["compose_up"] = lambda _c: made
    con = console()
    deps["key_note_told"] = lambda: told.append(con.file.getvalue().count(stack.KEY_NOTE))
    told, lines = [], []
    argv = ["--update", "--yes"]
    assert cli.main(argv, console=con, deps=deps, on_receipt=lines.extend) == 1
    assert told == [1] * made  # ticked off once it was on the screen
    assert lines == [f"Qdrant:   {stack.KEY_NOTE}"] * made


def test_an_update_somebody_stops_leaves_qdrants_new_key_to_the_next_run():
    """The app's Stop: such a run prints no document, so nobody would hear of it."""
    deps = make_deps(Recorder(state=ALL_GOOD))
    told, lines = [], []

    def stopped(*_args, **_kw):
        raise KeyboardInterrupt

    deps.update(
        compose_up=lambda _c: True,
        wait_for_services=stopped,
        key_note_told=lambda: told.append(True),
    )
    with contextlib.suppress(KeyboardInterrupt):
        cli.main(["--update", "--yes"], console=console(), deps=deps, on_receipt=lines.extend)
    assert (told, lines) == ([], [])


def test_failing_disk_preflight_aborts_before_any_mutation():
    from installer.preflight import CheckResult

    rec = Recorder(state=FRESH)
    deps = make_deps(rec)
    deps["run_preflight"] = lambda _c: [CheckResult("disk", False, "2 GB free")]
    assert cli.main(["--yes"], console=console(), deps=deps, input_fn=lambda: "") == 1
    assert "compose" not in rec.order and "import" not in rec.order


def test_foreign_port_preflight_aborts_before_any_mutation():
    from installer.preflight import CheckResult

    rec = Recorder(state=FRESH)
    deps = make_deps(rec)
    deps["run_preflight"] = lambda _c: [
        CheckResult("port 6333", False, "taken by something that isn't qdrant")
    ]
    assert cli.main(["--yes"], console=console(), deps=deps, input_fn=lambda: "") == 1
    assert "compose" not in rec.order and "import" not in rec.order


def test_uninstall_flag_routes_to_uninstall():
    rec = Recorder(state=ALL_GOOD)
    assert run_main(["--yes", "--uninstall"], rec) == 0
    assert rec.order[-1] == "uninstall"


def test_repair_with_dead_embed_still_runs_compose():
    # containers_running=True but embed_running=False: an install where qdrant+arango
    # are up but embed crashed. Repair must not skip compose_up just because the menu
    # gate (containers_running alone) says "already running".
    state = InstallState(True, True, False, True, True, True)
    rec = Recorder(state=state)
    result = cli.main(
        [],
        console=console(),
        deps=make_deps(rec),
        input_fn=lambda: "r",  # menu -> Repair
    )
    assert result == 0
    assert "compose" in rec.order


# Every copy's compose project is called "consumer", so in a second folder compose lists the first
# install's containers as running. Its own .env doesn't open their ArangoDB.
UP_NOT_OURS = InstallState(True, True, True, False, True, True)


_NO_ENV = replace(UP_NOT_OURS, env_present=False)
_REFUSED = replace(UP_NOT_OURS, arango_unauthorized=True, qdrant_unauthorized=True)


# `--yes` with stores that stay silent is an update, which first asks whose containers they are:
# test_nightly_start.py.
@pytest.mark.parametrize(
    ("argv", "state"),
    [
        (["--yes"], _NO_ENV),
        (["--yes"], _REFUSED),
        (["--repair", "--yes"], _NO_ENV),
        (["--repair", "--yes"], _REFUSED),
        (["--repair", "--yes"], UP_NOT_OURS),
    ],
    ids=["no-env", "refused", "repair-no-env", "repair-refused", "repair-no-answer"],
)
def test_running_containers_that_did_not_accept_our_password_are_left_alone(argv, state):
    """compose up from here would start them again with this folder's settings."""
    rec = Recorder(state=state)
    assert cli.main(argv, console=console(), deps=make_deps(rec), input_fn=lambda: "") == 0
    assert "compose" not in rec.order and "wait" in rec.order


@pytest.mark.parametrize(
    ("argv", "state"),
    [
        ([], ALL_GOOD),  # the menu's Repair
        (["--repair", "--yes"], ALL_GOOD),
        (
            ["--repair", "--yes"],
            replace(ALL_GOOD, stores_populated=False, qdrant_unauthorized=True),
        ),
        (["--yes"], replace(ALL_GOOD, stores_populated=False, cursor_present=False)),
    ],
    ids=["menu", "repair", "qdrant-refuses-our-key", "interrupted-install"],
)
def test_our_running_containers_are_built_and_started_again(argv, state):
    """A build that failed in an update left the old ones running."""
    rec = Recorder(state=state)
    assert cli.main(argv, console=console(), deps=make_deps(rec), input_fn=lambda: "r") == 0
    assert rec.order.count("compose") == 1
    assert rec.order.index("compose") < rec.order.index("wait")


@pytest.mark.parametrize(("in_the_file", "accepted"), [("the-stores", True), ("another", False)])
def test_detection_counts_with_the_files_password_never_the_shells(
    tmp_path, monkeypatch, in_the_file, accepted
):
    """Only a password from this folder's consumer/.env shows whose containers they are."""
    from consumer import writers
    from installer.runner import RunResult
    from tests.installer.conftest import arango_error

    monkeypatch.setenv("ARANGO_ROOT_PASSWORD", "the-stores")
    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text(f"ARANGO_ROOT_PASSWORD={in_the_file}\n")

    class Arango:
        def __init__(self, password):
            self.password = password

        def entity_count(self):
            if self.password != "the-stores":
                raise arango_error(401)
            return 1

    monkeypatch.setattr(
        writers.QdrantConsumerWriter,
        "connect",
        classmethod(lambda cls, *_a, **_k: SimpleNamespace(point_count=lambda: 1)),
    )
    monkeypatch.setattr(
        writers.ArangoConsumerWriter,
        "connect",
        classmethod(lambda cls, _url, _db, _user, password, **_k: Arango(password)),
    )

    def run(cmd, **_kw):
        listing = list(cmd)[:3] == ["docker", "compose", "ps"]
        return RunResult(0, "qdrant\narango\nembed\n" if listing else "", "")

    deps = cli._production_deps(tmp_path, SimpleNamespace(), run)
    st = deps["detect_state"](console())
    assert st.containers_running and st.arango_accepted is accepted


def test_install_flow_offers_cron_after_claude():
    rec = Recorder(state=FRESH)
    deps = make_deps(rec)
    deps["install_cron"] = rec.step("install_cron", "installed")
    assert cli.main(["--yes"], console=console(), deps=deps, input_fn=lambda: "") == 0
    assert rec.order.index("install_cron") > rec.order.index("claude")


def test_cron_receipt_enabled():
    line = cli._cron_receipt("installed", "/opt/emb")
    assert "enabled" in line.lower()
    assert "--uninstall" in line


# Where the per-platform cron notes live, as a message printed from any folder names it (#175).
_PLATFORM_NOTES = (
    "https://github.com/whiffernet/embeddington/blob/main/docs/"
    "updates.md#auto-updates-on-your-platform"
)


def test_cron_receipt_cron_down_warns():
    line = cli._cron_receipt("installed-cron-down", "/opt/emb")
    assert "enabled" in line.lower()
    assert "cron" in line.lower() and ("won't" in line.lower() or "not running" in line.lower())
    # generic-correct: must NOT hardcode a platform-specific start command (macOS has no
    # `service`), so it points at the per-platform notes in docs/updates.md instead (#175),
    # by URL: the receipt is read from wherever the person ran it, not from the clone.
    assert "service cron start" not in line
    assert _PLATFORM_NOTES in line


def test_cron_receipt_not_set_up_prints_manual_line():
    for outcome in ("declined", "skipped-unattended", "no-crontab"):
        line = cli._cron_receipt(outcome, "/opt/emb", platform="linux")
        assert "not set up" in line.lower()
        assert "cd /opt/emb" in line  # the manual crontab line is printed


def test_cron_line_is_built_from_the_actual_repo_root():
    # Note: the line's log redirect legitimately contains the literal string
    # "$HOME/embeddington" (as a prefix of $HOME/embeddington-update.log), so the
    # assertion below targets the `cd` clause specifically rather than the whole line.
    line = cli.cron_line(Path("/custom/spot/embeddington"))
    assert "cd /custom/spot/embeddington &&" in line
    assert "cd $HOME/embeddington &&" not in line


def test_force_baseline_reaches_run_import():
    captured = {}

    rec = Recorder(state=FRESH)
    deps = make_deps(rec)

    def spy_import(*args, **kwargs):
        captured.update(kwargs)
        rec.order.append("import")
        return {
            "mode": "baseline",
            "applied": 0,
            "cursor": "x",
            "baseline": {"tag": "t", "points": 1, "entities": 1, "edges": 1},
            "adopted_from": None,
        }

    deps["run_import"] = spy_import
    assert (
        cli.main(["--yes", "--force-baseline"], console=console(), deps=deps, input_fn=lambda: "")
        == 0
    )
    assert captured.get("force_baseline") is True


def test_update_skips_venv_resync_when_no_packaging_change():
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["git_changed_files"] = lambda _pre: ["consumer/updater.py"]  # code, not packaging
    assert cli.main(["--yes"], console=console(), deps=deps, input_fn=lambda: "") == 0
    assert "resync_venv" not in rec.order
    assert "compose" in rec.order  # everything else still runs


@pytest.mark.parametrize(
    "given, known, since",
    [
        ("a" * 40, True, "a" * 40),
        ("a" * 40, False, "OLDSHA"),  # of another clone
        ("", True, "OLDSHA"),
        ("--output=x", True, "OLDSHA"),
        (None, True, "OLDSHA"),
    ],
)
def test_an_update_that_an_older_version_began_counts_from_its_start(
    monkeypatch, given, known, since
):
    """Else what that version pulled looks like nothing new, and its dependencies never come."""
    if given is None:
        monkeypatch.delenv(handover.UPDATED_FROM, raising=False)
    else:
        monkeypatch.setenv(handover.UPDATED_FROM, given)
    rec, asked = Recorder(state=ALL_GOOD), []
    deps = make_deps(rec)
    deps["git_has_commit"] = lambda _sha: known
    deps["git_pull"] = lambda _c: asked.append(os.environ.get(handover.UPDATED_FROM)) or pulled
    pulled = RunResult(0, "", "")
    deps["git_changed_files"] = lambda pre: asked.append(pre) or ["pyproject.toml"]
    assert cli.main(["--yes"], console=console(), deps=deps, input_fn=lambda: "") == 0
    assert asked == [None, since]  # and no program that the run starts gets to see it
    assert "resync_venv" in rec.order


def test_git_says_whether_the_clone_has_a_commit(tmp_path):
    def git(*args):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        done = subprocess.run(
            ["git", "-C", tmp_path, *who, *args], check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "x")
    has = cli._production_deps(tmp_path, SimpleNamespace(), runner.run)["git_has_commit"]
    assert has(git("rev-parse", "HEAD")) is True
    assert has(git("rev-parse", "HEAD^{tree}")) is False
    assert has("a" * 40) is False


def test_update_skips_cron_offer_when_already_present():
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["git_changed_files"] = lambda _pre: []
    deps["cron_present"] = lambda: True
    called = []
    deps["install_cron"] = lambda *a, **k: called.append(1) or "installed"
    assert cli.main(["--yes"], console=console(), deps=deps, input_fn=lambda: "") == 0
    assert called == []  # never offered when a line already exists


def test_update_with_cron_present_silently_refreshes_never_installs():
    # Present -> refresh_cron only, prompt-free: input_fn raises if ever called, which
    # would only happen if the flow fell through to install_cron's confirm prompt.
    def explode():
        raise AssertionError("update with cron present must never prompt")

    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["git_changed_files"] = lambda _pre: []
    deps["cron_present"] = lambda: True
    assert cli.main(["--yes"], console=console(), deps=deps, input_fn=explode) == 0
    assert "refresh_cron" in rec.order
    assert "install_cron" not in rec.order


def test_update_with_cron_absent_offers_install_as_before():
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["git_changed_files"] = lambda _pre: []
    deps["cron_present"] = lambda: False
    installed = []
    deps["install_cron"] = lambda *a, **k: installed.append(1) or "installed"
    refreshed = []
    deps["refresh_cron"] = lambda _c: refreshed.append(1) or "refreshed"
    assert cli.main(["--yes"], console=console(), deps=deps, input_fn=lambda: "") == 0
    assert installed == [1]
    assert refreshed == []


def test_update_receipt_refreshed_line_only_on_refreshed():
    line = cli._update_receipt(
        {"data_mode": "up_to_date", "applied": 0}, 152194, 41000, False, "refreshed", "/opt/emb"
    )
    assert "cron refreshed" in line

    unchanged_line = cli._update_receipt(
        {"data_mode": "up_to_date", "applied": 0}, 152194, 41000, False, "unchanged", "/opt/emb"
    )
    assert "cron refreshed" not in unchanged_line
    assert "One-time upgrades" not in unchanged_line


def test_update_retries_import_once_when_stores_recovering(monkeypatch):
    from installer import errors

    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)  # no real wait
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["git_changed_files"] = lambda _pre: []
    attempts = {"n": 0}

    def flaky_import(*a, **k):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise errors.SetupError("EMB-45", "stores recovering", "wait and re-run")
        rec.order.append("import")
        return {
            "mode": "diffs",
            "applied": 1,
            "cursor": "x",
            "baseline": None,
            "adopted_from": None,
        }

    deps["run_import"] = flaky_import
    assert cli.main(["--yes"], console=console(), deps=deps, input_fn=lambda: "") == 0
    assert attempts["n"] == 2  # failed once (WAL), retried, succeeded


def test_update_does_not_retry_on_non_readiness_error(monkeypatch):
    from installer import errors

    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["git_changed_files"] = lambda _pre: []
    attempts = {"n": 0}

    def bad_import(*a, **k):
        attempts["n"] += 1
        raise errors.SetupError("EMB-42", "checksum", "re-run")  # not a readiness code

    deps["run_import"] = bad_import
    assert cli.main(["--yes"], console=console(), deps=deps, input_fn=lambda: "") == 1
    assert attempts["n"] == 1  # surfaced immediately, no retry


def test_update_receipt_light_shape():
    line = cli._update_receipt(
        {"data_mode": "up_to_date", "applied": 0}, 152194, 41000, False, None, "/opt/emb"
    )
    assert "already current" in line
    assert "One-time upgrades" not in line


def test_update_receipt_heavy_shape_enumerates():
    line = cli._update_receipt(
        {"data_mode": "diffs", "applied": 41, "deps": True, "env": True},
        152194,
        41000,
        True,
        "installed",
        "/opt/emb",
    )
    assert "One-time upgrades applied" in line
    assert "Claude search tools updated" in line
    assert "consumer/.env" in line
    assert "Auto-updates: enabled" in line


def test_update_flow_wraps_merge_env_oserror_as_setup_error():
    # merge_env ultimately does a bare `open(env_file, "a")`; a read-only fs or full
    # disk raises OSError. Every other _update_flow step maps failure to a SetupError
    # that main()'s `except errors.SetupError` renders -- merge_env must not be the
    # one step that raw-tracebacks instead.
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)

    def boom(_console):
        raise OSError("Read-only file system")

    deps["merge_env"] = boom
    assert cli.main(["--yes"], console=console(), deps=deps, input_fn=lambda: "") == 1


def test_update_flow_surfaces_resync_venv_failure_without_claiming_resynced():
    from installer.runner import RunResult

    con = Console(record=True, width=200)
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["git_changed_files"] = lambda _pre: ["pyproject.toml"]
    deps["resync_venv"] = lambda _c: RunResult(1, "", "boom")
    assert cli.main([], console=con, deps=deps, input_fn=lambda: "u") == 0
    out = con.export_text()
    assert "re-sync" in out.lower() and "fail" in out.lower()
    assert "re-synced" not in out


def test_production_counters_resolve_v3_names_from_the_persisted_kg_schema(tmp_path, monkeypatch):
    """detect_state / proof_of_life's Arango counter must target the collections
    this install's stores are CURRENTLY named for -- counting entities_v2 on a v3
    install would report a healthy graph as empty."""
    import types

    from consumer import writers

    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text(
        "ARANGO_ROOT_PASSWORD=secret\nEMBEDDINGTON_KG_SCHEMA=v3\n"
    )
    captured = {}
    monkeypatch.setattr(
        writers.ArangoConsumerWriter,
        "connect",
        classmethod(lambda cls, *a, **k: captured.update(k) or MagicMock()),
    )
    monkeypatch.setattr(
        writers.QdrantConsumerWriter, "connect", classmethod(lambda cls, *a: MagicMock())
    )

    deps = cli._production_deps(tmp_path, types.SimpleNamespace())
    deps["detect_state"](None)

    assert captured == {"entities": "entities_v3", "relationships": "relationships_v3"}


def test_production_counters_default_to_v2_names(tmp_path, monkeypatch):
    import types

    from consumer import writers

    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=secret\n")
    captured = {}
    monkeypatch.setattr(
        writers.ArangoConsumerWriter,
        "connect",
        classmethod(lambda cls, *a, **k: captured.update(k) or MagicMock()),
    )
    monkeypatch.setattr(
        writers.QdrantConsumerWriter, "connect", classmethod(lambda cls, *a: MagicMock())
    )

    deps = cli._production_deps(tmp_path, types.SimpleNamespace())
    deps["detect_state"](None)

    assert captured == {"entities": "entities_v2", "relationships": "relationships_v2"}


def test_production_merge_env_writes_memory_cap(tmp_path):
    import types

    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=secret\n")
    deps = cli._production_deps(tmp_path, types.SimpleNamespace())
    added = deps["merge_env"](None)
    assert added == ["ARANGO_MEMORY_CAP"]
    text = (tmp_path / "consumer" / ".env").read_text()
    assert "ARANGO_MEMORY_CAP=" in text  # real value written to the real path
    assert "ARANGO_ROOT_PASSWORD=secret" in text  # user value untouched


@pytest.mark.parametrize("platform, expected", [("darwin", "launchd"), ("linux", None)])
def test_production_deps_read_the_agent_only_on_a_mac(tmp_path, monkeypatch, platform, expected):
    import types

    from tests.installer.conftest import FakeRun, write_agent

    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(cli.sys, "platform", platform)
    write_agent(tmp_path, StartCalendarInterval={"Hour": 7, "Minute": 30})

    deps = cli._production_deps(tmp_path, types.SimpleNamespace(), FakeRun())

    assert deps["cron_present"]() is (expected is not None)
    assert deps["scheduler"]() == expected
    assert deps["cron_time"]() == ("07:30" if expected else None)


# --- Claude wiring in both flows (issue #85) --------------------------------


def test_update_refreshes_claude_wiring_after_the_stack_is_up():
    """Probing the server before the containers answer would report a wiring fault for
    what is really a stack that has not finished starting."""
    rec = Recorder(state=ALL_GOOD)
    assert cli.main([], console=console(), deps=make_deps(rec), input_fn=lambda: "u") == 0
    assert "claude_wiring" in rec.order
    assert rec.order.index("wait") < rec.order.index("claude_wiring")
    assert rec.order.index("import") < rec.order.index("claude_wiring")


def test_update_receipt_reports_a_repointed_registration():
    line = cli._update_receipt(
        {"data_mode": "diffs", "applied": 0},
        1,
        1,
        False,
        None,
        Path("/x"),
        WiringResult("present", "verified", "refreshed"),
    )
    assert "repointed at this clone" in line


def test_an_update_that_changed_nothing_says_so_with_claude_code_connected():
    line = cli._update_receipt(
        {"data_mode": "diffs", "applied": 0},
        1,
        1,
        False,
        None,
        Path("/x"),
        WiringResult("present", "verified", "current"),
    )
    assert "One-time upgrades" not in line and "repointed" not in line
    assert "Stack, index, and settings already current." in line


def test_a_registration_that_was_right_already_counts_as_connected():
    line = cli._claude_receipt(WiringResult("installed", "verified", "current"))
    assert "available in every directory" in line
    code, said = _moved(
        Recorder(),
        ensure_claude_wiring=lambda _c: WiringResult("present", "verified", "current"),
    )
    assert code == 0 and "Claude Code uses the new folder" in said


def test_update_receipt_stays_quiet_when_claude_wiring_did_not_change():
    line = cli._update_receipt(
        {"data_mode": "diffs", "applied": 0},
        1,
        1,
        False,
        None,
        Path("/x"),
        WiringResult("present", "verified", "absent"),
    )
    assert "Claude" not in line


def test_install_receipt_states_what_was_proven_not_attempted():
    verified = cli._claude_receipt(WiringResult("installed", "verified", "registered"))
    assert "verified" in verified and "every directory" in verified
    # Where to look: the person's next step, and /mcp is not where people look first.
    assert "new Claude Code session" in verified and "/mcp" in verified
    assert "embeddington-local" in verified

    broken = cli._claude_receipt(WiringResult("installed", "deps", "not-offered"))
    assert "didn't start" in broken and "EMB-52" in broken

    desktop = cli._claude_receipt(WiringResult("no-claude", "not-run", "not-offered"))
    assert "Claude Desktop" in desktop
    assert "Desktop:" not in verified, "no Desktop line when Desktop wasn't found"


def test_install_receipt_reports_claude_desktop_too():
    from installer.desktop import DesktopResult

    def receipt(route, connected, registration="no-cli"):
        desktop = DesktopResult(route, connected)
        return cli._claude_receipt(WiringResult("installed", "verified", registration, desktop))

    both = receipt("extension", True, registration="registered")
    assert "every directory" in both and "Desktop:" in both and "connected" in both
    assert "Claude Code" in receipt("extension", True), "says Claude Code wasn't found"
    assert "restart" in receipt("config", False).lower()
    assert "connected" in receipt("config", True)
    assert "by hand" in receipt("manual", False)
    assert "Desktop:" in receipt("skipped", False)


# --- routing waits for the Docker ladder (issue #87) ------------------------


class SequenceRecorder(Recorder):
    """Recorder whose detect_state returns a different state on each call — the whole
    point of #87 is that state changes once the ladder has run."""

    def __init__(self, states, **kw):
        super().__init__(**kw)
        self.states = list(states)
        self.detect_calls = 0

    def detect(self, _console):
        self.order.append("state")
        self.detect_calls += 1
        return self.states[min(self.detect_calls - 1, len(self.states) - 1)]


def _deps_with(rec):
    deps = make_deps(rec)
    deps["detect_state"] = rec.detect
    return deps


DOWN_BUT_INSTALLED = InstallState(
    env_present=True,
    containers_running=False,  # can't tell — daemon is down
    embed_running=False,
    stores_populated=True,
    cursor_present=True,
    mcp_deps=True,
    docker_present=True,
    docker_reachable=False,
)
UP_AND_INSTALLED = InstallState(
    env_present=True,
    containers_running=True,
    embed_running=True,
    stores_populated=True,
    cursor_present=True,
    mcp_deps=True,
    docker_present=True,
    docker_reachable=True,
)
DOWN_AND_FRESH = InstallState(
    env_present=False,
    containers_running=False,
    embed_running=False,
    stores_populated=False,
    cursor_present=False,
    mcp_deps=False,
    docker_present=True,
    docker_reachable=False,
)
NO_DOCKER_AT_ALL = InstallState(
    env_present=False,
    containers_running=False,
    embed_running=False,
    stores_populated=False,
    cursor_present=False,
    mcp_deps=False,
    docker_present=False,
    docker_reachable=False,
)


def test_a_stopped_daemon_no_longer_hides_an_existing_install():
    """The bug: routing happened on state read before the ladder could start Docker, so a
    complete install was walked through the fresh-install flow — and Uninstall, which only
    the menu offers, became unreachable."""
    rec = SequenceRecorder([DOWN_BUT_INSTALLED, UP_AND_INSTALLED])
    assert cli.main([], console=console(), deps=_deps_with(rec), input_fn=lambda: "q") == 0
    assert rec.detect_calls == 2, "state must be re-read after the ladder"
    assert "preflight" not in rec.order, "the menu was reached, not the install flow"


def test_the_ladder_runs_before_routing_when_the_daemon_is_down():
    rec = SequenceRecorder([DOWN_BUT_INSTALLED, UP_AND_INSTALLED])
    cli.main([], console=console(), deps=_deps_with(rec), input_fn=lambda: "q")
    assert rec.order[:3] == ["state", "docker", "state"]


def test_a_genuinely_fresh_box_still_installs():
    """Re-detection must not turn an empty machine into a menu."""
    rec = SequenceRecorder([DOWN_AND_FRESH, replace(DOWN_AND_FRESH, docker_reachable=True)])
    assert cli.main(["--yes"], console=console(), deps=_deps_with(rec), input_fn=lambda: "") == 0
    assert "preflight" in rec.order  # install flow, as before


def test_no_docker_at_all_is_left_to_the_install_flow():
    """With no Docker binary the ladder may INSTALL one, and that must stay behind
    preflight's disk and port gates rather than running before them."""
    rec = SequenceRecorder([NO_DOCKER_AT_ALL])
    cli.main(["--yes"], console=console(), deps=_deps_with(rec), input_fn=lambda: "")
    assert rec.order[:2] == ["state", "preflight"], "no pre-routing ladder on a bare box"
    assert rec.detect_calls == 1


def test_a_healthy_box_does_no_extra_work():
    rec = SequenceRecorder([UP_AND_INSTALLED])
    cli.main([], console=console(), deps=_deps_with(rec), input_fn=lambda: "q")
    assert rec.detect_calls == 1
    assert "docker" not in rec.order


def test_doctor_never_runs_the_ladder_even_with_the_daemon_down():
    """--check is a read-only probe; it must report, not repair."""
    rec = SequenceRecorder([DOWN_BUT_INSTALLED])
    assert cli.main(["--check"], console=console(), deps=_deps_with(rec)) == 1
    assert rec.order == ["state", "preflight", "cron_present"]


def test_uninstall_never_runs_the_ladder():
    rec = SequenceRecorder([DOWN_BUT_INSTALLED])
    cli.main(["--uninstall"], console=console(), deps=_deps_with(rec), input_fn=lambda: "")
    assert "docker" not in rec.order


def test_doctor_says_unknown_not_down_when_it_could_not_ask():
    """Reporting `down (EMB-31)` on an unreachable daemon claims evidence we do not have,
    and sends the user to debug containers instead of Docker."""
    con = Console(record=True, width=200)
    rec = SequenceRecorder([DOWN_BUT_INSTALLED])
    cli.main(["--check"], console=con, deps=_deps_with(rec))
    text = con.export_text()
    assert "unknown" in text.lower()

    con2 = Console(record=True, width=200)
    stopped = replace(UP_AND_INSTALLED, containers_running=False, embed_running=False)
    rec2 = SequenceRecorder([stopped])
    cli.main(["--check"], console=con2, deps=_deps_with(rec2))
    assert "EMB-31" in con2.export_text()


def test_both_flows_record_where_the_clone_lives():
    """install.sh has no other way to find an existing install: without this breadcrumb it
    defaults its prompt to $HOME/embeddington and a stray Enter builds a second clone."""
    fresh = Recorder(state=FRESH)
    assert run_main(["--yes"], fresh) == 0
    assert "record_install" in fresh.order

    updating = Recorder(state=ALL_GOOD)
    assert cli.main([], console=console(), deps=make_deps(updating), input_fn=lambda: "u") == 0
    assert "record_install" in updating.order


def test_a_failed_recording_does_not_fail_the_install():
    """A read-only state dir is a nuisance for the NEXT run, not a reason to fail this one."""
    rec = Recorder(state=FRESH)
    deps = make_deps(rec)
    deps["record_install_path"] = lambda: False
    con = Console(record=True, width=200)
    assert cli.main(["--yes"], console=con, deps=deps, input_fn=lambda: "") == 0
    assert "couldn't record" in con.export_text()


# --- staleness: making a silent failure visible ----------------------------


def test_both_flows_record_the_successful_run():
    """A run that updated nothing still counts: the signal is that the machinery ran."""
    fresh = Recorder(state=FRESH)
    assert run_main(["--yes"], fresh) == 0
    assert "record_update" in fresh.order

    updating = Recorder(state=ALL_GOOD)
    assert cli.main([], console=console(), deps=make_deps(updating), input_fn=lambda: "u") == 0
    assert "record_update" in updating.order


def test_a_returning_user_is_told_updates_stopped():
    from datetime import datetime, timedelta, timezone

    old = (datetime.now(timezone.utc) - timedelta(days=47)).isoformat()
    rec = Recorder(state=ALL_GOOD, update_record={"at": old, "version": "v0.1.0"})
    con = Console(record=True, width=200)
    cli.main([], console=con, deps=make_deps(rec), input_fn=lambda: "q")
    text = con.export_text()
    assert "47 days ago" in text
    assert "aren't set up" in text  # cron_present is False in the harness


def test_a_stalled_nightly_job_points_at_the_platform_notes():
    """#175: the per-platform notes left the README; the notice names the page they're on,
    by URL, since it prints from any folder."""
    from datetime import datetime, timedelta, timezone

    old = (datetime.now(timezone.utc) - timedelta(days=47)).isoformat()
    rec = Recorder(state=ALL_GOOD, update_record={"at": old, "version": "v0.1.0"})
    deps = make_deps(rec)
    deps["cron_present"] = lambda: True
    con = Console(record=True, width=200)
    cli.main([], console=con, deps=deps, input_fn=lambda: "q")
    text = con.export_text()
    assert "hasn't been running" in text
    assert _PLATFORM_NOTES in text


def test_a_healthy_install_says_nothing():
    from datetime import datetime, timezone

    rec = Recorder(
        state=ALL_GOOD,
        update_record={"at": datetime.now(timezone.utc).isoformat(), "version": "v1"},
    )
    con = Console(record=True, width=200)
    cli.main([], console=con, deps=make_deps(rec), input_fn=lambda: "q")
    assert "last updated successfully" not in con.export_text()


def test_an_install_with_no_record_is_not_nagged():
    """Every install predating this feature has no record; that is not a fault."""
    rec = Recorder(state=ALL_GOOD, update_record=None)
    con = Console(record=True, width=200)
    cli.main([], console=con, deps=make_deps(rec), input_fn=lambda: "q")
    assert "last updated successfully" not in con.export_text()


def test_the_doctor_row_reports_age_and_version():
    from datetime import datetime, timedelta, timezone

    old = (datetime.now(timezone.utc) - timedelta(days=12)).isoformat()
    name, ok, detail = cli._staleness_row({"at": old, "version": "v0.11.12"})
    assert name == "updates" and ok is False
    assert "12d ago" in detail and "v0.11.12" in detail and "stale" in detail

    name, ok, detail = cli._staleness_row(None)
    assert ok is True and "no successful run recorded" in detail


def test_the_doctor_row_shows_the_installed_time():
    _name, _ok, detail = cli._staleness_row(None, label="cron 07:30")
    assert detail.endswith("cron 07:30")
    assert "cron" not in cli._staleness_row(None)[2]


def test_being_behind_never_fails_the_doctor():
    """A machine that is behind is not a machine that is broken."""
    from datetime import datetime, timedelta, timezone

    old = (datetime.now(timezone.utc) - timedelta(days=99)).isoformat()
    healthy_but_stale = Recorder(state=ALL_GOOD, update_record={"at": old, "version": "v0.1.0"})
    assert run_main(["--check"], healthy_but_stale) == 0


def test_a_failed_pull_is_recorded_as_such():
    """Time-based staleness cannot see a clone stuck on old code: the job runs nightly, the
    data moves, the timestamp stays fresh, and `git pull --ff-only` fails every time."""
    from installer.runner import RunResult

    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["git_pull"] = lambda _c: RunResult(1, "", "Not possible to fast-forward")
    assert cli.main([], console=console(), deps=deps, input_fn=lambda: "u") == 0
    assert rec.recorded_pull == [False]


def test_a_healthy_pull_is_recorded_as_such():
    rec = Recorder(state=ALL_GOOD)
    assert cli.main([], console=console(), deps=make_deps(rec), input_fn=lambda: "u") == 0
    assert rec.recorded_pull == [True]


def test_a_stuck_clone_is_called_out_by_name():
    """And it is called out regardless of age — a nightly job keeps the timestamp fresh
    forever while the code never moves."""
    from datetime import datetime, timezone

    rec = Recorder(
        state=ALL_GOOD,
        update_record={
            "at": datetime.now(timezone.utc).isoformat(),
            "version": "v0.1.0",
            "pull": "failed",
        },
    )
    con = Console(record=True, width=200)
    cli.main([], console=con, deps=make_deps(rec), input_fn=lambda: "q")
    text = con.export_text()
    assert "could not pull new code" in text
    assert "data is current but the code is not" in text


def test_a_start_says_that_the_last_update_stopped_halfway():
    from installer.engine import code_news

    rec = Recorder(state=ALL_GOOD, update_record={"at": "2026-12-01T00:00:00Z", "pull": "failed"})
    deps = make_deps(rec) | {"halfway_line": lambda: code_news.HALFWAY}
    con = Console(record=True, width=200)
    cli.main(["--start", "--yes"], console=con, deps=deps, input_fn=lambda: "q")
    text = con.export_text()
    assert "An update stopped halfway. The next one finishes it." in text
    assert "could not pull new code" not in text


def test_a_program_is_told_that_an_update_stopped_halfway():
    """The guides tell it to look for this start; the name of a file is no markup."""
    from installer.runner import RunResult

    def finish():
        raise errors.SetupError("EMB-82", "unable to write file [red]a[/red]", "Settle that.")

    failed = {"git_pull": lambda _c: RunResult(1, "", "no"), "finish_halfway": finish}
    con, receipt = Console(record=True, width=400), []
    deps = make_deps(Recorder(state=ALL_GOOD)) | failed
    argv = ["--update", "--yes"]
    how = {"console": con, "deps": deps, "input_fn": lambda: "", "on_receipt": receipt.extend}
    assert cli.main(argv, **how) == 0
    said = "The update stopped halfway: unable to write file [red]a[/red]. Settle that, then run `"
    assert receipt[0].startswith(f"git pull failed: {said}")
    assert said in con.export_text() and "local changes" not in con.export_text()


def _stuck_on_edits(count, *, waiting=None, why=None, queued=None, argv=("--update", "--yes")):
    """A run whose last pull failed, as this one's does, with edits in ``count`` files."""
    from datetime import datetime, timezone

    from installer.runner import RunResult

    at = datetime.now(timezone.utc).isoformat()
    rec = Recorder(state=ALL_GOOD, update_record={"at": at, "pull": "failed"})
    deps = make_deps(rec)
    deps["git_pull"] = lambda _c: RunResult(1, "", "Your local changes would be overwritten")
    deps["own_edits"] = lambda **_how: (count, waiting, why)
    deps["propose"] = lambda kind, params, why: rec.proposed.append((kind, params)) or queued
    con, steps, receipt = Console(record=True, width=200), [], []
    code = cli.main(
        list(argv),
        console=con,
        deps=deps,
        input_fn=lambda: "q",
        on_step=lambda *a: steps.append(a),
        on_receipt=receipt.extend,
    )
    return SimpleNamespace(
        code=code, text=con.export_text(), steps=steps, receipt=receipt, proposed=rec.proposed
    )


EDITS_LINE = "Your own edits in 2 files keep new code out. Your data is still updated."


def test_edits_in_the_way_are_named_and_offered_to_be_set_aside():
    ran = _stuck_on_edits(2, queued="edits-aside-0a1b2c")
    assert ran.code == 0
    assert ("edits-aside", {}) in ran.proposed
    assert "EMB-38" in ran.text and EDITS_LINE in ran.text
    assert "embeddington approve edits-aside-0a1b2c" in ran.text
    assert "local changes?" not in ran.text and "could not pull" not in ran.text
    assert ("code", "waiting", "edits-aside") in ran.steps
    # The guides tell a program to look for this start.
    assert ran.receipt[0] == f"git pull failed: {EDITS_LINE}"
    assert any(line.startswith("Data:") for line in ran.receipt)


def test_edits_a_person_wants_to_keep_are_one_line():
    ran = _stuck_on_edits(2, queued=None)
    assert EDITS_LINE in ran.text and ran.text.count("Your own edits") == 1
    assert "EMB-38" not in ran.text and "approve" not in ran.text
    assert ("code", "done", None) in ran.steps
    assert ran.receipt[0] == f"git pull failed: {EDITS_LINE}"


def test_a_pull_that_failed_for_another_reason_keeps_its_line():
    ran = _stuck_on_edits(0)
    line = "git pull failed (local changes?) — updating what I can."
    assert line in ran.text and ran.receipt[0] == line
    assert "EMB-38" not in ran.text and "Your own edits" not in ran.text
    assert "edits-aside" not in [kind for kind, _params in ran.proposed]


def test_what_else_keeps_new_code_out_is_said_once():
    """The name of a file is in it, so it is no markup."""
    why = "git still counts [red]a[/red] as unsettled. Edit it."
    ran = _stuck_on_edits(0, why=why)
    line = f"git pull failed: {why} Your data is still updated."
    assert ran.text.count(line) == 1 and ran.receipt[0] == line
    assert "local changes?" not in ran.text and "EMB-38" not in ran.text


@pytest.mark.parametrize(("count", "why"), [(2, None), (0, "git still counts a as unsettled.")])
def test_the_nightly_job_says_once_what_keeps_new_code_out(count, why):
    """It runs the wizard with ``--yes`` alone, which takes Update."""
    ran = _stuck_on_edits(count, why=why, argv=["--yes"])
    assert ran.text.count(why or "Your own edits in 2 files keep new code out.") == 1


def test_a_start_says_what_keeps_new_code_out():
    ran = _stuck_on_edits(2, argv=["--start", "--yes"])
    assert ran.text.count("Your own edits in 2 files keep new code out.") == 1


def test_edits_that_change_before_they_are_offered_do_not_stop_the_update():
    from installer.runner import RunResult

    def refuse(kind, params, why):
        if kind == "edits-aside":
            raise errors.SetupError("EMB-72", "This clone isn't on a branch.", "Switch.")

    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["git_pull"] = lambda _c: RunResult(1, "", "no")
    deps["own_edits"], deps["propose"] = lambda **_how: (1, None, None), refuse
    con = Console(record=True, width=200)
    assert cli.main(["--update", "--yes"], console=con, deps=deps, input_fn=lambda: "") == 0
    assert "git pull failed (local changes?)" in con.export_text()
    assert "import" in rec.order


def test_an_update_does_not_start_with_what_stopped_the_last_one():
    """The edits may have been set aside since then; if not, this pull's own line says so."""
    rec = Recorder(state=ALL_GOOD, update_record={"at": "2026-12-01T00:00:00Z", "pull": "failed"})
    con = Console(record=True, width=200)
    argv = ["--update", "--yes"]
    assert cli.main(argv, console=con, deps=make_deps(rec), input_fn=lambda: "") == 0
    assert "could not pull" not in con.export_text()


def test_nobody_asks_about_edits_after_a_pull_that_worked():
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["own_edits"] = lambda **_how: pytest.fail("asked git about the clone")
    assert cli.main(["--update", "--yes"], console=console(), deps=deps, input_fn=lambda: "") == 0


@pytest.mark.parametrize(
    ("waiting", "command"),
    [
        ("edits-aside-0a1b2c", "embeddington approve edits-aside-0a1b2c"),
        (None, "embeddington propose edits-aside"),
    ],
)
def test_the_wizard_says_that_edits_keep_new_code_out(waiting, command):
    ran = _stuck_on_edits(1, waiting=waiting, argv=())
    assert "Your own edits in 1 file keep new code out." in ran.text
    assert command in ran.text.replace("\n", " ")
    assert "could not pull new code" not in ran.text


def test_the_wizard_says_what_else_keeps_new_code_out():
    ran = _stuck_on_edits(0, why="git still counts [red]a[/red] as unsettled.", argv=())
    assert "git still counts [red]a[/red] as unsettled." in ran.text
    assert "could not pull new code" not in ran.text


@pytest.mark.parametrize(
    ("argv", "count", "why"),
    [
        ((), 2, None),
        ((), 0, "git still counts a as unsettled: `git -C /x/:art: add a`."),
        ((), 0, None),
        (("--update", "--yes"), 0, "git still counts a as unsettled: `git -C /x/:art: add a`."),
        (("--update", "--yes"), 2, None),
    ],
    ids=["edits", "reason", "try again", "reason after a pull", "edits after a pull"],
)
def test_a_command_with_an_emoji_code_in_its_path_is_shown_as_it_is(monkeypatch, argv, count, why):
    monkeypatch.setattr(path_shim, "_own_script", lambda: Path("/x/:art:/embeddington"))
    monkeypatch.setenv("PATH", "")
    ran = _stuck_on_edits(count, why=why, queued="edits-aside-0a1b2c", argv=argv)
    assert "/x/:art:" in ran.text and "\N{ARTIST PALETTE}" not in ran.text


def test_the_wizard_when_nothing_is_in_the_way_any_more():
    ran = _stuck_on_edits(0, argv=())
    assert "To try again, run: " in ran.text and "embeddington update" in ran.text
    assert "local changes" not in ran.text


def test_a_healthy_record_says_nothing_about_pulls():
    from datetime import datetime, timezone

    rec = Recorder(
        state=ALL_GOOD,
        update_record={"at": datetime.now(timezone.utc).isoformat(), "pull": "ok"},
    )
    con = Console(record=True, width=200)
    cli.main([], console=con, deps=make_deps(rec), input_fn=lambda: "q")
    assert "could not pull" not in con.export_text()


def test_the_receipt_names_the_resolved_state_dir(monkeypatch, tmp_path):
    """It hardcoded ~/.local/share/embeddington, which is wrong for anyone using
    EMBEDDINGTON_HOME or XDG_DATA_HOME — the receipt pointed at a directory the install
    was not using."""
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "elsewhere"))
    con = Console(record=True, width=200)
    assert (
        cli.main(["--yes"], console=con, deps=make_deps(Recorder(state=FRESH)), input_fn=lambda: "")
        == 0
    )
    assert str(tmp_path / "elsewhere") in con.export_text()


# --- the MCP server's dependencies are a separate install ------------------


def _updated_with(changed, **kw):
    """Run an Update where `changed` came back from the pull."""
    rec = Recorder(state=ALL_GOOD)
    for key, value in kw.items():
        setattr(rec, key, value)
    deps = make_deps(rec)
    deps["git_changed_files"] = lambda _pre: list(changed)
    con = Console(record=True, width=200)
    assert cli.main([], console=con, deps=deps, input_fn=lambda: "u") == 0
    return rec, con.export_text()


@pytest.mark.parametrize("installed", ["3.4.4", "5.0.1"])
def test_an_update_repairs_a_fastmcp_the_server_was_not_tested_with(installed):
    """An earlier update raised the requirement and couldn't install it: nothing has
    changed since, so only looking at what is installed finds it."""
    rec, out = _updated_with([], fastmcp=(installed, ">=4.2.11,<5", False))
    assert "resync_mcp_deps" in rec.order
    assert "Claude server dependencies updated" in out


@pytest.mark.parametrize("fastmcp", [("4.2.12", ">=4.2.11,<5", True), (None, None, None)])
def test_an_update_leaves_a_fitting_or_unknown_fastmcp_alone(fastmcp):
    rec, _out = _updated_with([], fastmcp=fastmcp)
    assert "resync_mcp_deps" not in rec.order


def test_an_mcp_requirements_bump_installs_mcp_requirements():
    """It used to match the root re-sync's trigger and run `pip install -e .[setup]`, which
    cannot install the MCP server's dependencies — then report success."""
    rec, out = _updated_with(["mcp/requirements.txt"])
    assert "resync_mcp_deps" in rec.order
    assert "resync_venv" not in rec.order, "the root package did not change"
    assert "Claude server dependencies updated" in out


def test_a_pyproject_bump_still_resyncs_the_root_package():
    rec, _ = _updated_with(["pyproject.toml"])
    assert "resync_venv" in rec.order
    assert "resync_mcp_deps" not in rec.order


def test_both_files_changing_resyncs_both():
    rec, _ = _updated_with(["pyproject.toml", "mcp/requirements.txt"])
    assert "resync_venv" in rec.order and "resync_mcp_deps" in rec.order


def test_a_user_without_mcp_deps_is_not_given_any():
    """Installing dependencies for a component someone declined is a surprise, not an
    upgrade."""
    rec, out = _updated_with(["mcp/requirements.txt"], mcp_deps=False)
    assert "resync_mcp_deps" not in rec.order
    assert "Claude server dependencies" not in out


def test_a_failed_mcp_resync_is_reported_and_not_claimed():

    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["git_changed_files"] = lambda _pre: ["mcp/requirements.txt"]
    deps["resync_mcp_deps"] = lambda _c: "failed"
    con = Console(record=True, width=200)
    assert cli.main([], console=con, deps=deps, input_fn=lambda: "u") == 0
    text = con.export_text()
    assert "Couldn't update the Claude server's dependencies" in text
    assert "Claude server dependencies updated" not in text, "no success claim on a failure"


def _rows(deps):
    _results, rows, healthy = cli._doctor_rows(deps)
    return {name: (ok, detail) for name, ok, detail in rows}, healthy


def test_doctor_flags_registration_pointing_at_missing_python(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["registration"] = lambda: ["/gone/.venv/bin/python", "/gone/mcp/server.py"]
    rows, healthy = _rows(deps)
    ok, detail = rows["mcp python"]
    assert ok is False and "/gone/.venv/bin/python" in detail
    assert healthy is True  # advisory: never changes the verdict


def test_doctor_says_how_to_add_a_missing_registration(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    ok, detail = _rows(make_deps(Recorder(state=ALL_GOOD)))[0]["mcp python"]
    assert ok is True  # a choice, like Claude Desktop, and never a fault
    assert "not registered" in detail and "embeddington-setup --repair" in detail


def test_doctor_flags_registration_pointing_at_another_interpreter(tmp_path, monkeypatch):
    other = tmp_path / "other" / "python"
    other.parent.mkdir()
    other.write_text("")
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path / "clone")
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["registration"] = lambda: [str(other), "x"]
    ok, detail = _rows(deps)[0]["mcp python"]
    assert ok is False and "not this clone's" in detail


def test_doctor_passes_when_wired_to_this_clones_interpreter(tmp_path, monkeypatch):
    from installer import mcp_env

    py = mcp_env.mcp_python(tmp_path)
    py.parent.mkdir(parents=True)
    py.write_text("")
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["registration"] = lambda: [str(py), str(tmp_path / "mcp" / "server.py")]
    assert _rows(deps)[0]["mcp python"][0] is True


def _venvs(tmp_path, *names):
    """Clones with a server Python each. All are links to one program, as venvs make them."""
    (tmp_path / "python3").write_text("")
    for name in names:
        python = tmp_path / name / ".mcp-venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.symlink_to(tmp_path / "python3")


@pytest.mark.parametrize("registered, ok", [("link", True), ("other", False), ("clone", True)])
def test_doctor_knows_this_clones_python_behind_a_linked_folder(
    tmp_path, monkeypatch, registered, ok
):
    _venvs(tmp_path, "clone", "other")
    (tmp_path / "link").symlink_to(tmp_path / "clone")
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path / "clone")
    deps = make_deps(Recorder(state=ALL_GOOD))
    python = tmp_path / registered / ".mcp-venv" / "bin" / "python"
    deps["registration"] = lambda: [str(python), "x"]
    assert _rows(deps)[0]["mcp python"][0] is ok


@pytest.mark.parametrize("terminal", [True, False])
def test_the_doctor_says_that_it_looks_before_it_looks(terminal):
    """Asking Claude's server can take a minute, and a silent screen looks frozen."""
    out = Console(
        file=io.StringIO(), force_terminal=terminal, width=100, _environ={"TERM": "xterm"}
    )
    deps, before = make_deps(Recorder(state=ALL_GOOD)), []
    smoke = deps["smoke_test_server"]

    def ask():
        end = time.monotonic() + 5  # a terminal's line is drawn by a thread, a moment later
        while "a minute" not in out.file.getvalue() and time.monotonic() < end:
            time.sleep(0.02)
        before.append(out.file.getvalue())
        return smoke()

    deps["smoke_test_server"] = ask
    assert cli._doctor(out, deps) == 0
    assert "It can take a minute." in before[0]


def _desktop_receipt(*result, **more):
    from installer.desktop import DesktopResult

    wiring = WiringResult("installed", "verified", "no-cli", DesktopResult(*result, **more))
    line = cli._claude_receipt(wiring).splitlines()[-1]
    assert line.startswith("  Desktop:")
    return line


@pytest.mark.parametrize("route", ["extension", "config"])
def test_the_receipt_says_connected_only_when_this_install_answered(route):
    plain = _desktop_receipt(route, True)
    assert "connected" in plain
    assert _desktop_receipt(route, True, ("embeddington-prod",)) == plain

    beside = _desktop_receipt(route, False, ("embeddington-prod",), unsure=True)
    assert "embeddington-prod" in beside and "embeddington-local" in beside
    alone = _desktop_receipt(route, False, unsure=True)
    assert "I can't tell which one answered" in alone and "embeddington status" in alone
    assert "connected" not in beside + alone


def test_doctor_desktop_row_is_advisory_and_only_where_desktop_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    deps = make_deps(Recorder(state=ALL_GOOD))
    rows, _ = _rows(deps)
    assert "desktop" not in rows, "off macOS the doctor stays quiet about Desktop"

    deps["desktop_status"] = lambda: "wired, never connected"
    rows, healthy = _rows(deps)
    assert rows["desktop"][0] is False and "never connected" in rows["desktop"][1]
    assert healthy is True  # advisory: never changes the verdict

    deps["desktop_status"] = lambda: "connected 2026-12-04T12:00:00+00:00"
    assert _rows(deps)[0]["desktop"] == (True, "connected 2026-12-04T12:00:00+00:00")
    deps["desktop_server"] = lambda: "unknown"
    assert _rows(deps)[0]["desktop"] == (
        True,
        "connected 2026-12-04T12:00:00+00:00, but I can't tell to which embeddington",
    )
    deps["desktop_status"] = lambda: "not wired"
    assert _rows(deps)[0]["desktop"][0] is True


def test_doctor_checks_the_project_mcp_json_interpreter(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    (tmp_path / ".mcp.json").write_text(
        '{"mcpServers": {"embeddington": {"command": ".mcp-venv/bin/python"}}}'
    )
    deps = make_deps(Recorder(state=ALL_GOOD))
    ok, detail = _rows(deps)[0][".mcp.json"]
    assert ok is False and ".mcp-venv/bin/python" in detail


def _launcher_clone(root, *, envs):
    """A clone whose .mcp.json names mcp/run-server, with an executable python per env."""
    (root / "mcp").mkdir(parents=True)
    (root / "mcp" / "run-server").write_text("#!/bin/sh\n")
    (root / ".mcp.json").write_text(
        '{"mcpServers": {"embeddington": {"command": "mcp/run-server", "args": []}}}'
    )
    for env in envs:
        python = root / env / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\n")
        python.chmod(0o755)
    return root


def test_doctor_says_when_the_env_file_cannot_be_read(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_repo_root", lambda: _launcher_clone(tmp_path, envs=[".mcp-venv"]))
    rec = Recorder(state=replace(ALL_GOOD, env_unreadable=True))
    rows, healthy = _rows(make_deps(rec))
    ok, detail = rows["consumer/.env"]
    assert ok is False and "can't be read" in detail and "EMB-33" in detail
    assert healthy is False


def test_an_update_with_an_env_file_that_is_not_text_is_a_card_not_a_traceback():
    from rich.console import Console

    def merge(_console):
        b"# caf\xe9".decode("utf-8")  # what reading such a file raises

    con = Console(record=True, width=200)
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["merge_env"] = merge
    assert cli.main(["--update"], console=con, deps=deps, input_fn=lambda: "") == 1
    text = con.export_text()
    assert "EMB-33" in text and "UTF-8" in text


def test_doctor_mcp_json_row_names_the_mcp_venv_the_launcher_picks(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_repo_root", lambda: _launcher_clone(tmp_path, envs=[".mcp-venv"]))
    ok, detail = _rows(make_deps(Recorder(state=ALL_GOOD)))[0][".mcp.json"]
    assert ok is True and ".mcp-venv/bin/python" in detail and "mcp/run-server" in detail


def test_doctor_mcp_json_row_flags_the_legacy_venv_fallback(tmp_path, monkeypatch):
    """The first update after this release runs the previous release's code, which pulls
    the launcher but builds no .mcp-venv. The server still starts (from .venv); the row
    says so and names the fix instead of hiding it behind "not set up"."""
    monkeypatch.setattr(cli, "_repo_root", lambda: _launcher_clone(tmp_path, envs=[".venv"]))
    rec = Recorder(state=replace(ALL_GOOD, mcp_deps=False))
    rec.legacy_mcp_deps = True
    rows, healthy = _rows(make_deps(rec))
    ok, detail = rows[".mcp.json"]
    assert ok is False and "legacy .venv" in detail and "embeddington update" in detail
    assert healthy is True  # advisory: never changes the verdict
    assert rows["mcp python"] == (True, "not set up (optional)")


def test_doctor_mcp_json_row_is_optional_without_any_server_deps(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_repo_root", lambda: _launcher_clone(tmp_path, envs=[".venv"]))
    rows, _ = _rows(make_deps(Recorder(state=replace(ALL_GOOD, mcp_deps=False))))
    assert rows[".mcp.json"] == (True, "not set up (optional)")


def test_doctor_mcp_json_row_flags_a_half_built_environment(tmp_path, monkeypatch):
    """.mcp-venv exists only when someone set Claude up, so it isn't "not set up"."""
    root = _launcher_clone(tmp_path, envs=[".mcp-venv", ".venv"])
    monkeypatch.setattr(cli, "_repo_root", lambda: root)
    rows, healthy = _rows(make_deps(Recorder(state=replace(ALL_GOOD, mcp_deps=False))))
    ok, detail = rows[".mcp.json"]
    assert ok is False and ".mcp-venv" in detail and "embeddington-setup --repair" in detail
    assert healthy is True


def test_doctor_mcp_json_row_flags_a_half_built_environment_beside_a_legacy_one(
    tmp_path, monkeypatch
):
    root = _launcher_clone(tmp_path, envs=[".mcp-venv", ".venv"])
    monkeypatch.setattr(cli, "_repo_root", lambda: root)
    rec = Recorder(state=replace(ALL_GOOD, mcp_deps=False))
    rec.legacy_mcp_deps = True
    ok, detail = _rows(make_deps(rec))[0][".mcp.json"]
    assert ok is False and "legacy .venv" in detail and "embeddington update" in detail


def test_doctor_mcp_json_row_flags_a_launcher_with_no_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_repo_root", lambda: _launcher_clone(tmp_path, envs=[]))
    rec = Recorder(state=replace(ALL_GOOD, mcp_deps=False))
    ok, detail = _rows(make_deps(rec))[0][".mcp.json"]
    assert ok is False and "embeddington-setup" in detail


_IMPORTABLE = "importable by the server's own interpreter"
_MISFIT = "is installed, but the server needs >=4.2.11,<5 — run `embeddington update`"


@pytest.mark.parametrize(
    ("fastmcp", "ok", "says"),
    [
        (("4.2.12", ">=4.2.11,<5", True), True, f"{_IMPORTABLE}; fastmcp 4.2.12"),
        (("3.4.4", ">=4.2.11,<5", False), False, f"fastmcp 3.4.4 {_MISFIT}"),
        (("5.0.1", ">=4.2.11,<5", False), False, f"fastmcp 5.0.1 {_MISFIT}"),
        ((None, ">=4.2.11,<5", None), True, f"{_IMPORTABLE}; fastmcp's version is unknown"),
        (("4.2.12", None, None), True, f"{_IMPORTABLE}; fastmcp 4.2.12"),
    ],
)
def test_doctor_names_the_servers_fastmcp_and_flags_one_it_was_not_tested_with(
    tmp_path, monkeypatch, fastmcp, ok, says
):
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    rec = Recorder(state=ALL_GOOD)
    rec.fastmcp = fastmcp
    rows, healthy = _rows(make_deps(rec))
    assert rows["mcp deps"] == (ok, says)
    assert healthy is True  # advisory: the graph works without Claude


def test_doctor_asks_for_no_version_where_the_server_was_never_set_up(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    deps = make_deps(Recorder(state=replace(ALL_GOOD, mcp_deps=False)))
    deps["fastmcp_version"] = lambda: pytest.fail("asked")
    assert _rows(deps)[0]["mcp deps"] == (False, "not installed (optional)")


def test_doctor_reports_the_smoke_result_without_failing(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["smoke_test_server"] = lambda: ("missing-tools", "kg_path")
    rows, healthy = _rows(deps)
    assert rows["mcp tools"] == (False, "missing-tools: kg_path")
    assert healthy is True
    assert run_main(["--check"], Recorder(state=ALL_GOOD)) == 0


def test_doctor_says_not_set_up_and_runs_nothing_when_mcp_deps_are_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_repo_root", lambda: _launcher_clone(tmp_path, envs=[".venv"]))
    called = []
    deps = make_deps(Recorder(state=replace(ALL_GOOD, mcp_deps=False)))
    deps["smoke_test_server"] = lambda: called.append(1) or ("failed", "x")
    rows, healthy = _rows(deps)
    for name in ("mcp python", ".mcp.json", "mcp tools"):
        assert rows[name] == (True, "not set up (optional)")
    assert not called and healthy is True


def test_update_flow_runs_smoke_test_and_shows_emb52_on_failure():
    from rich.console import Console

    con = Console(record=True, width=200)
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["smoke_test_server"] = lambda: ("missing-tools", "kg_path")
    assert cli.main([], console=con, deps=deps, input_fn=lambda: "u") == 0
    text = con.export_text()
    assert "EMB-52" in text and "kg_path" in text
    assert text.index("see EMB-52 below") < text.index("! EMB-52") and "✗ EMB-52" not in text
    assert "server check failed (missing-tools)" in text
    [entry] = history.read(cli._state_dir())
    assert (entry["ok"], entry["code"], entry["warnings"]) == (True, None, ["EMB-52"])


def test_a_later_stop_still_shows_the_warning_of_the_claude_tools():
    from rich.console import Console

    con = Console(record=True, width=200)
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["smoke_test_server"] = lambda: ("missing-tools", "kg_path")

    def stops():
        raise errors.SetupError("EMB-99", "The end.", "Again.")

    deps["record_install_path"] = stops
    assert cli.main([], console=con, deps=deps, input_fn=lambda: "u") == 1
    text = con.export_text()
    assert "! EMB-52" in text and "✗ EMB-99" in text


def test_update_flow_reports_a_passing_smoke_in_the_receipt():
    from rich.console import Console

    con = Console(record=True, width=200)
    assert (
        cli.main([], console=con, deps=make_deps(Recorder(state=ALL_GOOD)), input_fn=lambda: "u")
        == 0
    )
    text = con.export_text()
    assert "EMB-52" not in text and "lists every tool" in text


def test_update_flow_skips_smoke_when_mcp_not_installed():
    from rich.console import Console

    con = Console(record=True, width=200)
    rec = Recorder(state=ALL_GOOD)
    rec.mcp_deps = False
    deps = make_deps(rec)
    deps["smoke_test_server"] = lambda: (_ for _ in ()).throw(AssertionError("must not run"))
    assert cli.main([], console=con, deps=deps, input_fn=lambda: "u") == 0
    assert "Claude tools" not in con.export_text()


# --- the embeddington command (shim + PATH offer) ---------------------------------------


def _run_capturing(argv, rec, **kw):
    out = console()
    deps = make_deps(rec)
    deps.update(kw)
    rc = cli.main(argv, console=out, deps=deps, input_fn=lambda: "")
    return rc, out.file.getvalue()


def test_install_flow_writes_the_shim_and_offers_the_path_entry():
    rec = Recorder(state=FRESH)
    rc, text = _run_capturing(["--yes"], rec)
    assert rc == 0
    assert rec.shim_calls == ["write", ("offer", True)]  # unattended is passed through
    assert "embeddington status | update | start | check" in text


def test_receipt_says_what_is_left_to_do_when_the_path_choice_is_pending():
    rec = Recorder(state=FRESH)
    rc, text = _run_capturing(["--yes"], rec, offer_path_entry=lambda c, y, i: "pending-unattended")
    assert rc == 0
    assert "add ~/.local/bin to your PATH" in text


def test_a_foreign_shim_is_reported_and_no_path_offer_is_made():
    rec = Recorder(state=FRESH)
    rc, text = _run_capturing(["--yes"], rec, write_shim=lambda: "foreign")
    assert rc == 0
    assert "left alone" in text
    assert ("offer", True) not in rec.shim_calls


def test_update_flow_writes_the_shim():
    rec = Recorder(state=ALL_GOOD)
    assert _run_capturing(["--update", "--yes"], rec)[0] == 0
    assert rec.shim_calls == ["write", ("offer", True)]


def test_menu_update_writes_the_shim_once_through_the_update_flow():
    """The update flow's own command step writes it; the menu adds no second write."""
    rec = Recorder(state=ALL_GOOD)
    assert _run_capturing(["--yes"], rec)[0] == 0  # --yes picks Update from the menu
    assert rec.shim_calls == ["write", ("offer", True)]


def _target_appears_after_resync(rec, *, ever=True):
    """command_target_present: False until resync_venv runs, then `ever`."""
    return lambda: ever and "resync_venv" in rec.order


def test_a_missing_command_target_is_resynced_once_then_claimed():
    """A hand-pulled clone never re-synced .venv, so the shim would point at nothing."""
    rec = Recorder(state=ALL_GOOD)
    rc, text = _run_capturing(
        ["--update", "--yes"], rec, command_target_present=_target_appears_after_resync(rec)
    )
    assert rc == 0
    assert rec.order.count("resync_venv") == 1
    assert "embeddington status | update | start | check" in text


def test_a_command_target_still_missing_is_never_claimed():
    rec = Recorder(state=ALL_GOOD)
    rc, text = _run_capturing(
        ["--update", "--yes"],
        rec,
        command_target_present=_target_appears_after_resync(rec, ever=False),
    )
    assert rc == 0
    assert rec.order.count("resync_venv") == 1
    assert "embeddington status | update" not in text
    assert "Command:" in text and "one-line installer" in text
    assert not [c for c in rec.shim_calls if c != "write"], "no PATH offer for a missing command"


def test_a_present_command_target_is_not_resynced():
    rec = Recorder(state=ALL_GOOD)
    rc, text = _run_capturing(["--update", "--yes"], rec)
    assert rc == 0
    assert "resync_venv" not in rec.order
    assert "embeddington status | update | start | check" in text


def test_the_menu_says_when_to_pick_repair_and_what_it_does():
    from rich.console import Console

    con = Console(record=True, width=200)
    rec = Recorder(state=ALL_GOOD)
    assert cli.main([], console=con, deps=make_deps(rec), input_fn=lambda: "q") == 0
    assert (
        "Repair — search broken or a container won't start? "
        "Re-checks every part, fixes what is broken and brings your data up to date, "
        "as in an update."
    ) in con.export_text()


def test_the_help_says_that_a_repair_brings_the_data_up_to_date(monkeypatch):
    monkeypatch.setenv("COLUMNS", "300")  # a narrow terminal breaks a line at "re-check"
    helped = " ".join(cli._build_parser().format_help().split())
    assert (
        "re-check every part, fix what is broken and bring your data up to date, as in an update"
    ) in helped


def test_menu_quit_writes_nothing():
    rec = Recorder(state=ALL_GOOD)
    out = console()
    assert cli.main([], console=out, deps=make_deps(rec), input_fn=lambda: "q") == 0
    assert rec.shim_calls == []


def test_the_doctor_never_touches_the_shim():
    rec = Recorder(state=ALL_GOOD)
    _run_capturing(["--check"], rec)
    assert rec.shim_calls == []


def test_check_json_prints_only_json(capsys):
    rec = Recorder(state=ALL_GOOD)
    assert cli.main(["--check", "--json"], console=console(), deps=make_deps(rec)) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["healthy"] is True and doc["schema"] == 1


# --- Claude Desktop on an interactive update, and --desktop (#164 F6) ------------------


def _update_with_desktop(argv=("--update",), *, status="not wired", smoke=("ok", ""), **rec_kw):
    from rich.console import Console

    rec = Recorder(state=ALL_GOOD)
    for key, value in rec_kw.items():
        setattr(rec, key, value)
    deps = make_deps(rec)
    deps["desktop_status"] = lambda: status
    deps["smoke_test_server"] = lambda: smoke
    con = Console(record=True, width=200)
    rc = cli.main(list(argv), console=con, deps=deps, input_fn=lambda: "")
    return rc, rec, con.export_text()


def test_an_interactive_update_offers_desktop_when_it_is_not_wired():
    rc, rec, text = _update_with_desktop()
    assert rc == 0
    assert rec.desktop_calls == ["offer"]
    assert "Desktop:" in text and "connected through its extension" in text


def test_an_unattended_update_never_offers_desktop():
    rc, rec, _ = _update_with_desktop(("--update", "--yes"))
    assert rc == 0 and rec.desktop_calls == []


def test_an_update_with_no_terminal_never_offers_desktop():
    from rich.console import Console

    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["desktop_status"] = lambda: "not wired"
    deps["has_terminal"] = lambda: False
    assert cli.main(["--update"], console=Console(record=True), deps=deps, input_fn=input) == 0
    assert rec.desktop_calls == []


def test_desktop_is_offered_only_when_this_runs_smoke_test_passed():
    rc, rec, _ = _update_with_desktop(smoke=("failed", "boom"))
    assert rc == 0 and rec.desktop_calls == []


def test_desktop_is_not_offered_unless_it_is_installed_and_not_wired():
    for status in ("unsupported", "not installed", "wired, never connected", "connected 2026"):
        rc, rec, _ = _update_with_desktop(status=status)
        assert rc == 0 and rec.desktop_calls == [], status


def test_a_declined_desktop_offer_is_remembered_and_names_the_later_command():
    rc, rec, text = _update_with_desktop(desktop_result=DesktopResult("skipped", False))
    assert rc == 0
    assert rec.desktop_calls == ["offer", "remember"]
    assert "embeddington-setup --desktop" in text


def test_a_remembered_decline_is_not_asked_again():
    rc, rec, _ = _update_with_desktop(desktop_declined=True)
    assert rc == 0 and rec.desktop_calls == []


def test_desktop_flag_runs_only_the_desktop_offer():
    rec = Recorder(state=ALL_GOOD)
    out = console()
    assert cli.main(["--desktop"], console=out, deps=make_deps(rec), input_fn=lambda: "") == 0
    assert rec.desktop_calls == ["only"]
    assert "git_pull" not in rec.order and "import" not in rec.order


def test_desktop_flag_never_runs_unattended():
    rec = Recorder(state=ALL_GOOD)
    out = console()
    assert cli.main(["--desktop", "--yes"], console=out, deps=make_deps(rec)) == 0
    assert rec.desktop_calls == []
    assert "embeddington-setup --desktop" in out.file.getvalue()


def test_desktop_flag_on_a_bare_machine_is_emb34():
    rec = Recorder(state=FRESH)
    out = console()
    assert cli.main(["--desktop"], console=out, deps=make_deps(rec), input_fn=lambda: "") == 1
    assert "EMB-34" in out.file.getvalue() and rec.desktop_calls == []


def test_doctor_desktop_row_names_the_command_when_not_wired(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["desktop_status"] = lambda: "not wired"
    ok, detail = _rows(deps)[0]["desktop"]
    assert ok is True and "embeddington-setup --desktop" in detail


def _under_the_heading(text, heading, until):
    """The lines printed between a section's rule and the next rule."""
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if "─" in ln and heading in ln)
    end = next(i for i, ln in enumerate(lines) if i > start and "─" in ln and until in ln)
    return [ln.strip() for ln in lines[start + 1 : end] if ln.strip()]


@pytest.mark.parametrize("argv", [["--yes"], ["--update", "--yes"]], ids=["install", "update"])
def test_the_command_heading_is_never_left_empty(argv):
    """On the happy path the command step asks nothing; the heading still says something."""
    rc, text = _run_capturing(argv, Recorder(state=ALL_GOOD))
    assert rc == 0
    assert _under_the_heading(text, "Command", "Receipt") == [
        "✓ embeddington command ready — try embeddington status"
    ]


@pytest.mark.parametrize(
    "outcome, expected",
    [
        ("on-path", "✓ embeddington command ready — try embeddington status"),
        (
            "pending-unattended",
            "✓ embeddington command installed in ~/.local/bin (not on your PATH yet; "
            "see the receipt)",
        ),
    ],
)
def test_the_command_line_only_claims_ready_when_it_is_on_path(outcome, expected):
    rc, text = _run_capturing(
        ["--update", "--yes"], Recorder(state=ALL_GOOD), offer_path_entry=lambda c, y, i: outcome
    )
    assert rc == 0
    assert _under_the_heading(text, "Command", "Receipt") == [expected]


def test_repair_flag_runs_the_install_flow_without_the_menu():
    # On a healthy install, --yes alone opens the menu and takes its default, Update.
    rec = Recorder(state=ALL_GOOD)
    assert run_main(["--repair", "--yes"], rec) == 0
    assert "preflight" in rec.order and "import" in rec.order
    assert "git_pull" not in rec.order and "uninstall" not in rec.order


def _repaired(argv, result, state=ALL_GOOD):
    """What a run of ``argv`` prints about the data in its receipt (``r`` at the menu)."""
    from rich.console import Console

    con = Console(record=True, width=200)
    deps = {**make_deps(Recorder(state=state)), "run_import": lambda *_a, **_k: result}
    assert cli.main(argv, console=con, deps=deps, input_fn=lambda: "r") == 0
    lines = con.export_text().splitlines()
    return [line.strip() for line in lines if "Your data was" in line]


@pytest.mark.parametrize("argv", [["--repair", "--yes"], []], ids=["repair", "menu"])
@pytest.mark.parametrize(
    "result, said",
    [
        ({"mode": "diffs", "applied": 2, "cursor": "abc"}, "(2 updates)"),
        ({"mode": "diffs", "applied": 1, "cursor": "abc"}, "(1 update)"),
        ({"mode": "baseline", "applied": 0, "cursor": "abc"}, "(a new baseline)"),
        ({"mode": "up_to_date", "applied": 0, "cursor": "abc"}, None),
    ],
)
def test_the_wizards_repair_says_what_it_brought_on_the_single_release_feed(argv, result, said):
    """In the words of the receipt that a repair from the app gives."""
    line = [] if said is None else [f"Data:      Your data was brought up to date {said}."]
    assert _repaired(argv, result) == line


def test_a_first_install_does_not_say_its_data_was_brought_up_to_date():
    first = {"mode": "baseline", "applied": 1, "cursor": "abc"}
    assert _repaired(["--yes"], first, state=FRESH) == []
    assert _repaired(["--repair", "--yes"], first, state=FRESH) == []


CURSOR_LOST = replace(ALL_GOOD, cursor_present=False)  # and the stores are full


@pytest.mark.parametrize(
    "argv, state",
    [
        (["--repair", "--yes", "--force-baseline"], ALL_GOOD),
        (["--force-baseline"], ALL_GOOD),  # the menu's Repair
        (["--repair", "--yes", "--force-baseline"], CURSOR_LOST),
        (["--yes", "--force-baseline"], CURSOR_LOST),  # what the refusal without the flag advises
    ],
    ids=["repair", "menu", "repair-cursor-lost", "install-cursor-lost"],
)
@pytest.mark.parametrize("applied, updates", [(0, ""), (1, " (1 update)"), (2, " (2 updates)")])
def test_a_forced_baseline_is_a_restore_and_no_newer_data(argv, state, applied, updates):
    """It can be the same baseline again."""
    result = {"mode": "baseline", "applied": applied, "cursor": "abc"}
    line = f"Data:      Your data was restored from the baseline{updates}."
    assert _repaired(argv, result, state=state) == [line]


@pytest.mark.parametrize("mode", ["diffs", "baseline"])
def test_an_install_that_goes_on_after_a_stop_is_still_the_first_one(mode):
    """The baseline was in and its cursor written; then an update failed to download."""
    stopped = replace(ALL_GOOD, containers_running=False, embed_running=False)
    result = {"mode": mode, "applied": 2, "cursor": "abc"}
    assert _repaired(["--yes"], result, state=stopped) == []
    assert _repaired(["--repair", "--yes"], result, state=stopped) != []


def test_on_error_sees_the_setup_error_that_ended_the_run():
    rec = Recorder(fail_at="compose")
    seen = []
    code = cli.main(
        ["--yes"], console=console(), deps=make_deps(rec), input_fn=lambda: "", on_error=seen.append
    )
    assert code == 1 and [e.code for e in seen] == ["EMB-31"]


def test_production_deps_take_one_propose_for_every_step_the_ladder_included(monkeypatch, tmp_path):
    import argparse

    from installer import docker_ladder
    from tests.installer.conftest import FakeRun

    captured = {}
    monkeypatch.setattr(docker_ladder, "ensure_docker", lambda *a, **kw: captured.update(kw))
    queued = []
    monkeypatch.setattr(
        cli._ProposalQueue,
        "propose",
        lambda _self, kind, _params, _why: queued.append(kind) or "runtime-install-abc123",
    )
    args = argparse.Namespace(yes=True)
    # By default the ladder proposes to the Pending queue, like every other step.
    deps = cli._production_deps(tmp_path, args, FakeRun())
    deps["ensure_docker"](console(), True, lambda: "")
    assert captured["propose"]("runtime-install", {}, "why") == "runtime-install-abc123"
    assert queued == ["runtime-install"]
    # A caller's propose replaces the queue everywhere, the ladder's included.
    mine = []
    deps = cli._production_deps(
        tmp_path, args, FakeRun(), propose=lambda kind, _p, _w: mine.append(kind)
    )
    deps["ensure_docker"](console(), True, lambda: "")
    assert captured["propose"]("runtime-install", {}, "why") is None
    deps["propose"]("path-entry", {}, "why")
    assert mine == ["runtime-install", "path-entry"] and queued == ["runtime-install"]


# --- the doctor on both install kinds (issue 179) ---------------------------------------


def _doctor_rows_of(state, **deps_kw):
    deps = make_deps(Recorder(state=state))
    deps.update(deps_kw)
    _results, rows, healthy = cli._doctor_rows(deps)
    return {name: (ok, detail) for name, ok, detail in rows}, healthy


def test_the_doctor_says_every_held_release_has_a_cursor():
    held = ("australia", "brazil")
    rows, healthy = _doctor_rows_of(replace(ALL_GOOD, release_install=True, releases_held=held))
    assert rows["cursor"] == (True, "every held release has a cursor")
    assert healthy
    rows, healthy = _doctor_rows_of(replace(ALL_GOOD, release_install=True))
    assert rows["cursor"][0] is False and "no release is held" in rows["cursor"][1]


def test_the_doctor_names_the_held_releases_without_a_cursor():
    st = replace(
        ALL_GOOD,
        release_install=True,
        releases_held=("australia", "brazil", "zurich"),
        releases_without_cursor=("australia", "zurich"),
    )
    rows, healthy = _doctor_rows_of(st)
    ok, detail = rows["cursor"]
    assert not ok and "australia, zurich" in detail
    assert not healthy


def test_the_doctor_says_a_damaged_release_state_cant_be_read():
    rows, healthy = _doctor_rows_of(
        replace(ALL_GOOD, release_install=True, release_state_damaged=True)
    )
    assert rows["cursor"][0] is False and "EMB-92" in rows["cursor"][1]
    assert not healthy


def test_a_single_release_install_keeps_its_cursor_row_and_adds_the_feeds_date():
    rows, _healthy = _doctor_rows_of(ALL_GOOD)
    assert rows["cursor"] == (True, "present") and "feed" not in rows

    rows, healthy = _doctor_rows_of(replace(ALL_GOOD, retires_on="2999-03-01"))
    assert rows["cursor"] == (True, "present")
    ok, detail = rows["feed"]
    assert ok and "stops updating on 2999-03-01" in detail
    assert "embeddington releases migrate" in detail and healthy

    rows, healthy = _doctor_rows_of(replace(ALL_GOOD, retires_on="2001-03-01"))
    assert rows["feed"][0] is False and "stopped updating on 2001-03-01" in rows["feed"][1]
    assert healthy  # advisory: the install still works


def test_the_doctor_compares_the_stores_free_space_with_the_largest_release():
    def disk_row(free, largest):
        rows, _ = _doctor_rows_of(
            replace(ALL_GOOD, container_free_bytes=free), largest_release_disk=lambda: largest
        )
        return rows["store disk"]

    ok, detail = disk_row(10_000_000_000, 2_500_000_000)
    assert ok is True
    assert detail == (
        "10.0 GB free where the container runtime keeps the stores' data; the largest "
        "release needs about 2.5 GB"
    )
    ok, detail = disk_row(1_000_000_000, 2_500_000_000)
    assert ok is False and detail.startswith("only 1.0 GB free")
    ok, detail = disk_row(None, 2_500_000_000)
    assert ok is None and "doesn't report" in detail
    ok, detail = disk_row(10_000_000_000, None)
    assert ok is None and "couldn't be read" in detail


def test_an_unknown_row_renders_as_a_question_mark_not_a_tick():
    from installer import ui

    con = Console(record=True, width=120)
    ui.check_rows(con, [("store disk", None, "not checked"), ("cursor", True, "present")])
    lines = con.export_text().splitlines()
    assert lines[0].startswith("?") and lines[1].startswith("✓")


def test_update_on_a_migrated_install_runs_the_import_not_the_not_installed_card(tmp_path):
    """A migrate deletes the single-release cursor; the release state stands in for it."""
    from consumer.releases import state as state_mod
    from installer import state
    from installer.runner import RunResult
    from tests.installer.conftest import FakeRun

    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARY-not-a-secret\n")
    held = {"brazil": state_mod.HeldRelease("brazil", "follow-current", "c0ffee")}
    state_mod.save(tmp_path / "state", state_mod.ReleaseState(held=held))
    assert not (tmp_path / "state" / ".cursor").exists()

    def detect(_console):
        run = FakeRun([RunResult(0, "", ""), RunResult(0, "qdrant\narango\nembed\n", "")])
        return state.detect_state(
            tmp_path,
            run,
            lambda: 1,
            lambda: 1,
            env={"EMBEDDINGTON_HOME": str(tmp_path / "state")},
            home=tmp_path,
        )

    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["detect_state"] = detect
    assert cli.main(["--update"], console=console(), deps=deps, input_fn=lambda: "") == 0
    assert "import" in rec.order


def test_a_release_install_has_no_feed_row_even_with_a_stale_date():
    st = replace(ALL_GOOD, release_install=True, releases_held=("brazil",), retires_on="2001-03-01")
    rows, healthy = _doctor_rows_of(st)
    assert "feed" not in rows and healthy


def test_check_json_marks_a_row_that_was_not_checked(capsys):
    deps = make_deps(Recorder(state=ALL_GOOD))  # no free space known, no sizes
    assert cli.main(["--check", "--json"], console=console(), deps=deps) == 0
    rows = {row["name"]: row for row in json.loads(capsys.readouterr().out)["rows"]}
    assert rows["store disk"]["ok"] is False and rows["store disk"]["unknown"] is True
    assert "unknown" not in rows["cursor"]


def test_the_doctor_shows_a_question_mark_when_the_index_breaks_off_mid_answer():
    """R87: an HTTP protocol error is "couldn't be read" (?), never a crash."""
    import http.client

    def broken(_url, timeout=None):
        raise http.client.IncompleteRead(b"{", 100)

    assert cli._largest_release_disk(broken) is None
    rows, _ = _doctor_rows_of(
        replace(ALL_GOOD, container_free_bytes=10_000_000_000),
        largest_release_disk=lambda: cli._largest_release_disk(broken),
    )
    ok, detail = rows["store disk"]
    assert ok is None and "couldn't be read" in detail


def test_the_doctor_reads_its_largest_release_disk_step_like_every_other_step():
    """R90: a missing step is a KeyError, not a row that silently reads "couldn't be read"."""
    deps = make_deps(Recorder(state=ALL_GOOD))
    del deps["largest_release_disk"]
    with pytest.raises(KeyError):
        cli._doctor_rows(deps)


# --- the doctor on a store that refuses consumer/.env's password (issue 193) -----------


def _refused(**fields):
    """A running install whose Arango answered HTTP 401 to consumer/.env's password."""
    return replace(ALL_GOOD, stores_populated=False, arango_unauthorized=True, **fields)


_FILE_PASSWORD = "CANARY-file-password"
_EXPORTED_PASSWORD = "CANARY-exported-password"


def test_the_doctor_says_a_differing_export_may_have_set_the_stores_password():
    rows, healthy = _doctor_rows_of(_refused(exported_password_differs=True))
    ok, detail = rows["stores"]
    assert ok is False and not healthy
    assert detail.startswith("Arango refused consumer/.env's password (HTTP 401).")
    assert "exports a different ARANGO_ROOT_PASSWORD" in detail
    assert "when the store was first created" in detail
    assert "set ARANGO_ROOT_PASSWORD in consumer/.env to that same value" in detail
    assert "unset the export and recreate the store" in detail and "deletes its data" in detail


def test_the_doctor_says_a_plain_401_means_the_passwords_dont_match():
    rows, healthy = _doctor_rows_of(_refused())
    assert rows["stores"] == (
        False,
        "Arango refused consumer/.env's password (HTTP 401): the store's password doesn't "
        "match consumer/.env",
    )
    assert not healthy


def test_the_doctor_says_when_qdrant_refuses_the_key():
    rows, healthy = _doctor_rows_of(
        replace(ALL_GOOD, stores_populated=False, qdrant_unauthorized=True)
    )
    ok, detail = rows["stores"]
    assert not ok and not healthy
    assert "Qdrant refused consumer/.env's key" in detail and "embeddington start" in detail


def test_without_a_401_the_stores_row_is_as_before():
    rows, _ = _doctor_rows_of(ALL_GOOD)
    assert rows["stores"] == (True, "populated")
    rows, _ = _doctor_rows_of(replace(ALL_GOOD, stores_populated=False))
    assert rows["stores"] == (False, "empty")
    # Only a 401 brings the export up; detection never reports one without it.
    rows, _ = _doctor_rows_of(replace(ALL_GOOD, exported_password_differs=True))
    assert rows["stores"] == (True, "populated")


@pytest.mark.parametrize(
    "exported, refused, expected",
    [
        (_EXPORTED_PASSWORD, True, "exports a different ARANGO_ROOT_PASSWORD"),
        (_FILE_PASSWORD, True, "the store's password doesn't match consumer/.env"),
        (None, True, "the store's password doesn't match consumer/.env"),
        (_EXPORTED_PASSWORD, False, "populated"),
    ],
    ids=["differing-export", "same-export", "no-export", "no-401"],
)
def test_check_explains_a_401_and_never_shows_either_password(
    tmp_path, capsys, exported, refused, expected
):
    """From detection to both doctors' output: the hint shows, and neither value does."""
    from installer import state
    from installer.runner import RunResult
    from tests.installer.conftest import FakeRun, refusing_entity_count

    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text(f"ARANGO_ROOT_PASSWORD={_FILE_PASSWORD}\n")
    env = {"EMBEDDINGTON_HOME": str(tmp_path / "state")}
    if exported is not None:
        env["ARANGO_ROOT_PASSWORD"] = exported

    def detect(_console):
        run = FakeRun([RunResult(0, "", ""), RunResult(0, "qdrant\narango\nembed\n", "")])
        entities = refusing_entity_count() if refused else (lambda: 1)
        return state.detect_state(tmp_path, run, lambda: 1, entities, env=env, home=tmp_path)

    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["detect_state"] = detect

    code = cli.main(["--check", "--json"], console=console(), deps=deps)
    out, err = capsys.readouterr()
    rows = {row["name"]: row for row in json.loads(out)["rows"]}
    assert rows["stores"]["ok"] is (not refused)
    assert expected in rows["stores"]["detail"]
    assert "CANARY" not in out + err
    if refused:
        assert code == 1

    human = console()
    cli.main(["--check"], console=human, deps=deps)
    shown = human.file.getvalue() + "".join(capsys.readouterr())
    assert expected in " ".join(shown.split())
    assert "CANARY" not in shown


def test_every_flow_that_brings_the_stack_up_refuses_an_empty_password(tmp_path):
    """install, update and start all call the production compose_up step; with an empty
    ARANGO_ROOT_PASSWORD it stops with EMB-33 before compose runs (issue 193)."""
    import types

    from tests.installer.conftest import FakeRun

    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=\nARANGO_MEMORY_CAP=2G\n")
    run = FakeRun()
    deps = cli._production_deps(tmp_path, types.SimpleNamespace(), run)
    with pytest.raises(errors.SetupError) as exc:
        deps["compose_up"](None)
    assert exc.value.code == "EMB-33" and run.calls == []


# --- step events (on_step) ---------------------------------------------------------------


class StepRecorder:
    """An ``on_step`` callback that keeps every call."""

    def __init__(self):
        self.calls = []

    def __call__(self, step, state, detail=None):
        self.calls.append((step, state, detail))


def test_install_emits_every_frame_in_order():
    from installer.engine.progress import INSTALL_STEPS

    rec, steps = Recorder(state=FRESH), StepRecorder()
    assert cli.main(["--yes"], console=console(), deps=make_deps(rec), on_step=steps) == 0
    assert [s for s, st, _ in steps.calls if st == "start"] == list(INSTALL_STEPS)
    ended = [s for s, st, _ in steps.calls if st != "start"]
    assert ended == list(INSTALL_STEPS)  # each frame closes once, before the next opens


def test_failed_step_emits_failed_and_stops():
    rec, steps = Recorder(state=FRESH, fail_at="docker"), StepRecorder()
    assert cli.main(["--yes"], console=console(), deps=make_deps(rec), on_step=steps) == 1
    assert ("docker", "failed", "EMB-31") in steps.calls
    started = [s for s, st, _ in steps.calls if st == "start"]
    assert started == ["check", "docker"]


def test_proposed_step_emits_waiting():
    rec, steps = Recorder(state=FRESH), StepRecorder()
    cli.main(["--yes"], console=console(), deps=_proposing_deps(rec), on_step=steps)
    assert ("updates", "waiting", "schedule-install") in steps.calls
    assert ("updates", "done", None) not in steps.calls


def test_update_emits_update_steps():
    from installer.engine.progress import UPDATE_STEPS

    rec, steps = Recorder(state=ALL_GOOD), StepRecorder()
    assert cli.main(["--update"], console=console(), deps=make_deps(rec), on_step=steps) == 0
    assert [s for s, st, _ in steps.calls if st == "start"] == list(UPDATE_STEPS)


def test_no_on_step_prints_the_same():
    a, b = StepRecorder(), None
    out = []
    for cb in (a, b):
        con = console()
        cli.main(["--yes"], console=con, deps=make_deps(Recorder(state=FRESH)), on_step=cb)
        out.append(con.file.getvalue())
    assert out[0] == out[1]


def _proposing_deps(rec):
    """Deps whose ``propose`` queues for real: it returns a proposal id."""
    deps = make_deps(rec)
    deps["propose"] = lambda kind, params, why: rec.proposed.append(kind) or f"id-{kind}"
    return deps


def _release_import(kind="release-add"):
    doc = {"outcomes": [], "proposals": [{"kind": kind, "release": "brazil", "why": "w"}]}
    return {"mode": "releases", "applied": 0, "cursor": None, "releases": doc}


def test_graph_step_emits_waiting_for_a_release_proposal():
    for argv, state in ((["--yes"], FRESH), (["--update"], ALL_GOOD)):
        rec, steps = Recorder(state=state), StepRecorder()
        deps = _proposing_deps(rec)
        deps["run_import"] = rec.step("import", _release_import())
        cli.main(argv, console=console(), deps=deps, on_step=steps)
        assert ("graph", "waiting", "release-add") in steps.calls
        assert ("graph", "done", None) not in steps.calls


def test_command_step_emits_waiting_for_a_path_entry_proposal():
    for argv, state in ((["--yes"], FRESH), (["--update"], ALL_GOOD)):
        rec, steps = Recorder(state=state), StepRecorder()
        deps = _proposing_deps(rec)
        deps["offer_path_entry"] = lambda console, assume_yes, input_fn: "pending-unattended"
        cli.main(argv, console=console(), deps=deps, on_step=steps)
        assert ("command", "waiting", "path-entry") in steps.calls


def test_update_updates_step_emits_waiting_when_it_proposes_the_schedule():
    rec, steps = Recorder(state=ALL_GOOD), StepRecorder()
    cli.main(["--update"], console=console(), deps=_proposing_deps(rec), on_step=steps)
    assert ("updates", "waiting", "schedule-install") in steps.calls


def test_nothing_queued_means_done_not_waiting():
    rec, steps = Recorder(state=FRESH), StepRecorder()
    deps = make_deps(rec)  # propose returns None: already in place or refused
    deps["offer_path_entry"] = lambda console, assume_yes, input_fn: "pending-unattended"
    cli.main(["--yes"], console=console(), deps=deps, on_step=steps)
    assert ("command", "done", None) in steps.calls
    assert ("updates", "done", None) in steps.calls


def test_the_production_preflight_knows_its_own_starting_container(tmp_path, monkeypatch):
    """Port 8100 accepts and resets while the search model downloads: compose says whose it is."""

    from installer import preflight
    from installer.runner import RunResult
    from tests.installer.conftest import FakeRun

    class Compose(FakeRun):
        def __call__(self, cmd, **kwargs):
            super().__call__(cmd, **kwargs)
            return RunResult(0, "embed\n" if "ps" in cmd else "", "")

    def reset(_url, timeout=5):
        raise ConnectionResetError

    monkeypatch.setattr(preflight, "_default_connect", lambda port: port == 8100)
    monkeypatch.setattr(cli.runner, "http_get", reset)
    run = Compose()
    rows = cli._production_deps(tmp_path, SimpleNamespace(), run)["run_preflight"](None)
    assert next(r for r in rows if r.name == "port 8100").ok
    asked = next(c for c in run.calls if "ps" in c["cmd"])
    assert asked["cwd"] == tmp_path / "consumer"


# --- after the install folder was moved (--moved) ---------------------------------------


def _moved(rec, **deps):
    out = io.StringIO()
    code = cli.main(
        ["--moved"],
        console=Console(file=out, force_terminal=False, width=200),
        deps={**make_deps(rec), **deps},
        input_fn=lambda: pytest.fail("a move asks nothing"),
    )
    return code, out.getvalue()


def test_moved_points_everything_at_this_folder_and_does_nothing_else():
    rec = Recorder()
    code, said = _moved(rec, cron_present=lambda: True)
    assert code == 0
    assert "claude_wiring" in rec.order and "refresh_cron" in rec.order
    assert rec.shim_calls and rec.order[-1] == "record_install"
    # No download, no containers, no question: that is what an update is for.
    assert not {"git_pull", "import", "compose", "preflight", "install_cron"} & set(rec.order)
    assert "Claude Code" in said and "Nightly updates" in said


def test_moved_leaves_out_what_this_install_never_had():
    rec = Recorder()
    code, said = _moved(
        rec, ensure_claude_wiring=lambda _c: WiringResult("absent", "not-run", "not-offered")
    )
    assert code == 0
    assert "refresh_cron" not in rec.order
    assert "Claude" not in said and "Nightly" not in said


def test_moved_says_what_it_could_not_point_here():
    rec = Recorder()
    code, said = _moved(
        rec,
        ensure_claude_wiring=lambda _c: WiringResult("present", "password", "not-offered"),
        cron_present=lambda: True,
        refresh_cron=lambda _c: "failed",
        write_shim=lambda: "foreign",
    )
    assert code == 1
    assert said.count("✗") == 3 and "embeddington update" in said


@pytest.mark.parametrize("status", ["connected 2026-12-23T10:00:00Z", "wired, never connected"])
def test_moved_says_how_to_bring_claude_desktop_along(status):
    """Desktop's settings change only with a person's yes, so this names the command."""
    code, said = _moved(Recorder(), desktop_before_move=lambda: status)
    assert code == 0 and "embeddington-setup --desktop" in said
    assert "--desktop" not in _moved(Recorder(), desktop_before_move=lambda: "not wired")[1]


def test_a_moved_install_knows_that_desktop_connected_to_the_old_folder(tmp_path, monkeypatch):
    """The record names the old folder, so by this folder's name Desktop isn't connected."""
    from installer import desktop, install_record, mcp_clients

    old, new, home = tmp_path / "old", tmp_path / "new", tmp_path / "home"
    old.mkdir()
    (home / desktop.CONFIG_RELPATH).parent.mkdir(parents=True)
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    install_record.record_install_path(old)
    mcp_clients.record_client("claude-ai", "1", server=str(old.resolve()))
    old.rename(new)

    args = cli._build_parser().parse_args(["--moved"])
    deps = cli._production_deps(new, args, lambda *_a, **_k: pytest.fail("runs nothing"))
    assert deps["desktop_status"]() == "not wired"
    assert deps["desktop_before_move"]().startswith("connected ")
    assert deps["desktop_server"]() is None

    install_record.pointer_path().unlink()  # with no old folder on record, this one's answer
    assert deps["desktop_before_move"]() == "not wired"


def test_desktops_entry_for_the_old_folder_is_ours_before_the_move_only(tmp_path, monkeypatch):
    from installer import desktop, install_record

    old, new, home = tmp_path / "old", tmp_path / "new", tmp_path / "home"
    old.mkdir()
    config = home / desktop.CONFIG_RELPATH
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps({"mcpServers": {"embeddington-local": desktop.desktop_entry(old, home=home)}})
    )
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    install_record.record_install_path(old)
    old.rename(new)

    args = cli._build_parser().parse_args(["--moved"])
    deps = cli._production_deps(new, args, lambda *_a, **_k: pytest.fail("runs nothing"))
    assert deps["desktop_before_move"]() == "wired, never connected"
    [(_name, ok, said)] = cli._desktop_rows(deps)
    assert ok and said == "not wired (optional) — to add it: embeddington-setup --desktop"


def test_the_update_syncs_the_environment_through_its_python(tmp_path, monkeypatch):
    """.venv/bin/pip starts with the path the folder had when it was made."""
    from installer.runner import RunResult

    calls = []
    monkeypatch.setattr(cli.runner, "run", None)  # nothing real may run here
    args = cli._build_parser().parse_args([])
    deps = cli._production_deps(
        tmp_path,
        args,
        lambda argv, **_k: calls.append(argv) or RunResult(0, "", ""),
        lambda _t: None,
    )
    deps["resync_venv"](None)
    assert calls[-1][:4] == [str(tmp_path / ".venv/bin/python"), "-P", "-m", "pip"]


def test_moved_prints_commands_that_survive_a_long_folder_name(monkeypatch):
    """In one piece whatever the window's width, quoted, and with no markup read into them."""
    root = Path("/srv/my tools [old]/a folder with quite a long name indeed/embeddington")
    monkeypatch.setattr(cli, "_repo_root", lambda: root)
    out = io.StringIO()
    deps = {**make_deps(Recorder()), "write_shim": lambda: "failed"}
    deps["desktop_before_move"] = lambda: "wired, never connected"
    console = Console(file=out, force_terminal=False, width=60)
    assert cli.main(["--moved"], console=console, deps=deps) == 1
    assert f"embeddington now lives in {root}." in out.getvalue()
    assert f"'{root}/.venv/bin/embeddington' update" in out.getvalue()
    assert f"'{root}/.venv/bin/embeddington-setup' --desktop" in out.getvalue()


def test_a_moved_install_ends_up_with_nothing_on_the_old_path(tmp_path, monkeypatch):
    """The real steps behind --moved, on a crontab, a `claude` and a home that are stand-ins:
    everything that held the old folder holds the new one."""
    from installer import claude_step, cron, install_record, path_shim
    from installer.runner import RunResult

    old, new, home = tmp_path / "old", tmp_path / "my tools" / "embeddington", tmp_path / "home"
    new.mkdir(parents=True)
    home.mkdir()
    # An older machine's PATH, so the job's line doesn't depend on this one's docker.
    machine = {"crontab": cron.cron_line(old, which=lambda _n: None) + "\n", "claude": str(old)}

    def run(argv, **kwargs):
        if argv[:2] == ["crontab", "-l"]:
            return RunResult(0, machine["crontab"], "")
        if argv[0] == "crontab":
            text = kwargs.get("input") or kwargs.get("input_text")
            machine["crontab"] = text if text is not None else Path(argv[-1]).read_text()
        if argv[:3] == ["claude", "mcp", "remove"]:
            machine["claude"] = ""
        if argv[:3] == ["claude", "mcp", "add"]:
            machine["claude"] = " ".join(map(str, argv))
        return RunResult(0, "", "")

    path_shim.write_shim(old, home)
    install_record.record_install_path(old, env={}, home=home)
    monkeypatch.setattr(cli, "_repo_root", lambda: new)
    code, said = _moved(
        Recorder(),
        ensure_claude_wiring=lambda _c: WiringResult(
            "present", "verified", claude_step.refresh_user_scope(run, new)
        ),
        cron_present=lambda: cron.cron_line_present(run),
        refresh_cron=lambda _c: cron.refresh_cron_line(run, new),
        write_shim=lambda: path_shim.write_shim(new, home),
        record_install_path=lambda: install_record.record_install_path(new, env={}, home=home),
    )
    assert code == 0, said
    machine["command"] = path_shim.shim_path(home).read_text()
    machine["record"] = install_record.pointer_path(env={}, home=home).read_text()
    for where, text in machine.items():
        assert str(new) in text and str(old) not in text, (where, text)


# ---- who can connect --------------------------------------------------------------------


def test_an_update_ends_with_the_notice_about_the_ports():
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["network_notice"] = lambda: "Only this computer can connect now. [on]"
    con = console()
    args = cli._build_parser().parse_args(["--yes"])
    cli._update_flow(con, deps, args, lambda: "")
    assert "Only this computer can connect now. [on]" in " ".join(con.file.getvalue().split())


@pytest.mark.parametrize(
    ("line", "is_open", "ok", "said"),
    [
        ("", False, True, "only this computer can connect"),
        ("EMBEDDINGTON_BIND_ADDRESS=0.0.0.0\n", True, True, "other computers can connect"),
        ("", True, False, "embeddington start"),
    ],
)
def test_the_doctor_says_who_can_connect(tmp_path, monkeypatch, line, is_open, ok, said):
    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARY\n" + line)
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path)
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["network_open"] = lambda: is_open
    _results, rows, _healthy = cli._doctor_rows(deps)
    row = next(r for r in rows if r[0] == "network")
    assert row[1] is ok and said in row[2]


def test_the_doctor_leaves_the_row_out_when_compose_cannot_say():
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["network_open"] = lambda: None
    assert all(r[0] != "network" for r in cli._doctor_rows(deps)[1])


KEY = "QDRANT__SERVICE__API_KEY"


@pytest.mark.parametrize("made", [True, False])
@pytest.mark.parametrize("flow", ["update", "start"])
def test_the_run_that_gives_qdrant_a_key_says_so(flow, made):
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["compose_up"] = lambda _console: made
    told = []
    con = console()
    deps["key_note_told"] = lambda: told.append(KEY in con.file.getvalue())
    args = cli._build_parser().parse_args(["--yes"])
    (cli._update_flow if flow == "update" else cli._start_flow)(con, deps, args, lambda: "")
    said = " ".join(con.file.getvalue().split())
    assert ("Qdrant asks for a key now" in said) is made
    assert (KEY in said) is made and told == [True] * made


def test_the_desktop_receipt_is_true_for_an_added_entry_and_for_a_changed_one():
    """The config route adds our entry, or points one from another folder here."""
    said = [
        cli._desktop_detail(DesktopResult(route, connected))
        for route, connected in (("config", True), ("config", False), ("manual", False))
    ]
    assert said == [
        "connected (through its config file)",
        "in its config file — restart Claude Desktop to load it",
        "not wired — to do it by hand, follow the steps above",
    ]


def _not_moved(deps):
    error = errors.SetupError("EMB-51", "Moving the MCP server failed.", "Run pip.")
    deps["mcp_deps_installed"] = lambda: False
    deps["ensure_claude_wiring"] = lambda _c: WiringResult(
        "failed", "not-run", "not-offered", error=error
    )


@pytest.mark.parametrize("stops", [False, True])
def test_an_update_that_cannot_move_the_claude_server_warns_with_its_receipt(stops):
    con = Console(record=True, width=200)
    deps = make_deps(Recorder(state=ALL_GOOD))
    _not_moved(deps)
    if stops:

        def stop():
            raise errors.SetupError("EMB-99", "The end.", "Again.")

        deps["record_install_path"] = stop
    assert cli.main([], console=con, deps=deps, input_fn=lambda: "u") == (1 if stops else 0)
    text = con.export_text()
    assert text.count("! EMB-51") == 1 and "✗ EMB-51" not in text
    [entry] = history.read(cli._state_dir())
    assert entry["warnings"] == ["EMB-51"]
    if not stops:
        assert text.index("see EMB-51 below") < text.index("! EMB-51")
        assert (entry["ok"], entry["code"]) == (True, None)


def test_a_new_folder_still_shows_why_the_claude_server_was_not_moved():
    con = Console(record=True, width=200)
    deps = make_deps(Recorder(state=ALL_GOOD))
    _not_moved(deps)
    assert cli._moved_flow(con, deps) == 1
    assert "✗ EMB-51" in con.export_text()


# --- a release whose data is gone from the stores (#266) --------------------------------


def test_the_doctor_names_the_releases_that_are_gone():
    held = replace(ALL_GOOD, release_install=True, releases_held=("brazil", "zurich"))
    rows, healthy = _doctor_rows_of(held)
    assert rows["stores"] == (True, "populated") and healthy
    rows, healthy = _doctor_rows_of(replace(held, releases_emptied=("zurich",)))
    ok, detail = rows["stores"]
    assert not ok and "zurich" in detail and "embeddington update" in detail and not healthy
    rows, healthy = _doctor_rows_of(replace(held, releases_emptied=None))
    assert not rows["stores"][0] and "couldn't be checked" in rows["stores"][1] and not healthy
    assert "gone" not in rows["stores"][1]


def _at_a_terminal(monkeypatch, there):
    from installer.engine import levels

    monkeypatch.setattr(levels, "is_interactive", lambda *_a: there)


@pytest.mark.parametrize(
    ("argv", "env", "terminal", "fills"),
    [
        (["--yes"], {}, False, False),  # the nightly update
        (["--yes"], {"CLAUDECODE": "1"}, False, False),
        (["--update", "--yes"], {}, False, False),  # a script's `embeddington update`
        (["--update", "--yes"], {"CLAUDECODE": "1"}, True, False),
        (["--update"], {}, True, True),
        (["--update", "--yes"], {"EMBEDDINGTON_ACTOR": "app"}, False, True),  # Update now
        (["--yes"], {}, True, True),
        (["--repair", "--yes"], {}, False, True),
        (["--repair", "--yes"], {"CLAUDECODE": "1"}, False, True),
    ],
)
@pytest.mark.parametrize("populated", [True, False])
def test_only_a_run_a_person_asked_for_fills_a_release_again(
    monkeypatch, argv, env, terminal, fills, populated
):
    """With nothing left in the stores the nightly update goes the install's way (`main`)."""
    for name in ("CLAUDECODE", "EMBEDDINGTON_ACTOR"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _at_a_terminal(monkeypatch, terminal)
    state = replace(ALL_GOOD, stores_populated=populated, stores_read=True)
    rec, asked = Recorder(state=state), []
    deps = make_deps(rec)
    real = deps["run_import"]

    def run_import(*args, **how):
        asked.append(how.get("refill"))
        return real(*args, **how)

    deps["run_import"] = run_import
    cli.main(argv, console=console(), deps=deps, input_fn=lambda: "")
    assert asked == [fills]


def _gone_import(*names):
    card = errors.SetupError("EMB-44", "The data of brazil is gone.", "Repair it.")
    rows = [
        {"release": name, "outcome": "failed", "applied": 0, "mode": "pinned", "repeats": 1}
        | {"emptied": True, "card": card}
        for name in names
    ]
    why = [{"kind": "release-readd", "release": n, "why": "it is gone"} for n in names]
    doc = {"outcomes": rows, "proposals": why, "warnings": [], "pruned": []}
    return {"mode": "releases", "applied": 0, "cursor": None, "baseline": None, "releases": doc}


@pytest.mark.parametrize("populated", [True, False])
def test_a_nightly_update_reports_a_release_that_is_gone_once_and_proposes_it(
    monkeypatch, populated
):
    monkeypatch.setattr(cli.time, "sleep", lambda _s: pytest.fail("the stores aren't settling"))
    rec = Recorder(state=replace(ALL_GOOD, stores_populated=populated, stores_read=True))
    deps = make_deps(rec)
    deps["run_import"] = rec.step("import", _gone_import("brazil"))
    told = []

    def proof(_console, *, reported=()):
        told.append(reported)
        return (0, 0)

    deps["proof_of_life"] = proof
    out = console()
    assert cli.main(["--yes"], console=out, deps=deps, input_fn=lambda: "") == 1
    assert told == [("brazil",)] and rec.order.count("import") == 1
    assert ("release-readd", {"release": "brazil"}, "it is gone") in rec.proposed
    text = out.file.getvalue()
    assert "brazil: failed" in text and text.count("EMB-44") == 1
    assert "real graph" not in text


def test_the_receipt_says_that_a_release_was_filled_again():
    row = {"release": "brazil", "outcome": "refilled", "applied": 0, "mode": "pinned"}
    assert cli._release_line(row) == (
        "brazil: its data was gone or incomplete, so it was downloaded again (pinned)"
    )


# --- WSL2: the Windows drive counts (#215) ----------------------------------------------


@pytest.fixture
def small_wsl2(monkeypatch):
    """The real deps' WSL2, with 2 GB free on Windows' drive. Its `run` plays Docker's data too."""
    from installer.engine import context

    played = small_drive(monkeypatch)
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    monkeypatch.setenv("WSL_DISTRO_NAME", ENV["WSL_DISTRO_NAME"])

    def run(cmd, **how):
        if cmd[0].endswith("powershell.exe"):
            return played(cmd, **how)
        return RunResult(0, "Docker Root Dir: /\n" if cmd[:2] == ["docker", "info"] else "", "")

    run.windows = played
    return run


def test_the_real_deps_count_the_windows_drive(tmp_path, monkeypatch, small_wsl2):
    monkeypatch.setattr("installer.preflight._default_connect", lambda _port: False)
    deps = cli._production_deps(tmp_path, SimpleNamespace(), small_wsl2)
    disk = next(row for row in deps["run_preflight"](None) if row.name == "disk")
    assert not disk.ok and "2 GB free on the Windows drive" in disk.detail

    st = deps["detect_state"](None)
    assert st.container_free_bytes == 2 * 2**30 and st.container_free_on_windows
    ok, detail = _doctor_rows_of(
        replace(
            ALL_GOOD,
            container_free_bytes=st.container_free_bytes,
            container_free_on_windows=st.container_free_on_windows,
        ),
        largest_release_disk=lambda: 2_500_000_000,
    )[0]["store disk"]
    assert ok is False and detail.startswith("only 2.1 GB free on the Windows drive, where the ")


ASKING = "Asking Windows how much disk space is free."


@pytest.mark.parametrize("docker", [True, False])
def test_an_install_in_wsl2_says_once_that_it_asks_windows(
    tmp_path, monkeypatch, small_wsl2, docker
):
    """Before the first question, which can wait. Without Docker that is the first check's."""
    monkeypatch.setattr("installer.preflight._default_connect", lambda _port: False)
    said_before = []
    out = Console(file=io.StringIO(), width=200)

    def run(cmd, **how):
        if cmd[0].endswith("powershell.exe"):
            said_before.append(out.file.getvalue())
        if cmd[0] == "docker" and not docker:
            return RunResult(127, "", "")
        return small_wsl2(cmd, **how)

    deps = cli._production_deps(tmp_path, SimpleNamespace(), run)
    deps["detect_state"](out)
    assert bool(said_before) is docker
    deps["run_preflight"](out)
    deps["detect_state"](out)
    assert out.file.getvalue().count(ASKING) == 1
    assert ASKING in said_before[0]


def test_a_data_folder_that_isnt_in_this_linux_leaves_the_line_for_the_real_question(
    tmp_path, monkeypatch, small_wsl2
):
    """Docker Desktop keeps its data elsewhere, so Windows isn't asked about that folder."""
    monkeypatch.setattr("installer.preflight._default_connect", lambda _port: False)
    here = cli.shutil.disk_usage("/")

    def usage(path):
        if path == "/":  # what `docker info` names
            raise FileNotFoundError(path)
        return here

    monkeypatch.setattr(cli.shutil, "disk_usage", usage)
    out = console()
    deps = cli._production_deps(tmp_path, SimpleNamespace(), small_wsl2)
    deps["detect_state"](out)
    assert out.file.getvalue() == "" and not small_wsl2.windows.calls
    deps["run_preflight"](out)
    assert out.file.getvalue().count(ASKING) == 1 and len(small_wsl2.windows.calls) == 1


def test_nothing_is_said_of_windows_elsewhere_or_without_a_console(
    tmp_path, monkeypatch, small_wsl2
):
    """`check` has a line of its own, and its JSON has nothing around it."""
    from installer.engine import context

    monkeypatch.setattr("installer.preflight._default_connect", lambda _port: False)
    deps = cli._production_deps(tmp_path, SimpleNamespace(), small_wsl2)
    deps["detect_state"](None)
    deps["run_preflight"](None)
    monkeypatch.setattr(context, "this_platform", lambda: "linux")
    out = console()
    deps = cli._production_deps(tmp_path, SimpleNamespace(), small_wsl2)
    deps["detect_state"](out)
    deps["run_preflight"](out)
    assert out.file.getvalue() == ""


def test_the_status_document_does_not_ask_windows_for_a_number_it_does_not_show(
    tmp_path, small_wsl2
):
    """The app reads it at every refresh."""
    from installer.engine import reading

    deps = cli._production_deps(
        tmp_path,
        SimpleNamespace(),
        small_wsl2,
        reading=SimpleNamespace(store_seconds=reading.STORE_SECONDS, count=lambda ask: ask),
    )
    deps["detect_state"](None)
    assert not small_wsl2.windows.calls
