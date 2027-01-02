"""stop, update --json, start --json, and the one-document rule across every JSON verb.

Every ``--json`` verb prints exactly one JSON document on stdout, whatever its steps do:
print, stream a child's output, raise a SetupError, or raise something nobody expected.
"""

import dataclasses
import json
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from installer import background, cli, command, docker_probe, path_shim, stack, status
from installer.claude_step import WiringResult
from installer.docker_probe import Runtime
from installer.engine import appliers, bundle, cards, code_news, pending, plan, settings, verbs
from installer.engine.context import EngineContext
from installer.errors import SetupError
from installer.runner import RunResult
from installer.windows_claude import Refreshed
from tests.installer.conftest import FakeRun
from tests.installer.engine.test_apply import _release_update
from tests.installer.test_cli import ALL_GOOD, Recorder, make_deps

CANARY = "CANARY-secret-words"
UBUNTU = 'ID=ubuntu\nID_LIKE=debian\nVERSION_ID="24.04"\n'
STATUS_KEYS = {
    "schema",
    "install_path",
    "version",
    "stack",
    "updates",
    "claude",
    "fix",
    "notices",
    "run",
}
RESULT_KEYS = {"schema", "kind", "ok", "exit_code", "errors", "pending", "status"}
LONG_AGO = datetime(2020, 1, 1, 12, 0, tzinfo=timezone.utc)


class StreamingRun(FakeRun):
    """A FakeRun that writes to stdout, as a streamed child process does."""

    def __call__(self, cmd, **kwargs):
        print(f"streamed output of {' '.join(cmd)}")
        return super().__call__(cmd, **kwargs)


def noisy(deps):
    """Wrap every step so it prints to stdout before it runs."""

    def wrap(name, fn):
        def inner(*args, **kwargs):
            print(f"step {name} says hello")
            return fn(*args, **kwargs)

        return inner

    return {k: wrap(k, v) if callable(v) else v for k, v in deps.items()}


