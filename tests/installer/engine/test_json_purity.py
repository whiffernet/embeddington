"""stop, update --json, start --json, and the one-document rule across every JSON verb.

Every ``--json`` verb prints exactly one JSON document on stdout, whatever its steps do:
print, stream a child's output, raise a SetupError, or raise something nobody expected.
"""

import dataclasses
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from installer import cli, command, docker_probe, stack, status
from installer.docker_probe import Runtime
from installer.engine import appliers, bundle, cards, pending, plan, settings
from installer.engine.context import EngineContext
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun
from tests.installer.test_cli import ALL_GOOD, Recorder, make_deps

CANARY = "CANARY-secret-words"
UBUNTU = 'ID=ubuntu\nID_LIKE=debian\nVERSION_ID="24.04"\n'
STATUS_KEYS = {"schema", "install_path", "version", "stack", "updates", "claude", "fix", "notices"}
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
    assert set(doc) == RESULT_KEYS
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