@pytest.fixture
def machine(ctx_factory, tmp_path, monkeypatch):
    """An EngineContext on fakes that ``command.main`` picks up, plus the wizard's stubs."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.setattr(appliers, "_read_os_release", lambda: UBUNTU)
    runtime = Runtime(
        "orbstack", "/bin/docker", "orbstack", True, True, 40, "27.1.1", "2.29.0", True, ""
    )  # fmt: skip
    monkeypatch.setattr(plan, "find_runtimes", lambda _ctx: [runtime])
    monkeypatch.setattr(docker_probe, "find_runtimes", lambda _ctx: [runtime])

    def make(*, run=None, now=LONG_AGO, state=ALL_GOOD, **kw):
        ctx = ctx_factory(run=run or FakeRun(), now=now, **kw)
        mine = str(tmp_path)
        ctx = dataclasses.replace(
            ctx, exists=lambda p: str(p).startswith(mine) and Path(p).exists()
        )
        monkeypatch.setattr(EngineContext, "production", classmethod(lambda cls, *a, **k: ctx))
        rec = Recorder(state=state)
        deps = make_deps(rec)
        queue = cli._ProposalQueue(lambda: ctx)
        deps["propose"], deps["waiting"] = queue.propose, queue.waiting
        deps["install_cron"] = rec.step("install_cron", "installed")
        deps["offer_path_entry"] = lambda console, assume_yes, input_fn: "on-path"
        return SimpleNamespace(ctx=ctx, rec=rec, deps=deps)

    return make


def run_json(argv, deps, capfd):
    """Run ``embeddington <argv>``; return (exit code, parsed stdout, stderr text)."""
    code = command.main(argv, deps=deps, input_fn=lambda *_: "")
    out, err = capfd.readouterr()
    return code, json.loads(out), err


# --- stop ---------------------------------------------------------------------------------


def test_stop_runs_compose_stop_and_reports_status(machine, capfd):
    m = machine()
    code, doc, _ = run_json(["stop", "--json"], m.deps, capfd)
    assert code == 0
    assert (doc["schema"], doc["kind"], doc["ok"]) == (1, "stop-result", True)
    assert set(doc["status"]) == STATUS_KEYS
    [call] = [c for c in m.ctx.run.calls if c["cmd"][:3] == ["docker", "compose", "stop"]]
    assert call["cmd"] == ["docker", "compose", "stop"]
    assert call["cwd"] == m.ctx.repo_root / "consumer"


def test_stop_without_json_says_what_happened_in_words(machine, capsys):
    m = machine()
    assert command.main(["stop"], deps=m.deps) == 0
    said = m.ctx.console.file.getvalue()
    assert "stopped" in said.lower() and "data" in said.lower()
    assert capsys.readouterr().out == ""


def test_stop_failure_is_emb35_with_evidence(machine, capfd):
    m = machine(run=FakeRun([RunResult(1, "", f"cannot reach daemon {CANARY}")]))
    code, doc, _ = run_json(["stop", "--json"], m.deps, capfd)
    assert code == 1
    assert (doc["schema"], doc["kind"]) == (1, "stop-result")
    err = doc["error"]
    assert err["code"] == "EMB-35"
    assert err["evidence"]["command"] == "docker compose stop"
    assert err["evidence"]["exit_code"] == 1
    assert "cannot reach daemon" in err["evidence"]["output_tail"]
    assert cards.recent_cards(m.ctx.state_dir())[0]["code"] == "EMB-35"


def _journal(m):
    from installer import runlog

    return runlog.log_path(m.ctx.state_dir()).read_text()


@pytest.mark.parametrize("flag", [[], ["--json"]])
def test_stop_writes_the_command_and_outcome_to_the_run_journal(machine, capfd, flag):
    m = machine()
    assert command.main(["stop", *flag], deps=m.deps) == 0
    capfd.readouterr()
    text = _journal(m)
    assert "docker compose stop  rc=0" in text
    assert "stopped" in text.lower()


def test_a_failing_stop_is_in_the_run_journal(machine, capfd):
    m = machine(run=FakeRun([RunResult(1, "", "cannot reach daemon")]))
    assert command.main(["stop", "--json"], deps=m.deps) == 1
    capfd.readouterr()
    text = _journal(m)
    assert "docker compose stop  rc=1" in text and "EMB-35" in text


def test_a_failing_stop_journals_through_the_password_redactor(machine, capfd):
    """stop_verb's wiring: compose's own words reach run.log with the password blanked."""
    said = f"cannot reach daemon {CANARY} at https://ci:CANARYTOKEN@host/"
    m = machine(run=FakeRun([RunResult(1, "", said)]), env={"ARANGO_ROOT_PASSWORD": ""})
    (m.ctx.repo_root / "consumer").mkdir(parents=True)
    (m.ctx.repo_root / "consumer" / ".env").write_text(f"ARANGO_ROOT_PASSWORD={CANARY}\n")
    assert command.main(["stop"], deps=m.deps) == 1
    capfd.readouterr()
    text = _journal(m)
    assert "docker compose stop  rc=1" in text and "cannot reach daemon" in text
    assert CANARY not in text and "CANARYTOKEN" not in text


def test_compose_stop_redacts_known_passwords_from_evidence(tmp_path):
    (tmp_path / ".env").write_text(f"ARANGO_ROOT_PASSWORD={CANARY}\n")
    bad = FakeRun([RunResult(1, f"stopping with {CANARY}", "")])
    with pytest.raises(SetupError) as exc:
        stack.compose_stop(bad, tmp_path)
    assert exc.value.code == "EMB-35"
    assert CANARY not in exc.value.evidence.output_tail


# --- update and start --json --------------------------------------------------------------


@pytest.mark.parametrize("verb", ["update", "start"])
def test_update_json_result_shape(machine, capfd, verb):
    m = machine()
    code, doc, err = run_json([verb, "--json", "--yes"], m.deps, capfd)
    assert code == 0
    assert set(doc) == RESULT_KEYS | {"receipt"} | ({"warnings"} if verb == "update" else set())
    assert (doc["schema"], doc["kind"]) == (1, f"{verb}-result")
    assert doc["ok"] is True and doc["exit_code"] == 0 and doc["errors"] == []
    assert set(doc["status"]) == STATUS_KEYS
    assert all(set(entry) == {"id", "title"} for entry in doc["pending"])
    assert m.ctx.console.file.getvalue()  # the flow's own words went to the stderr console


def test_update_json_lists_this_runs_errors_and_pending(machine, capfd):
    m = machine(now=datetime(2026, 12, 5, 12, 0, 0, 900_000, tzinfo=timezone.utc))
    state = m.ctx.state_dir()
    old = SetupError("EMB-41", "an older failure", "retry")
    first_second = SetupError("EMB-42", "failed in the first second", "retry")
    cards.record(state, old, flow="update", at="2026-12-05T11:59:59+00:00")
    pending.propose(m.ctx, "path-entry", {}, why="because")

    healthy = m.deps["detect_state"]
    calls = []

    def fail_in_first_second(console):
        if calls:  # the status afterwards reads the state again; that read works
            return healthy(console)
        calls.append(1)
        cards.record(state, first_second, flow="update", at="2026-12-05T12:00:00+00:00")
        raise SetupError("EMB-31", "compose went wrong", "fix it")

    m.deps["detect_state"] = fail_in_first_second
    code, doc, _ = run_json(["update", "--json", "--yes"], m.deps, capfd)
    assert code == doc["exit_code"] == 1 and doc["ok"] is False
    codes = [e["code"] for e in doc["errors"]]
    assert "EMB-42" in codes and "EMB-31" in codes and "EMB-41" not in codes
    [entry] = doc["pending"]
    assert set(entry) == {"id", "title"} and entry["title"]


def _another_run_was_refused(state_dir):
    """What a second update leaves in the journal when the first still holds the lock."""
    script = (
        "import sys; from installer.engine import cards; from installer.errors import SetupError;"
        "cards.record(sys.argv[1], SetupError('EMB-94', 'another run', 'wait'), flow='update')"
    )
    subprocess.run([sys.executable, "-c", script, str(state_dir)], cwd=ROOT, check=True)


def test_an_update_does_not_report_the_error_of_another_run(machine, capfd):
    """Somebody started a second one meanwhile. That one failed; this one did its work."""
    m = machine()
    state = m.ctx.state_dir()
    m.deps["run_import"] = lambda *_a, **_k: (
        _another_run_was_refused(state) or {"mode": "diffs", "applied": 0}
    )
    code, doc, _ = run_json(["update", "--json", "--yes"], m.deps, capfd)
    assert [c["code"] for c in cards.recent_cards(state)] == ["EMB-94"]
    assert (code, doc["ok"], doc["errors"]) == (0, True, [])


def test_an_update_reports_its_own_error_beside_that_of_another_run(machine, capfd):
    m = machine()
    state = m.ctx.state_dir()

    def fail(*_a, **_k):
        _another_run_was_refused(state)
        raise SetupError("EMB-41", "the import went wrong", "retry")

    m.deps["run_import"] = fail
    code, doc, _ = run_json(["update", "--json", "--yes"], m.deps, capfd)
    assert (code, [e["code"] for e in doc["errors"]]) == (1, ["EMB-41"])
    [error] = doc["errors"]
    assert error == next(c for c in cards.recent_cards(state) if c["code"] == "EMB-41")
    assert len(cards.recent_cards(state)) == 2


# --- the update's receipt ------------------------------------------------------------------

CURRENT = WiringResult("present", "verified", "current")


def _update(m, capfd):
    return run_json(["update", "--json", "--yes"], m.deps, capfd)[:2]


def test_a_quiet_updates_receipt_says_that_all_is_current(machine, capfd):
    m = machine()
    m.deps["run_import"] = lambda *_a, **_k: {"mode": "diffs", "applied": 0}
    m.deps["ensure_claude_wiring"] = lambda _console: CURRENT
    m.deps["cron_present"] = lambda: True
    code, doc = _update(m, capfd)
    assert code == 0
    assert doc["receipt"] == [
        "Data:     already current — 152,194 vectors · 41,000 entities",
        "Stack, index, and settings already current.",
        "Claude tools: server answered and lists every tool",
        "Command:   embeddington status | update | start | check",
    ]


def test_an_update_that_could_not_get_the_new_code_says_so_first(machine, capfd):
    """Without it the receipt is a quiet update's, though the code is stuck for good."""
    m = machine()
    m.deps["run_import"] = lambda *_a, **_k: {"mode": "diffs", "applied": 0}
    m.deps["git_pull"] = lambda _console: RunResult(1, "", "Not possible to fast-forward")
    code, doc = _update(m, capfd)
    line = "git pull failed (local changes?) — updating what I can."
    assert doc["receipt"][0] == line and doc["receipt"][1].startswith("Data:")
    # The rest is as before: the data is current, so the run went well, and it says it once.
    assert (code, doc["ok"], doc["errors"]) == (0, True, [])
    assert m.ctx.console.file.getvalue().count(line) == 1


_NOT_RESYNCED = (
    "Dependency re-sync failed — data update continues; re-run the installer if the wizard "
    "misbehaves."
)
_SERVER_NOT_RESYNCED = (
    "Couldn't update the Claude server's dependencies — the graph is unaffected; re-run and "
    "choose Repair to retry."
)


@pytest.mark.parametrize(
    ("changed", "lines"),
    [
        (["pyproject.toml"], [_NOT_RESYNCED]),
        (["mcp/requirements.txt"], [_SERVER_NOT_RESYNCED]),
        (["pyproject.toml", "mcp/requirements.txt"], [_NOT_RESYNCED, _SERVER_NOT_RESYNCED]),
    ],
    ids=["its-own", "the-claude-servers", "both"],
)
def test_an_update_that_could_not_refresh_packages_says_which_first(machine, capfd, changed, lines):
    """New code with old packages can misbehave, and the rest of the receipt sounds fine."""
    m = machine()
    m.deps["run_import"] = lambda *_a, **_k: {"mode": "diffs", "applied": 0}
    m.deps["git_changed_files"] = lambda _pre: changed
    m.deps["mcp_deps_installed"] = lambda: True
    m.deps["resync_venv"] = lambda _console: RunResult(1, "", "no")
    m.deps["resync_mcp_deps"] = lambda _console: "failed"
    code, doc = _update(m, capfd)
    assert doc["receipt"][: len(lines)] == lines
    assert doc["receipt"][len(lines)].startswith("Data:")
    assert (code, doc["ok"], doc["errors"]) == (0, True, [])
    # Printed as before: once, and where it happened, ahead of the first heading.
    said = " ".join(m.ctx.console.file.getvalue().split())
    for line in lines:
        assert said.count(line) == 1 and said.index(line) < said.index("Local stack")


def test_an_update_that_refreshed_its_packages_has_no_such_line(machine, capfd):
    m = machine()
    m.deps["git_changed_files"] = lambda _pre: ["pyproject.toml", "mcp/requirements.txt"]
    m.deps["mcp_deps_installed"] = lambda: True
    receipt = _update(m, capfd)[1]["receipt"]
    assert not {_NOT_RESYNCED, _SERVER_NOT_RESYNCED} & set(receipt)


def test_a_failed_pull_does_not_make_a_receipt_for_a_run_that_stops(machine, capfd):
    m = machine()
    m.deps["git_pull"] = lambda _console: RunResult(1, "", "no")

    def stops(*_args):
        raise SetupError("EMB-31", "it stopped here", "fix it")

    m.deps["compose_up"] = stops
    code, doc = _update(m, capfd)
    assert (code, doc["receipt"]) == (1, [])


def test_an_update_that_stops_later_still_tells_a_program_of_qdrants_new_key(machine, capfd):
    """The containers ask for it already, and the app shows only what the document says."""
    m = machine()
    m.deps["compose_up"] = lambda _console: True
    m.rec.fail_at = "wait"
    code, doc = _update(m, capfd)
    assert (code, doc["receipt"]) == (1, [f"Qdrant:   {stack.KEY_NOTE}"])


@pytest.mark.parametrize("stops", [True, False], ids=["a later step stops", "it ends well"])
def test_a_program_hears_once_of_an_entry_that_went_from_windows(machine, capfd, stops):
    m = machine()
    lost = Refreshed("failed", "absent", hand=("It is gone.", "  claude mcp add [x]"))
    m.deps["refresh_windows_claude"] = lambda _say: lost

    def stop():
        raise SetupError("EMB-31", "it stopped here", "fix it")

    if stops:
        m.deps["record_install_path"] = stop
    code, doc = _update(m, capfd)
    assert doc["receipt"].count("claude mcp add [x]") == 1 and code == stops
    assert m.ctx.console.file.getvalue().count("claude mcp add [x]") == 1


@pytest.mark.parametrize("made", [True, False], ids=["new key", "old key"])
def test_a_starts_document_tells_of_qdrants_new_key(machine, capfd, made):
    m = machine()
    m.deps["compose_up"] = lambda _console: made
    _code, doc, _err = run_json(["start", "--json", "--yes"], m.deps, capfd)
    assert doc["receipt"] == [f"Qdrant:   {stack.KEY_NOTE}"] * made and "warnings" not in doc


def test_the_receipt_names_the_one_time_upgrades_the_releases_and_the_news(machine, capfd):
    m = machine()
    result = _release_update()
    result["releases"]["warnings"] = ["kept [old] data; see `embeddington releases list`"]
    m.deps["run_import"] = lambda *_a, **_k: result
    m.deps["git_changed_files"] = lambda _pre: ["pyproject.toml", "mcp/server.py"]
    m.deps["cron_present"] = lambda: True
    m.deps["compose_up"] = lambda _console: True  # Qdrant got its key in this run
    m.deps["network_notice"] = lambda: "Only this computer can connect now. [on]"
    m.deps["propose"]("path-entry", {}, "because")
    [(title, pid)] = m.deps["waiting"]()
    code, doc = _update(m, capfd)
    assert code == 3
    assert doc["receipt"] == [
        "Data:     152,194 vectors · 41,000 entities",
        "Releases: brazil: applied 1 update(s) (follows the current release)",
        "australia: applied 1 update(s) (pinned)",
        "Note: kept [old] data; see `embeddington releases list`",
        "One-time upgrades applied:",
        "Deps:     re-synced (dependencies changed in this update)",
        "Code:     Claude search tools updated — your data works now; reopen "
        "Claude Desktop (Claude Code auto-loads) to use the new code",
        "Claude:   registration repointed at this clone",
        "Claude tools: server answered and lists every tool",
        "Command:   embeddington status | update | start | check",
        "Nothing below was changed. Approve each in your own terminal:",
        f"{title} — {path_shim.own_command('approve', pid)}",  # nothing is on this PATH
        f"Qdrant:   {stack.KEY_NOTE}",
        "Network:  Only this computer can connect now. [on]",
    ]


def test_a_run_with_a_failed_release_still_has_its_receipt(machine, capfd):
    m = machine()
    m.deps["run_import"] = lambda *_a, **_k: _release_update(failed=("australia",))
    code, doc = _update(m, capfd)
    assert code == 1
    assert "australia: failed (pinned)" in doc["receipt"]
    assert [card["code"] for card in doc["errors"]] == ["EMB-41"]
    assert not any("EMB-41" in line for line in doc["receipt"])  # the card is in `errors`, once


@pytest.mark.parametrize("step", ["compose_up", "install_cron"], ids=["early", "late"])
def test_an_update_that_stops_half_way_has_an_empty_receipt(machine, capfd, step):
    m = machine()

    def stops(*_args):
        raise SetupError("EMB-31", "it stopped here", "fix it")

    m.deps[step] = stops
    code, doc = _update(m, capfd)
    assert (code, doc["ok"], doc["receipt"]) == (1, False, [])
    assert [card["code"] for card in doc["errors"]] == ["EMB-31"]


def test_an_update_says_the_same_on_stderr_with_and_without_json(machine, capfd):
    def said(*flags):
        m = machine()
        m.deps["compose_up"] = lambda _console: True
        command.main(["update", "--yes", *flags], deps=m.deps, console=m.ctx.console)
        capfd.readouterr()
        return m.ctx.console.file.getvalue()

    plain = said()
    receipt = plain[plain.index("  Data: ") :]
    assert receipt.startswith("  Data:     restored baseline")
    assert said("--json")[-len(receipt) :] == receipt


def test_a_secret_in_a_receipt_is_masked_in_status_and_in_the_bundle(
    machine, capfd, tmp_path, monkeypatch
):
    monkeypatch.setenv("SOME_API_KEY", CANARY)
    m = machine(env={"SOME_API_KEY": CANARY})
    result = _release_update()
    result["releases"]["warnings"] = [f"the store said {CANARY}"]
    m.deps["run_import"] = lambda *_a, **_k: result
    doc = _update(m, capfd)[1]
    assert f"Note: the store said {CANARY}" in doc["receipt"]  # or there is nothing to mask
    printed = tmp_path / "printed.json"
    printed.write_text(json.dumps(doc))
    prints_it = "import sys; print(open(sys.argv[1]).read())"
    background.start(m.ctx, "update", [sys.executable, "-c", prints_it, str(printed)])
    deadline = time.monotonic() + LIMIT
    while (run := background.read(m.ctx.state_dir()))["state"] == "running":
        assert time.monotonic() < deadline, "the run never ended"
        time.sleep(0.02)
    masked = f"Note: the store said set (length {len(CANARY)})"

    shown = run_json(["status", "--json"], m.deps, capfd)[1]["run"]["result"]
    assert run["state"] == "finished" and shown["kind"] == "update-result"
    assert masked in shown["receipt"] and CANARY not in json.dumps(shown)

    # The bundle masks for itself: here it gets the receipt as the run printed it.
    monkeypatch.setattr(background, "_masked", lambda line, result: (line, result))
    path = run_json(["bundle", "--no-copy", "--json"], m.deps, capfd)[1]["path"]
    text = Path(path).read_text()
    assert masked in text and CANARY not in text


def test_update_json_does_not_forward_json_to_the_flow(machine, monkeypatch, capfd):
    m = machine()
    seen = []
    monkeypatch.setattr(command, "_stdin_is_terminal", lambda: False)
    monkeypatch.setattr(cli, "main", lambda argv, **kw: seen.append(argv) or 0)
    code, doc, err = run_json(["start", "--json"], m.deps, capfd)
    assert code == 0 and doc["kind"] == "start-result"
    assert seen == [["--start", "--yes"]]
    assert "unattended" in m.ctx.console.file.getvalue() and "unattended" not in err


# --- every JSON verb prints exactly one document ------------------------------------------


def _boom(exc):
    def raiser(*_a, **_k):
        raise exc

    return raiser


def _step(key):
    """A patch that makes one wizard step raise (the ``deps`` of the run)."""
    return ("deps", key)


# (id, argv, kind, where it blows up, whether the steps print and stream)
CASES = [
    ("status", ["status", "--json"], "status", (status, "collect_status"), True),
    ("check", ["check", "--json"], "check", (cli, "_doctor_rows"), True),
    ("settings", ["settings", "--json"], "settings", (settings, "view"), False),
    (
        "settings-set",
        ["settings", "set", "ui.theme", "phosphor", "--json"],
        "settings-set",
        (settings, "set_value"),
        False,
    ),
    ("pending", ["pending", "--json"], "pending", (pending, "list_proposals"), False),
    ("propose", ["propose", "path-entry", "--json"], "propose", (pending, "propose"), False),
    ("reject", ["reject", "abc", "--json"], "reject", (pending, "reject"), False),
    ("errors", ["errors", "--json"], "errors", (cards, "recent_cards"), False),
    ("news", ["news", "--json"], "news", (code_news, "look"), False),
    ("plan", ["install", "--plan", "--json"], "install-plan", (plan, "build_install_plan"), False),
    (
        "answers",
        ["install", "--answer", "updates=off", "--answer", "path_entry=no", "--json"],
        "install-result",
        (plan, "build_install_plan"),
        True,
    ),
    ("bundle", ["bundle", "--no-copy", "--json"], "bundle", (bundle, "build_bundle"), False),
    ("logs", ["logs", "--json"], "logs", (bundle, "logs_report"), False),
    ("stop", ["stop", "--json"], "stop-result", (stack, "compose_stop"), True),
    ("update", ["update", "--json", "--yes"], "update-result", _step("detect_state"), True),
    ("start", ["start", "--json", "--yes"], "start-result", _step("detect_state"), True),
]
IDS = [case[0] for case in CASES]


def _arrange(case, machine, monkeypatch, exc):
    """Build the machine for one case; ``exc`` None means a clean run."""
    _id, _argv, _kind, target, loud = case
    m = machine(run=StreamingRun() if loud else FakeRun())
    deps = noisy(m.deps) if loud else m.deps
    if exc is not None:
        if target[0] == "deps":
            deps[target[1]] = _boom(exc)
        else:
            monkeypatch.setattr(target[0], target[1], _boom(exc))
    return m, deps


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_every_json_verb_prints_exactly_one_document(case, machine, monkeypatch, capfd):
    _m, deps = _arrange(case, machine, monkeypatch, None)
    _id, argv, kind, _target, _loud = case
    command.main(argv, deps=deps, input_fn=lambda *_: "")
    out, _err = capfd.readouterr()
    doc = json.loads(out)  # one document, nothing else, whatever the steps printed
    assert doc["schema"] == 1
    assert doc.get("kind", kind) == kind  # status and check keep their kind-less contracts


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_a_step_that_raises_a_setup_error_still_prints_one_document(
    case, machine, monkeypatch, capfd
):
    err = SetupError("EMB-31", f"step failed {CANARY}", "fix it")
    _m, deps = _arrange(case, machine, monkeypatch, err)
    _id, argv, kind, _target, _loud = case
    command.main(argv, deps=deps, input_fn=lambda *_: "")
    out, _err = capfd.readouterr()
    doc = json.loads(out)
    assert doc["schema"] == 1
    assert doc.get("kind", kind) == kind


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_an_unexpected_exception_prints_one_emb99_document(case, machine, monkeypatch, capfd):
    m, deps = _arrange(case, machine, monkeypatch, RuntimeError(f"kaboom {CANARY}"))
    _id, argv, kind, _target, _loud = case
    code = command.main(argv, deps=deps, input_fn=lambda *_: "")
    out, err = capfd.readouterr()
    doc = json.loads(out)
    assert code == 1
    assert (doc["schema"], doc["kind"]) == (1, kind)
    card = doc["error"] if "error" in doc else doc["errors"][-1]
    assert card["code"] == "EMB-99"
    assert "RuntimeError" in card["summary"] and CANARY not in json.dumps(doc)
    assert "embeddington bundle" in card["fix"]
    assert "Traceback" in err  # the traceback goes to stderr
    journal = Path(m.ctx.state_dir()) / cards.JOURNAL
    if kind == "install-plan":  # plan mode writes nothing, an error included (M-1)
        assert not journal.exists()
        return
    assert json.loads(journal.read_text().splitlines()[-1])["card"]["code"] == "EMB-99"


def test_the_launcher_plan_prints_one_emb99_document_for_an_unexpected_exception(
    ctx_factory, monkeypatch, capfd
):
    from installer.engine import __main__ as engine_main

    monkeypatch.setattr(plan, "build_install_plan", _boom(RuntimeError(f"kaboom {CANARY}")))
    ctx = ctx_factory()
    assert engine_main.main(["plan", "--json", "--launcher"], ctx=ctx) == 1
    out, err = capfd.readouterr()
    doc = json.loads(out)
    assert (doc["schema"], doc["kind"], doc["error"]["code"]) == (1, "install-plan", "EMB-99")
    assert CANARY not in out and "Traceback" in err
    assert cards.recent_cards(ctx.state_dir()) == []  # plan mode records nothing (M-1)
    assert not ctx.state_dir().exists()


def test_a_run_somebody_stops_prints_no_document(machine, capfd):
    m = machine()
    m.deps["detect_state"] = _boom(KeyboardInterrupt())
    assert command.main(["update", "--json", "--yes"], deps=m.deps) == 130
    out, err = capfd.readouterr()
    assert out == "" and err.endswith("Stopped. Run it again when you're ready.\n")


# --- update/start --json exit codes (R44) -------------------------------------------------


def _exit_case(machine, capfd, *, card=False, waiting=False):
    m = machine()
    state = m.ctx.state_dir()
    if waiting:
        m.deps["propose"]("path-entry", {}, "because")

    def step(_console):
        if card:
            err = SetupError("EMB-42", "recorded but the flow went on", "retry")
            cards.record(state, err, flow="update", at=m.ctx.now().isoformat(timespec="seconds"))
        return m.rec.state

    m.deps["detect_state"] = step
    return run_json(["update", "--json", "--yes"], m.deps, capfd)


@pytest.mark.parametrize(
    ("kwargs", "want"),
    [
        ({}, 0),
        ({"waiting": True}, 3),
        ({"card": True}, 1),
        ({"card": True, "waiting": True}, 1),
    ],
    ids=["clean", "pending", "card-with-flow-ok", "card-beats-pending"],
)
def test_update_json_exit_code_rule(machine, capfd, kwargs, want):
    code, doc, _ = _exit_case(machine, capfd, **kwargs)
    assert code == doc["exit_code"] == want
    assert doc["ok"] is (want != 1)
    if kwargs.get("waiting"):
        assert doc["pending"]


def test_update_json_exit_code_is_1_when_the_flow_fails(machine, monkeypatch, capfd):
    m = machine()
    monkeypatch.setattr(cli, "main", lambda *a, **k: 1)
    code, doc, _ = run_json(["start", "--json", "--yes"], m.deps, capfd)
    assert code == doc["exit_code"] == 1 and doc["ok"] is False


def test_update_without_json_keeps_the_flows_own_exit_code(machine, monkeypatch):
    m = machine()
    m.deps["propose"]("path-entry", {}, "because")  # waiting, yet the plain verb stays 0
    monkeypatch.setattr(cli, "main", lambda *a, **k: 0)
    assert command.main(["update", "--yes"], deps=m.deps) == 0


# --- R81: a release that failed in an update is an error card, journaled once ----------------


def test_update_json_and_the_errors_journal_name_a_failed_release_once(machine, tmp_path, capfd):
    from tests.installer.engine.test_release_changes import sized_stack
    from tests.installer.test_release_wizard import journal, real_import

    m = machine()
    stack = sized_stack(tmp_path / "stack", "a", "b")
    del stack.feeds["b"]  # b's update fails; a is current
    m.deps["run_import"] = real_import(stack, tmp_path)

    code, doc, _ = run_json(["update", "--json", "--yes"], m.deps, capfd)

    assert code == doc["exit_code"] == 1 and doc["ok"] is False
    (card,) = doc["errors"]
    assert card["code"] == "EMB-41" and card["summary"].startswith("The update of b failed:")
    (entry,) = journal()
    assert entry["summary"] == card["summary"] and entry["flow"] == "update"

    code, listed, _ = run_json(["errors", "--json"], m.deps, capfd)
    assert [e["summary"] for e in listed["errors"]] == [card["summary"]]


# --- --background --------------------------------------------------------------------------

STANDIN = Path(__file__).with_name("background_standin.py")
ROOT = Path(__file__).resolve().parents[3]
LIMIT = 30.0
OWN = shlex.quote(str(Path(sys.executable).with_name("embeddington")))


def started_doc(m, flow, *, already_running=False):
    return {
        "schema": 1,
        "kind": "run-started",
        "flow": flow,
        "already_running": already_running,
        "log": str(m.ctx.state_dir() / "run.log"),
        "check_with": f"{OWN} status --json",
    }


@pytest.fixture(autouse=True)
def _nothing_of_this_clone_is_masked_with(tmp_path, monkeypatch):
    monkeypatch.setattr(background, "_REPO_ROOT", tmp_path / "clone")


@pytest.fixture
def spawned(monkeypatch):
    """Record what a background start would run; no process is made."""
    calls = []

    class Recorded:
        pid = 1

        def __init__(self, command, **kwargs):
            calls.append(SimpleNamespace(command=command, env=kwargs["env"]))

        def wait(self):
            return 0

    monkeypatch.setattr(background.subprocess, "Popen", Recorded)
    return calls


@pytest.fixture
def standin(machine, tmp_path, monkeypatch):
    """A machine whose background runs are real processes of the stand-in, ended afterwards."""
    box = tmp_path / "box"
    box.mkdir()
    ours = []

    class Kept(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            ours.append(self)

    monkeypatch.setattr(background.subprocess, "Popen", Kept)
    monkeypatch.setattr(verbs, "BACKGROUND_COMMAND", (sys.executable, str(STANDIN), "wait"))
    m = machine(env={"PYTHONPATH": str(ROOT), "STANDIN_DIR": str(box), "CLAUDECODE": "1"})
    m.started = ours

    def over():
        (box / "go").touch()
        deadline = time.monotonic() + LIMIT
        while time.monotonic() < deadline:
            run = background.read(m.ctx.state_dir())
            if run["state"] != "running":
                return run
            time.sleep(0.02)
        pytest.fail("the run never ended")

    m.over = over
    yield m
    for proc in ours:
        proc.kill()
        proc.wait()


def copy_of(m):
    return m.ctx.state_dir() / "background" / "answers.json"


def test_install_background_starts_the_command_with_its_own_answers(
    machine, spawned, tmp_path, capfd
):
    m = machine(env={"CLAUDECODE": "1"})
    given = tmp_path / "answers.json"
    given.write_text('{"updates": "on", "updates_time": "05:00"}')
    argv = ["install", "--background", "--answers", str(given), "--answer", "updates_time=7:30"]
    code, doc, _ = run_json([*argv, "--json"], m.deps, capfd)
    assert (code, doc) == (0, started_doc(m, "install"))
    assert json.loads(copy_of(m).read_text()) == {"updates": "on", "updates_time": "07:30"}
    assert copy_of(m).stat().st_mode & 0o777 == 0o600
    [run] = spawned
    assert run.command == [
        sys.executable,
        "-P",
        "-m",
        "installer.command",
        "install",
        "--answers",
        str(copy_of(m)),
        "--json",
    ]
    assert run.env["CLAUDECODE"] == "1"
    assert m.rec.order == []

    code, result, _ = run_json(run.command[4:], m.deps, capfd)
    assert result["kind"] == "install-result" and "error" not in result


def test_update_background_starts_update_yes(machine, spawned, capfd):
    m = machine()
    code, doc, _ = run_json(["update", "--background", "--json"], m.deps, capfd)
    assert (code, doc) == (0, started_doc(m, "update"))
    [run] = spawned
    assert run.command == [
        sys.executable,
        "-P",
        "-m",
        "installer.command",
        "update",
        "--yes",
        "--json",
    ]
    assert m.rec.order == [] and not copy_of(m).exists()


def test_the_command_a_run_gets_is_python_and_ignores_the_folder_it_starts_in(tmp_path):
    (tmp_path / "installer").mkdir()
    (tmp_path / "installer" / "__init__.py").write_text("raise SystemExit('the wrong one')\n")
    assert verbs.BACKGROUND_COMMAND[0] == sys.executable
    done = subprocess.run(
        [*verbs.BACKGROUND_COMMAND, "--help"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin"},
        capture_output=True,
        text=True,
        timeout=LIMIT,
    )
    assert done.returncode == 0 and "usage: embeddington" in done.stdout


@pytest.mark.parametrize(
    "argv", [["install", "--answer", "updates=off"], ["update"]], ids=["install", "update"]
)
def test_background_in_words(machine, spawned, argv, capsys):
    m = machine()
    assert command.main([*argv, "--background"], deps=m.deps) == 0
    said = m.ctx.console.file.getvalue().splitlines()
    assert said == [
        f"The {argv[0]} has started in the background.",
        f"To see how it is going, run: {OWN} status",
    ]


def test_the_words_quote_a_folder_with_a_space(machine, spawned, tmp_path, monkeypatch):
    m = machine()
    bin_dir = tmp_path / "my tools" / ".venv" / "bin"
    monkeypatch.setattr(sys, "executable", str(bin_dir / "python"))
    assert command.main(["update", "--background"], deps=m.deps) == 0
    last = m.ctx.console.file.getvalue().splitlines()[-1]
    said = last.removeprefix("To see how it is going, run: ")
    assert shlex.split(said) == [str(bin_dir / "embeddington"), "status"]


def test_background_in_words_when_a_run_is_already_going(standin, capfd):
    assert command.main(["update", "--background"], deps=standin.deps) == 0
    standin.ctx.console.file.seek(0)
    standin.ctx.console.file.truncate()
    assert command.main(["install", "--answer", "updates=off", "--background"]) == 0
    assert standin.ctx.console.file.getvalue().splitlines() == [
        "An update is already running in the background, so nothing new was started.",
        f"To see how it is going, run: {OWN} status",
    ]


@pytest.mark.parametrize(
    "answers",
    [
        ["--answer", "nope=1"],
        ["--answer", "updates=perhaps"],
        ["--answer", "install_dir=/somewhere/else"],
        ["--answers", "/no/such/file"],
    ],
    ids=["no-such-question", "no-such-option", "another-folder", "no-file"],
)
def test_wrong_answers_give_the_same_card_and_start_nothing(machine, spawned, capfd, answers):
    m = machine()
    without = run_json(["install", *answers, "--json"], m.deps, capfd)
    code, doc, _ = run_json(["install", *answers, "--background", "--json"], m.deps, capfd)
    assert (code, doc) == without[:2]
    assert (code, doc["kind"], doc["error"]["code"]) == (1, "install-result", "EMB-73")
    assert spawned == [] and background.read(m.ctx.state_dir()) is None
    assert not copy_of(m).exists()


@pytest.mark.parametrize(
    ("argv", "kind"),
    [
        (["install", "--answer", "updates=off"], "install-result"),
        (["update"], "update-result"),
    ],
    ids=["install", "update"],
)
def test_a_run_that_cannot_start_is_one_error_document(machine, monkeypatch, capfd, argv, kind):
    def broken(*_args, **_kwargs):
        raise OSError("no more processes")

    monkeypatch.setattr(background.subprocess, "Popen", broken)
    m = machine()
    code, doc, _ = run_json([*argv, "--background", "--json"], m.deps, capfd)
    assert (code, doc["kind"], doc["error"]["code"]) == (1, kind, "EMB-99")
    assert command.main([*argv, "--background"], deps=m.deps) == 1
    assert "EMB-99" in m.ctx.console.file.getvalue()


@pytest.mark.parametrize("then", ["changed", "deleted"])
def test_the_answers_file_no_longer_matters_once_the_run_started(standin, tmp_path, capfd, then):
    given = tmp_path / "answers.json"
    given.write_text('{"updates": "off"}')
    argv = ["install", "--background", "--answers", str(given), "--json"]
    assert run_json(argv, standin.deps, capfd)[0] == 0
    given.write_text("not json") if then == "changed" else given.unlink()
    result = standin.over()["result"]
    assert result["answers"] == {"updates": "off"}
    assert result["argv"] == ["wait", "install", "--answers", str(copy_of(standin)), "--json"]
    assert result["claude"] == "1"


@pytest.mark.parametrize("seen", [True, False], ids=["seen-at-once", "came-in-between"])
def test_a_second_start_leaves_the_first_runs_answers_alone(standin, monkeypatch, capfd, seen):
    def start(answer):
        argv = ["install", "--background", "--answer", answer, "--json"]
        return run_json(argv, standin.deps, capfd)[:2]

    assert start("updates=off") == (0, started_doc(standin, "install"))
    if not seen:  # the other start happens after this one has looked
        monkeypatch.setattr(background, "going", lambda _state: None)
    assert start("updates=on") == (0, started_doc(standin, "install", already_running=True))
    assert json.loads(copy_of(standin).read_text()) == {"updates": "off"}
    assert len(standin.started) == 1
    assert standin.over()["result"]["answers"] == {"updates": "off"}


def test_status_says_how_a_run_is_going_and_how_it_ended(standin, capfd):
    assert run_json(["update", "--background", "--json"], standin.deps, capfd)[0] == 0
    code, doc, _ = run_json(["status", "--json"], standin.deps, capfd)
    run = doc["run"]
    assert code == 0 and set(doc) == STATUS_KEYS
    assert (run["flow"], run["state"], run["result"]) == ("update", "running", None)
    standin.over()
    run = run_json(["status", "--json"], standin.deps, capfd)[1]["run"]
    assert run["state"] == "finished"
    assert run["result"]["kind"] == "install-result" and "status" not in run["result"]


@pytest.mark.parametrize("trouble", ["wrong-answer", "no-file", "plan-raises"])
def test_with_a_run_going_a_start_only_says_so(standin, monkeypatch, capfd, trouble):
    assert run_json(["update", "--background", "--json"], standin.deps, capfd)[0] == 0
    planned = []

    def plan_it(*_args, **_kwargs):
        planned.append(True)
        raise RuntimeError("the plan can't be built now")

    monkeypatch.setattr(plan, "build_install_plan", plan_it)
    argv = {
        "wrong-answer": ["--answer", "nope=1"],
        "no-file": ["--answers", "/no/such/file"],
        "plan-raises": ["--answer", "updates=off"],
    }[trouble]
    code, doc, _ = run_json(["install", *argv, "--background", "--json"], standin.deps, capfd)
    assert (code, doc) == (0, started_doc(standin, "update", already_running=True))
    assert planned == [] and cards.recent_cards(standin.ctx.state_dir()) == []
    assert len(standin.started) == 1


# --- stop --background ---------------------------------------------------------------------


def test_stop_background_ends_the_run_and_leaves_the_containers(standin, capfd):
    run_json(["update", "--background", "--json"], standin.deps, capfd)
    code, doc, _ = run_json(["stop", "--background", "--json"], standin.deps, capfd)
    assert (code, doc["schema"], doc["kind"], doc["ok"]) == (0, 1, "stop-result", True)
    assert (doc["run"]["flow"], doc["run"]["state"]) == ("update", "stopped")
    assert doc["run"]["go_on_with"] == f"{OWN} update --background"
    assert "status" not in doc
    assert not [c for c in standin.ctx.run.calls if "docker" in c["cmd"]]


def test_stop_background_with_nothing_going(machine, capfd):
    m = machine()
    code, doc, _ = run_json(["stop", "--background", "--json"], m.deps, capfd)
    assert (code, doc) == (0, {"schema": 1, "kind": "stop-result", "ok": True, "run": None})
    assert command.main(["stop", "--background"], deps=m.deps) == 0
    said = m.ctx.console.file.getvalue()
    assert said == "No install or update is running in the background. Nothing was stopped.\n"
    assert not [c for c in m.ctx.run.calls if "docker" in c["cmd"]]


def test_stop_background_in_words(standin, capfd):
    assert command.main(["update", "--background"], deps=standin.deps) == 0
    standin.ctx.console.file.truncate(0)
    standin.ctx.console.file.seek(0)
    assert command.main(["stop", "--background"], deps=standin.deps) == 0
    assert standin.ctx.console.file.getvalue().splitlines() == [
        "Stopping the update in the background. This can take a minute.",
        "The update has stopped. The containers were left as they are.",
        f"To go on with it, run: {OWN} update --background",
    ]


@pytest.mark.parametrize("ok", [True, False])
def test_stop_background_does_not_claim_a_run_that_ended_by_itself(machine, monkeypatch, capfd, ok):
    m = machine()
    ended = {"flow": "install", "state": "finished", "result": {"ok": ok, "status": {}}}
    monkeypatch.setattr(background, "stop", lambda _state: {**ended, "go_on_with": None})
    assert command.main(["stop", "--background"], deps=m.deps) == 0
    said = m.ctx.console.file.getvalue().splitlines()
    assert said[0] == "The install had ended by itself before it could be stopped."
    assert said[1:] == [f"To see how it went, run: {OWN} status"]
    _, doc, _ = run_json(["stop", "--background", "--json"], m.deps, capfd)
    assert doc["run"]["result"] == {"ok": ok}


def test_stop_background_that_takes_too_long_is_an_error_card(machine, monkeypatch, capfd):
    m = machine()

    def stop(_state):
        raise SetupError("EMB-99", "The update is still ending.", "Look again.")

    monkeypatch.setattr(background, "stop", stop)
    code, doc, _ = run_json(["stop", "--background", "--json"], m.deps, capfd)
    assert (code, doc["kind"]) == (1, "stop-result")
    assert doc["error"]["summary"] == "The update is still ending."


def test_the_command_to_go_on_with_an_install_gives_the_same_answers(standin, capfd):
    answers = ["--answer", "updates=off"]
    run_json(["install", *answers, "--background", "--json"], standin.deps, capfd)
    kept = copy_of(standin).read_text()
    _, doc, _ = run_json(["stop", "--background", "--json"], standin.deps, capfd)
    argv = shlex.split(doc["run"]["go_on_with"])[1:]
    code, again, _ = run_json([*argv, "--json"], standin.deps, capfd)
    assert (code, again["already_running"]) == (0, False)
    assert copy_of(standin).read_text() == kept


@pytest.mark.parametrize("fails", [True, False])
def test_an_update_whose_claude_tools_fail_their_check_warns(machine, capfd, fails):
    """The code and the data are new, so it is done; the card is in a field of its own."""
    m = machine()
    m.deps["run_import"] = lambda *_a, **_k: {"mode": "diffs", "applied": 0}
    if fails:
        m.deps["smoke_test_server"] = lambda: ("missing-tools", "kg_path")
    code, doc = _update(m, capfd)
    assert (code, doc["exit_code"], doc["ok"], doc["errors"]) == (0, 0, True, [])
    if not fails:
        assert doc["warnings"] == []
        return
    [card] = doc["warnings"]
    assert (card["code"], card["flow"]) == ("EMB-52", "update") and "kg_path" in card["summary"]
    assert card["fix"] and card["at"]
    assert "Claude tools: server check failed (missing-tools) — see EMB-52 below" in doc["receipt"]


def test_an_update_that_stops_before_the_check_has_no_warnings(machine, capfd):
    m = machine()
    m.deps["compose_up"] = _refuses
    code, doc = _update(m, capfd)
    assert (code, doc["ok"], doc["warnings"]) == (1, False, [])
    assert [card["code"] for card in doc["errors"]] == ["EMB-31"]


def _refuses(_console):
    raise SetupError("EMB-31", "no", "do")


def _other_shell(m, monkeypatch, *, claude, found):
    """The same machine, asked from a shell with another PATH."""
    ours = m.ctx.home / ".local" / "bin"
    env = {**m.ctx.env, "SHELL": "/bin/zsh", "PATH": f"{ours}:/usr/bin" if found else "/usr/bin"}

    def which(name):
        return "/usr/bin/claude" if claude and name == "claude" else None

    ctx = dataclasses.replace(m.ctx, env=env, which=which)
    monkeypatch.setattr(EngineContext, "production", classmethod(lambda cls, *a, **k: ctx))


def test_the_command_to_go_on_is_accepted_in_another_shell(standin, capfd, monkeypatch):
    """What the first shell asked, and what the other two don't, is kept for the next one."""
    root = standin.ctx.repo_root
    monkeypatch.chdir(root.parent)
    _other_shell(standin, monkeypatch, claude=True, found=False)
    argv = ["install", "--background", "--json", "--answer", "updates=off"]
    argv += ["--answer", "claude_code=yes", "--answer", "path_entry=no"]
    argv += ["--answer", f"install_dir={root.name}"]
    code, _, _ = run_json(argv, standin.deps, capfd)
    assert code == 0
    kept = json.loads(copy_of(standin).read_text())
    assert (kept["claude_code"], kept["path_entry"]) == ("yes", "no")
    monkeypatch.chdir(ROOT)
    for claude, found in ((False, True), (True, True), (False, False), (True, False)):
        _, doc, _ = run_json(["stop", "--background", "--json"], standin.deps, capfd)
        _other_shell(standin, monkeypatch, claude=claude, found=found)
        argv = shlex.split(doc["run"]["go_on_with"])[1:]
        code, again, _ = run_json([*argv, "--json"], standin.deps, capfd)
        assert (code, again.get("error")) == (0, None), (claude, found)
        assert json.loads(copy_of(standin).read_text()) == kept
