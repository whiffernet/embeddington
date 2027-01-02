"""`embeddington install --answers`: just-do-it work runs, preview-first changes wait.

Every test drives the wizard (`installer.cli.main`) on stubbed steps (`make_deps`): no real
docker, git, brew, crontab, home, shell profile or Claude config is ever touched. The
queue the stubbed wizard proposes through is the real one, so anything the inner run
proposed on its own would show up in Pending.
"""

import dataclasses
import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from consumer import state_paths
from installer import (
    background,
    cli,
    command,
    cron,
    docker_ladder,
    docker_probe,
    launchd,
    path_shim,
    runner,
    schedule,
    stack,
)
from installer.claude_step import USER_SCOPE_NAME, WiringResult
from installer.docker_probe import Runtime
from installer.engine import appliers, cards, history, jsonout, pending, plan, settings
from installer.engine.context import EngineContext
from installer.errors import SetupError
from installer.runner import RunResult
from installer.windows_claude import Refreshed
from tests.installer.conftest import FakeRun, write_agent
from tests.installer.engine.test_appliers_schedule import MacRun
from tests.installer.test_cli import ALL_GOOD, FRESH, Recorder, make_deps

UBUNTU = 'ID=ubuntu\nID_LIKE=debian\nVERSION_ID="24.04"\n'
RESULT_KEYS = {"schema", "kind", "ok", "exit_code", "receipt", "pending", "errors", "status"} | {
    "warnings"
}
STATUS_KEYS = {
    "schema", "install_path", "version", "stack", "updates", "claude", "fix", "notices", "run",
}  # fmt: skip
PROFILES = (".zshrc", ".zprofile", ".bashrc", ".bash_profile")
QUIET = ("updates=off", "path_entry=no")
NIGHTLY = "0 6 * * * cd /srv/embeddington && .venv/bin/embeddington-setup --update --yes"


class CrontabRun(FakeRun):
    """A FakeRun whose ``crontab -l`` lists ``line``. Windows has no program; the rest is rc=0."""

    def __init__(self, line):
        super().__init__()
        self.line = line

    def __call__(self, cmd, **kwargs):
        result = super().__call__(cmd, **kwargs)
        if list(cmd)[:2] == ["crontab", "-l"]:
            return RunResult(0, self.line + "\n", "")
        if cmd[0] == "wslpath" or cmd[0].endswith("powershell.exe"):
            return RunResult(127, "", f"command not found: {cmd[0]}")
        return result


def rt(name="orbstack", *, answering=True):
    return Runtime(
        name, "/bin/docker", name, True, answering, 40 if answering else None,
        "27.1.1" if answering else None, "2.29.0", True, "",
    )  # fmt: skip


@pytest.fixture
def box(ctx_factory, tmp_path, monkeypatch):
    """Build a machine on fakes: an EngineContext, the wizard's steps stubbed, a real queue.

    The stubbed steps answer as unattended production ones do: the schedule comes back
    "skipped-unattended" and the PATH entry "pending-unattended", and the wizard's
    ``propose`` is the real queue, so a run that proposed on its own would be seen.
    """
    monkeypatch.setattr(appliers, "_read_os_release", lambda: UBUNTU)

    def make(
        *,
        platform="linux",
        have=("claude",),
        state=FRESH,
        runtimes=None,
        console=None,
        crontab=None,
        run=None,
    ):
        run = run or (FakeRun() if crontab is None else CrontabRun(crontab))
        ctx = ctx_factory(platform=platform, run=run, console=console)
        mine = str(tmp_path)
        ctx = dataclasses.replace(
            ctx,
            which=lambda name: f"/usr/bin/{name}" if name in have else None,
            exists=lambda p: str(p).startswith(mine) and Path(p).exists(),
        )
        found = [rt()] if runtimes is None else runtimes
        monkeypatch.setattr(plan, "find_runtimes", lambda _ctx: found)
        monkeypatch.setattr(docker_probe, "find_runtimes", lambda _ctx: found)
        rec = Recorder(state=state)
        deps = make_deps(rec)
        queue = cli._ProposalQueue(lambda: ctx)
        deps["propose"], deps["waiting"] = queue.propose, queue.waiting
        deps["kinds_waiting"] = queue.kinds_waiting
        deps["install_cron"] = rec.step("install_cron", "skipped-unattended")
        deps["offer_path_entry"] = lambda console, assume_yes, input_fn: "pending-unattended"
        return SimpleNamespace(ctx=ctx, run=run, rec=rec, deps=deps)

    return make


def apply(b, *items):
    """Plan, parse ``items`` (``key=value``) and apply them on the box's stubbed wizard."""
    doc = plan.build_install_plan(b.ctx, launcher=False)
    return plan.apply_install(b.ctx, doc, plan.parse_answers(doc, list(items)), deps=b.deps)


def answers_main(b, monkeypatch, argv):
    """Run ``embeddington <argv>`` on the box's context and stubbed wizard."""
    monkeypatch.setattr(EngineContext, "production", classmethod(lambda cls, *a, **k: b.ctx))
    return command.main(argv, deps=b.deps)


def waiting_kinds(doc):
    """The kinds of the changes a result document leaves waiting (an id is ``<kind>-<hex>``)."""
    return [entry["id"].rpartition("-")[0] for entry in doc["pending"]]


def plan_doc(b):
    return plan.build_install_plan(b.ctx, launcher=False)


def crontab_only_read(run):
    return all(c["cmd"][:2] == ["crontab", "-l"] for c in run.calls if c["cmd"][0] == "crontab")


def mcp_adds(run):
    return [c["cmd"] for c in run.calls if c["cmd"][:3] == ["claude", "mcp", "add"]]


def opened(run):
    return [c["cmd"] for c in run.calls if c["cmd"][0] == "open"]


def make_existing(b):
    """Make the box an existing install (the plan then asks ``mode``)."""
    env_file = b.ctx.repo_root / "consumer" / ".env"
    env_file.parent.mkdir(parents=True)
    env_file.write_text("SOME_SETTING=1\n")
    cursor = state_paths.default_cursor_path(b.ctx.env, b.ctx.home)
    cursor.parent.mkdir(parents=True, exist_ok=True)
    cursor.write_text("{}\n")


# --- parse_answers ----------------------------------------------------------------------


def test_answers_reject_unknown_key_and_bad_value_with_emb73(box):
    doc = plan_doc(box())
    with pytest.raises(SetupError) as exc:
        plan.parse_answers(doc, ["colour=blue"])
    assert exc.value.code == "EMB-73"
    assert "colour" in exc.value.friendly
    assert "runtime" in exc.value.fix and "updates" in exc.value.fix
    assert "install_dir" in exc.value.fix  # always accepted, so it's listed too
    with pytest.raises(SetupError) as exc:
        plan.parse_answers(doc, ["runtime=podman"])
    assert exc.value.code == "EMB-73"
    assert "runtime" in exc.value.friendly and "podman" in exc.value.friendly
    for value in ("use", "install:docker-engine", "other"):
        assert value in exc.value.fix
    for bad in (["updates_time=25:00"], ["mode=update"], ["runtime"], ["=use"], ["install_dir="]):
        with pytest.raises(SetupError) as exc:
            plan.parse_answers(doc, bad)
        assert exc.value.code == "EMB-73", bad


def test_defaults_fill_missing_answers(box):
    doc = plan_doc(box())
    got = plan.parse_answers(doc)
    assert got == {q["id"]: q["default"] for q in doc["questions"]}
    assert got.given == frozenset()
    some = plan.parse_answers(doc, ["updates=off"])
    assert some["updates"] == "off" and some["runtime"] == "use"
    assert some.given == {"updates"}


def test_answers_take_a_time_and_a_folder_as_typed(box):
    doc = plan_doc(box())
    got = plan.parse_answers(doc, ["updates_time=7:30", "install_dir=~/x"])
    assert got["updates_time"] == "07:30" and got["install_dir"] == "~/x"
    assert plan.parse_answers(doc, ["updates_time=other"])["updates_time"] == "other"


def test_answers_file_is_one_json_object_and_items_override_it(box, tmp_path):
    doc = plan_doc(box())
    answers = tmp_path / "answers.json"
    answers.write_text(json.dumps({"updates": "off", "runtime": "use"}))
    got = plan.parse_answers(doc, ["updates=on"], answers)
    assert got["updates"] == "on" and got.given == {"updates", "runtime"}
    for text in ("[1, 2]", "{not json", json.dumps({"updates": True})):
        answers.write_text(text)
        with pytest.raises(SetupError) as exc:
            plan.parse_answers(doc, None, answers)
        assert exc.value.code == "EMB-73" and str(answers) in exc.value.friendly, text
    with pytest.raises(SetupError) as exc:
        plan.parse_answers(doc, None, tmp_path / "missing.json")
    assert exc.value.code == "EMB-73"


def test_answers_file_values_are_trimmed_like_answer_items(box, tmp_path):
    doc = plan_doc(box())
    answers = tmp_path / "answers.json"
    answers.write_text(json.dumps({" updates ": " off ", "updates_time": "7:30\n"}))
    got = plan.parse_answers(doc, None, answers)
    assert got["updates"] == "off" and got["updates_time"] == "07:30"
    assert got.given == {"updates", "updates_time"}


# --- the runtime answer ------------------------------------------------------------------


def test_install_runtime_answer_queues_and_stops(box):
    b = box(runtimes=[])
    result = apply(b)  # the default answer: install:docker-engine
    assert result["exit_code"] == 3 and result["ok"] is True
    [proposal] = pending.list_proposals(b.ctx)
    assert (proposal.kind, proposal.params) == ("runtime-install", {"runtime": "docker-engine"})
    assert result["pending"] == [{"id": proposal.id, "title": "Install Docker Engine"}]
    assert any(proposal.id in line for line in result["receipt"])
    assert "compose" not in b.rec.order and "preflight" not in b.rec.order


def ladder_colima_text():
    """What the installer's own ladder prints, and its fix, when Colima is picked."""
    out = Console(file=io.StringIO(), width=200)
    with pytest.raises(SetupError) as exc:
        docker_ladder._macos_ladder(
            out,
            FakeRun(),
            assume_yes=False,
            which=lambda n: "/opt/homebrew/bin/brew" if n == "brew" else None,
            input_fn=lambda *_a: "c",
            sleep=lambda _s: None,
            wait_seconds=0,
            exists=lambda _p: False,
            env={},
            home="/home/t",
        )
    text = out.file.getvalue()
    return text[text.index("Colima needs") :].rstrip().splitlines(), exc.value.fix


def test_colima_answer_shows_the_ladder_steps_word_for_word_and_proposes_nothing(box):
    b = box(platform="darwin", have=("brew", "claude"), runtimes=[])
    result = apply(b, "runtime=install:colima")
    lines, fix = ladder_colima_text()
    assert len(lines) == 4
    assert result["exit_code"] == 3 and result["ok"] is True and result["pending"] == []
    receipt = result["receipt"]
    start = receipt.index(lines[0])
    assert receipt[start : start + 4] == lines
    assert fix in receipt
    assert pending.list_proposals(b.ctx, include_resolved=True) == []
    assert "preflight" not in b.rec.order


def test_a_defaulted_runtime_install_said_no_to_before_stops_before_the_run(box, monkeypatch):
    b = box(runtimes=[])
    first = pending.propose(b.ctx, "runtime-install", {"runtime": "docker-engine"}, why="")
    pending.reject(b.ctx, first.id)
    monkeypatch.setattr(cli, "main", lambda *_a, **_k: pytest.fail("the wizard must not run"))
    result = apply(b)  # the default answer: install:docker-engine
    assert result["exit_code"] == 1 and result["ok"] is False
    assert result["pending"] == [] and result["errors"] == []
    assert [p.id for p in pending.list_proposals(b.ctx, include_resolved=True)] == [first.id]
    [line] = [x for x in result["receipt"] if "container app is needed" in x]
    assert "you said no to installing Docker Engine earlier" in line
    assert "Start or install one, then run this again." in line


def test_other_runtime_answer_waits_with_one_plain_sentence(box):
    b = box(runtimes=[])
    result = apply(b, "runtime=other")
    assert result["exit_code"] == 3 and result["ok"] is True
    assert "Start or install a container app, then run this again." in result["receipt"]
    assert pending.list_proposals(b.ctx) == [] and "preflight" not in b.rec.order


# --- just-do-it: the run itself, and Claude Code ----------------------------------------


def test_claude_code_yes_registers_user_scope(box):
    b = box()
    result = apply(b, *QUIET)  # claude_code defaults to yes
    assert "claude" in b.rec.order  # deps installed and verified, as under --yes
    [add] = mcp_adds(b.run)
    assert add[3:6] == [USER_SCOPE_NAME, "--scope", "user"]
    assert str(b.ctx.repo_root / "mcp" / "server.py") in add
    assert result["exit_code"] == 0 and result["ok"] is True
    assert any("Claude Code" in line and USER_SCOPE_NAME in line for line in result["receipt"])


def test_claude_code_no_skips_the_wiring(box):
    b = box()
    result = apply(b, "claude_code=no", *QUIET)
    assert "claude" not in b.rec.order and mcp_adds(b.run) == []
    assert result["exit_code"] == 0


def test_mode_update_runs_the_update_flow(box):
    b = box(state=ALL_GOOD)
    make_existing(b)
    result = apply(b, *QUIET)  # mode defaults to update
    assert "git_pull" in b.rec.order and "preflight" not in b.rec.order
    assert result["exit_code"] == 0


def test_mode_repair_runs_the_install_flow_without_the_menu(box):
    b = box(state=ALL_GOOD)
    make_existing(b)
    result = apply(b, "mode=repair", *QUIET)
    assert "preflight" in b.rec.order and "import" in b.rec.order
    assert "git_pull" not in b.rec.order
    assert result["exit_code"] == 0


def test_the_inner_run_cannot_propose_or_offer_on_its_own(box, monkeypatch):
    b = box()
    seen = {}
    monkeypatch.setattr(cli, "main", lambda argv, **kw: seen.update(kw, argv=argv) or 0)
    apply(b, *QUIET)
    inner = seen["deps"]
    assert seen["argv"] == ["--yes"] and seen["console"] is b.ctx.console
    assert inner["propose"]("path-entry", {}, "why") is None
    assert inner["waiting"]() == []
    assert inner["has_terminal"]() is False
    assert inner["offer_desktop"](Console(file=io.StringIO()), lambda *_a: "").route == "skipped"
    assert b.rec.desktop_calls == [] and pending.list_proposals(b.ctx) == []
    make_existing(b)
    apply(b, "mode=repair", *QUIET)
    assert seen["argv"] == ["--repair", "--yes"]
    apply(b, "mode=update", *QUIET)
    assert seen["argv"] == ["--update", "--yes"]


def test_production_steps_keep_the_docker_ladder_from_proposing(ctx_factory, monkeypatch):
    # The real production steps, built and overridden exactly as apply_install does it.
    # Only the ladder itself is captured, and the queue records instead of writing.
    queued = []
    monkeypatch.setattr(
        cli._ProposalQueue,
        "propose",
        lambda _self, kind, _params, _why: queued.append(kind) or "runtime-install-abc123",
    )
    seen = {}
    monkeypatch.setattr(docker_ladder, "ensure_docker", lambda *_a, **kw: seen.update(kw))
    ctx = ctx_factory(run=FakeRun())
    steps, run, log = plan._wizard_steps(ctx, ["--yes"], None)
    try:
        inner = plan._for_this_run(ctx, {}, {"runtime": "use"}, steps, run, plan._Job(ctx, set()))
        inner["ensure_docker"](ctx.console, True, plan._no_answer)
    finally:
        plan._close(log)
    assert seen["propose"]("runtime-install", {"runtime": "orbstack"}, "why") is None
    assert queued == []
    assert pending.list_proposals(ctx, include_resolved=True) == []


def test_the_production_steps_journal_through_the_password_redactor(ctx_factory, monkeypatch):
    """plan._wizard_steps' wiring, on fake deps: its journaled runner redacts the URL
    credentials and the install's password from the command line and the tail."""
    monkeypatch.setattr(cli, "_production_deps", lambda *_a, **_k: make_deps(Recorder()))
    said = "fatal: unable to access 'https://ci:CANARYTOKEN@github.com/x.git/'\nsaid CANARYPASS"
    ctx = ctx_factory(run=FakeRun([RunResult(1, "", said)]), env={"ARANGO_ROOT_PASSWORD": ""})
    (ctx.repo_root / "consumer").mkdir(parents=True)
    (ctx.repo_root / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARYPASS\n")
    _steps, run, log = plan._wizard_steps(ctx, ["--yes"], None)
    try:
        run(["git", "pull", "https://ci:CANARYARGV@github.com/x.git"])
    finally:
        plan._close(log)
    body = (ctx.state_dir() / "run.log").read_text()
    assert "git pull https://***@github.com/x.git  rc=1" in body
    for word in ("CANARYARGV", "CANARYTOKEN", "CANARYPASS"):
        assert word not in body, word


def test_a_failed_install_reports_this_runs_card_only(box):
    b = box()
    cards.record(b.ctx.state_dir(), SetupError("EMB-44", "old trouble", "old fix"), flow="install")
    b.rec.fail_at = "compose"
    result = apply(b)
    assert result["ok"] is False and result["exit_code"] == 1
    assert [c["code"] for c in result["errors"]] == ["EMB-31"]
    assert result["errors"][0]["summary"] == "compose died"
    assert any("EMB-31" in line for line in result["receipt"])
    assert pending.list_proposals(b.ctx) == []  # nothing is proposed after a failed run
    assert cards.recent_cards(b.ctx.state_dir())[0]["code"] == "EMB-31"


# --- preview-first: proposed, never applied ---------------------------------------------


def test_updates_on_and_path_yes_are_queued_not_applied(box):
    b = box()
    result = apply(b, "updates=on", "updates_time=07:30", "path_entry=yes")
    assert result["exit_code"] == 3 and result["ok"] is True
    found = pending.list_proposals(b.ctx)
    assert sorted((p.kind, p.params.get("time")) for p in found) == [
        ("path-entry", None),
        ("schedule-install", "07:30"),
    ]
    by_id = sorted(result["pending"], key=lambda e: e["id"])
    assert by_id == sorted(
        ({"id": p.id, "title": p.preview["title"]} for p in found), key=lambda e: e["id"]
    )
    for p in found:
        assert any(p.id in line for line in result["receipt"])
    # Nothing was applied: the crontab was only read and no profile was written.
    assert crontab_only_read(b.run)
    assert not any((b.ctx.home / name).exists() for name in PROFILES)


def outcome(b, *items):
    """What a run says in each place: its updates step, history, exit code and Pending."""
    ends = {}

    def on_step(step, state, detail=None):
        ends[step] = (state, detail)

    doc = plan_doc(b)
    answers = plan.parse_answers(doc, list(items))
    result = plan.apply_install(b.ctx, doc, answers, deps=b.deps, on_step=on_step)
    waiting = [p.id for p in pending.list_proposals(b.ctx)]
    assert [entry["id"] for entry in result["pending"]] == waiting
    said = history.read(cli._state_dir())[0]["waiting"]
    return ends["updates"], said, result["exit_code"], waiting_kinds(result)


WAITS = (("waiting", "schedule-install"), True, 3, ["schedule-install"])
WAITS_FOR_NOTHING = (("done", None), False, 0, [])


def box_for(box, mode, **kw):
    """The box and the answers of a first install (``mode`` None), an update or a repair."""
    b = box(state=ALL_GOOD if mode else FRESH, **kw)
    if mode:
        make_existing(b)
    return b, [f"mode={mode}"] * bool(mode) + ["path_entry=no"]


MODES = pytest.mark.parametrize("mode", [None, "update", "repair"])


@MODES
@pytest.mark.parametrize("asked", [("updates=on",), ("updates=on", "updates_time=07:30")])
def test_a_run_says_it_waits_while_its_schedule_does(box, mode, asked):
    b, answers = box_for(box, mode)
    assert outcome(b, *answers, *asked) == WAITS
    assert outcome(b, *answers, *asked) == WAITS  # the same one, from the run before
    [only] = pending.list_proposals(b.ctx, include_resolved=True)  # and never a second
    assert only.params == {"time": "07:30" if len(asked) == 2 else "06:00"}


def test_the_plans_own_on_waits_too(box):
    b, answers = box_for(box, None)
    assert plan.parse_answers(plan_doc(b), answers)["updates"] == "on"
    assert outcome(b, *answers) == WAITS


@MODES
def test_updates_off_waits_for_nothing(box, mode):
    b, answers = box_for(box, mode)
    assert outcome(b, *answers, "updates=off") == WAITS_FOR_NOTHING


@MODES
def test_a_refused_schedule_waits_only_when_asked_for_by_name(box, mode):
    b, answers = box_for(box, mode)
    outcome(b, *answers, "updates=on")
    [first] = pending.list_proposals(b.ctx)
    pending.reject(b.ctx, first.id)
    doc = plan_doc(b)  # an "on" that nobody gave: a plan's default, whatever this one's is
    parsed = plan.parse_answers(doc, answers)
    unsaid = plan.Answers({**parsed, "updates": "on"}, parsed.given)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(plan, "parse_answers", lambda *_a: unsaid)
        assert outcome(b) == WAITS_FOR_NOTHING
    assert outcome(b, *answers, "updates=on") == WAITS


@MODES
def test_a_schedule_already_in_place_waits_for_nothing(box, mode):
    # The steps are stubbed, so the run asks for the schedule though the crontab has it.
    b, answers = box_for(box, mode, crontab=NIGHTLY)
    assert outcome(b, *answers, "updates=on", "updates_time=06:00") == WAITS_FOR_NOTHING


@MODES
def test_a_macs_unreadable_crontab_waits_for_a_person(box, mode):
    """An answers file can't say that no old line is in it."""
    b, answers = box_for(box, mode, platform="darwin", run=MacRun("", fail_read=True))
    got = outcome(b, *answers, "updates=on")
    assert got[0] == ("waiting", "schedule-install")
    assert not launchd.present(b.ctx.home)


@MODES
@pytest.mark.parametrize("stops_at", ["proof_of_life", "record_install_path"])
def test_a_run_that_stops_before_or_after_the_schedule_leaves_nothing(box, mode, stops_at):
    b, answers = box_for(box, mode)

    def stop(*_args):
        raise SetupError("EMB-44", "The stores didn't answer.", "Start them.")

    b.deps[stops_at] = stop
    result = apply(b, *answers, "updates=on", "updates_time=07:30")
    assert result["exit_code"] == 1 and result["pending"] == []
    assert pending.list_proposals(b.ctx, include_resolved=True) == []
    assert settings.load(b.ctx) == {}


@pytest.mark.parametrize("stops", [True, False], ids=["a later step stops", "it ends well"])
def test_an_entry_that_went_from_windows_is_in_the_receipt(box, stops):
    b, answers = box_for(box, "update")
    lost = Refreshed("failed", "absent", hand=("It is gone.", "  claude mcp add x"))
    b.deps["refresh_windows_claude"] = lambda _say: lost
    b.deps["compose_up"] = lambda _console: True  # whose note isn't told twice either

    def stop(*_args):
        raise SetupError("EMB-44", "The stores didn't answer.", "Start them.")

    if stops:
        b.deps["record_install_path"] = stop
    result = apply(b, *answers)
    assert result["exit_code"] == stops
    assert result["receipt"].count("claude mcp add x") == 1
    assert sum(stack.KEY_NOTE in line for line in result["receipt"]) == 1


def test_a_time_answered_by_name_is_the_saved_time_from_then_on(box):
    """Otherwise the next unattended update would propose the time saved before it instead."""
    b = box()
    apply(b, "updates=on", "path_entry=no")
    assert settings.load(b.ctx) == {}  # the plan's own default time: nobody chose it
    settings.save(b.ctx, {"updates.time": "09:00"})
    apply(b, "updates=on", "updates_time=07:30", "path_entry=no")
    assert settings.load(b.ctx) == {"updates.time": "07:30"}
    assert [p.params for p in pending.list_proposals(b.ctx)] == [{"time": "07:30"}]


def test_updates_off_and_path_no_leave_nothing_pending(box):
    b = box()
    result = apply(b, *QUIET)
    assert pending.list_proposals(b.ctx, include_resolved=True) == []
    assert result["pending"] == [] and result["exit_code"] == 0 and result["ok"] is True


def test_rejected_path_entry_is_requeued_only_when_asked_for_by_name(box):
    b = box()
    first = pending.propose(b.ctx, "path-entry", {}, why="")
    pending.reject(b.ctx, first.id)
    quiet = apply(b, "updates=off")  # path_entry comes from the plan's default (yes)
    assert pending.list_proposals(b.ctx) == []
    [said] = [line for line in quiet["receipt"] if "Not proposed again" in line]
    assert "path-entry" in said and "Answer path_entry yourself" in said
    result = apply(b, "updates=off", "path_entry=yes")
    [again] = pending.list_proposals(b.ctx)
    assert again.kind == "path-entry" and again.id != first.id
    assert result["pending"] == [{"id": again.id, "title": again.preview["title"]}]


def test_explicit_updates_off_proposes_removing_a_launchd_agent(box, monkeypatch):
    # The plan's part only: the change itself is stubbed as having something to do.
    monkeypatch.setattr(appliers.ScheduleRemove, "is_done", lambda *_a: False)
    b = box(state=ALL_GOOD, platform="darwin", crontab="")
    write_agent(b.ctx.home)
    b.deps["cron_present"], b.deps["scheduler"] = lambda: True, lambda: "launchd"
    make_existing(b)
    result = apply(b, "updates=off", "path_entry=no")
    [p] = pending.list_proposals(b.ctx)
    assert (p.kind, p.params) == ("schedule-remove", {})
    assert not any(line.startswith("Nightly updates: off") for line in result["receipt"])


@pytest.mark.parametrize("planned_before", [True, False])
def test_a_change_already_in_place_is_said_and_not_queued(box, planned_before):
    """The line can be there when the plan is made, or come between the plan and the run."""
    b = box()
    profile = path_shim.profile_path("zsh", b.ctx.home, "linux")
    doc = plan_doc(b)
    profile.write_text(f"{path_shim.PROFILE_MARKER}\n{path_shim.PROFILE_EXPORT}\n")
    before = profile.read_bytes()
    if planned_before:
        answers = plan.parse_answers(doc, ["updates=off", "path_entry=yes"])
        result = plan.apply_install(b.ctx, doc, answers, deps=b.deps)
        said = "Nothing to change for path-entry: it's already in place."
    else:
        result = apply(b, "updates=off", "path_entry=yes")
        said = "Left out of your answers, as it isn't asked here: path_entry"
    assert pending.list_proposals(b.ctx) == [] and result["exit_code"] == 0
    assert any(line.startswith(said) for line in result["receipt"])
    assert profile.read_bytes() == before


def test_explicit_updates_off_proposes_removing_a_live_schedule(box):
    b = box(state=ALL_GOOD, crontab=NIGHTLY)
    make_existing(b)
    doc = plan_doc(b)
    assert next(q for q in doc["questions"] if q["id"] == "updates")["default"] == "on"
    # Defaulted "off" (not reachable from this plan, built by hand) changes nothing.
    parsed = plan.parse_answers(doc, ["path_entry=no"])
    defaulted = plan.Answers({**parsed, "updates": "off"}, parsed.given)
    result = plan.apply_install(b.ctx, doc, defaulted, deps=b.deps)
    assert pending.list_proposals(b.ctx, include_resolved=True) == []
    assert result["exit_code"] == 0
    # Said by name: the removal waits for a person, and the crontab is only read.
    result = apply(b, "updates=off", "path_entry=no")
    [p] = pending.list_proposals(b.ctx)
    assert (p.kind, p.params) == ("schedule-remove", {})
    assert result["pending"] == [{"id": p.id, "title": p.preview["title"]}]
    assert result["exit_code"] == 3 and result["ok"] is True
    assert crontab_only_read(b.run)
    # A "no" to the removal is asked again only because updates=off was given.
    pending.reject(b.ctx, p.id)
    apply(b, "updates=off", "path_entry=no")
    [again] = pending.list_proposals(b.ctx)
    assert again.kind == "schedule-remove" and again.id != p.id


def test_explicit_updates_off_without_a_schedule_proposes_nothing(box):
    b = box(state=ALL_GOOD)
    make_existing(b)
    result = apply(b, "updates=off", "path_entry=no")
    assert pending.list_proposals(b.ctx, include_resolved=True) == []
    assert not any("schedule" in line for line in result["receipt"])  # not even looked at
    assert result["exit_code"] == 0


def desktop_box(box):
    """A Mac with Claude Desktop installed and a config holding someone else's entry."""
    b = box(platform="darwin", have=("brew", "claude"))
    (b.ctx.home / "Applications" / "Claude.app").mkdir(parents=True)
    config = b.ctx.home / "Library" / "Application Support" / "Claude"
    config.mkdir(parents=True)
    config = config / "claude_desktop_config.json"
    config.write_text('{"mcpServers": {"mine": {"command": "x"}}}\n')
    return b, config


def test_desktop_config_answer_only_proposes(box):
    b, config = desktop_box(box)
    before = config.read_bytes()
    result = apply(b, "claude_desktop=config", *QUIET)
    assert config.read_bytes() == before
    assert [p.kind for p in pending.list_proposals(b.ctx)] == ["desktop-config"]
    assert result["exit_code"] == 3 and result["ok"] is True
    assert opened(b.run) == []


def test_desktop_extension_opens_the_install_window_after_a_passing_check(box):
    b, config = desktop_box(box)
    before = config.read_bytes()
    result = apply(b, "claude_desktop=extension", *QUIET)
    bundle = b.ctx.state_dir() / "desktop" / "embeddington-local.mcpb"
    assert bundle.exists()
    assert opened(b.run) == [["open", str(bundle)]]
    assert any("Click Install in Claude Desktop's window" in line for line in result["receipt"])
    assert config.read_bytes() == before and pending.list_proposals(b.ctx) == []
    assert result["exit_code"] == 0


def test_desktop_extension_is_not_opened_when_the_server_check_fails(box):
    b, _config = desktop_box(box)
    b.deps["smoke_test_server"] = lambda: ("deps", "no module named mcp")
    result = apply(b, "claude_desktop=extension", *QUIET)
    assert opened(b.run) == []
    assert any("Claude Desktop" in line and "deps" in line for line in result["receipt"])


def test_defaulted_extension_leaves_a_wired_desktop_alone(box):
    b, config = desktop_box(box)
    b.deps["desktop_status"] = lambda: "wired, never connected"
    result = apply(b, *QUIET)  # claude_desktop defaults to extension
    assert opened(b.run) == []
    assert not (b.ctx.state_dir() / "desktop").exists()
    [line] = [x for x in result["receipt"] if x.startswith("Claude Desktop")]
    assert "wired, never connected" in line
    assert result["exit_code"] == 0
    b.deps["desktop_status"] = lambda: "not wired"  # the control: unwired, never declined
    apply(b, *QUIET)
    assert len(opened(b.run)) == 1


def test_defaulted_extension_is_not_put_beside_another_folders_entry(box, tmp_path):
    """Desktop would run two embeddingtons, or keep an entry that can't start."""
    from installer import desktop

    b, config = desktop_box(box)
    b.deps["desktop_status"] = lambda: "not wired"
    servers = {"embeddington-local": desktop.desktop_entry(tmp_path / "other")}
    config.write_text(json.dumps({"mcpServers": servers}))
    result = apply(b, *QUIET)
    assert opened(b.run) == []
    [line] = [x for x in result["receipt"] if x.startswith("Claude Desktop")]
    assert f"is set to run the embeddington in {tmp_path / 'other'}." in line
    assert "embeddington-setup --desktop" in line
    apply(b, "claude_desktop=extension", *QUIET)
    assert len(opened(b.run)) == 1, "asked for by name it is opened"


def test_defaulted_extension_respects_an_earlier_no(box):
    b, _config = desktop_box(box)
    b.deps["desktop_status"] = lambda: "not wired"
    b.rec.desktop_declined = True
    result = apply(b, *QUIET)
    assert opened(b.run) == []
    [line] = [x for x in result["receipt"] if x.startswith("Claude Desktop")]
    assert "said no" in line and "claude_desktop=extension" in line


def test_explicit_extension_runs_even_after_an_earlier_no(box):
    b, _config = desktop_box(box)
    b.deps["desktop_status"] = lambda: "wired, never connected"
    b.rec.desktop_declined = True
    result = apply(b, "claude_desktop=extension", *QUIET)
    assert len(opened(b.run)) == 1
    assert any("Click Install in Claude Desktop's window" in line for line in result["receipt"])


# --- the install folder: never moved, never cloned ---------------------------------------


def test_install_dir_must_be_this_clone(box, tmp_path):
    b = box()
    doc = plan_doc(b)
    elsewhere = tmp_path / "elsewhere"
    with pytest.raises(SetupError) as exc:
        plan.apply_install(
            b.ctx, doc, plan.parse_answers(doc, [f"install_dir={elsewhere}"]), deps=b.deps
        )
    assert exc.value.code == "EMB-73"
    named = exc.value.friendly + exc.value.fix
    assert str(elsewhere) in named and str(b.ctx.repo_root) in named
    assert b.rec.order == []  # nothing ran
    result = apply(b, f"install_dir={b.ctx.repo_root}", *QUIET)
    assert result["exit_code"] == 0


# --- the verb: one JSON document, human text on stderr ----------------------------------


def test_answers_json_result_shape(box, monkeypatch, capsys):
    b = box()
    code = answers_main(
        b, monkeypatch, ["install", "--answer", "updates=on", "--answer", "path_entry=no", "--json"]
    )
    doc = json.loads(capsys.readouterr().out)
    assert set(doc) == RESULT_KEYS
    assert (doc["schema"], doc["kind"]) == (1, "install-result")
    assert code == doc["exit_code"] == 3 and doc["ok"] is True
    [entry] = doc["pending"]
    assert set(entry) == {"id", "title"}
    assert doc["errors"] == []
    assert doc["receipt"] and all(isinstance(line, str) for line in doc["receipt"])
    assert set(doc["status"]) == STATUS_KEYS


def test_apply_human_output_goes_to_stderr(box, monkeypatch, capfd):
    b = box(console=Console(stderr=True, width=200))
    argv = ["install", "--answer", "updates=off", "--answer", "path_entry=no", "--json"]
    code = answers_main(b, monkeypatch, argv)
    out, err = capfd.readouterr()
    doc = json.loads(out)  # stdout is exactly one JSON document
    assert code == doc["exit_code"] == 0
    assert "Receipt" in err  # the wizard's own receipt
    for line in doc["receipt"]:
        assert line in err


def test_streamed_subprocess_output_never_reaches_stdout(box, monkeypatch, capfd):
    b = box(console=Console(stderr=True, width=200))
    b.deps["compose_up"] = lambda _c: runner.run(
        [sys.executable, "-c", "print('noise')"], stream=True
    )
    b.deps["wait_for_services"] = lambda _c: print("chatter")
    argv = ["install", "--answer", "updates=off", "--answer", "path_entry=no", "--json"]
    code = answers_main(b, monkeypatch, argv)
    out, err = capfd.readouterr()
    doc = json.loads(out)
    assert doc["kind"] == "install-result" and code == 0
    assert "noise" in err and "noise" not in out
    assert "chatter" in err and "chatter" not in out


def test_the_redirect_is_undone_when_the_body_raises(capfd):
    with pytest.raises(RuntimeError):
        with jsonout.stdout_to_stderr():
            os.write(1, b"inside\n")
            raise RuntimeError("boom")
    print("back", flush=True)
    os.write(1, b"fd-back\n")
    out, err = capfd.readouterr()
    assert "inside" in err and "inside" not in out
    assert "back" in out and "fd-back" in out


def test_without_json_the_receipt_is_printed_for_a_person(box, monkeypatch, capsys):
    b = box(console=Console(width=200))
    code = answers_main(
        b, monkeypatch, ["install", "--answer", "updates=off", "--answer", "path_entry=no"]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "Installed embeddington" in out
    with pytest.raises(json.JSONDecodeError):
        json.loads(out)


def test_answers_file_drives_the_verb(box, monkeypatch, capsys, tmp_path):
    b = box()
    answers = tmp_path / "answers.json"
    answers.write_text(json.dumps({"updates": "off", "path_entry": "no"}))
    code = answers_main(b, monkeypatch, ["install", "--answers", str(answers), "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert code == 0 and doc["pending"] == [] and doc["ok"] is True


def test_bad_answers_print_one_json_error_document(box, monkeypatch, capsys):
    b = box()
    code = answers_main(b, monkeypatch, ["install", "--answer", "colour=blue", "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert code == 1
    assert (doc["schema"], doc["kind"]) == (1, "install-result")
    assert doc["error"]["code"] == "EMB-73"
    assert b.rec.order == []


def test_plan_wins_over_answers_and_installs_nothing(box, monkeypatch, capsys):
    b = box()
    monkeypatch.setattr(cli, "main", lambda *a, **k: pytest.fail("the wizard must not run"))
    monkeypatch.setattr(plan, "apply_install", lambda *a, **k: pytest.fail("nothing is applied"))
    code = answers_main(b, monkeypatch, ["install", "--plan", "--json", "--answer", "updates=off"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["kind"] == "install-plan"


def test_a_run_that_fails_without_an_error_points_at_nothing_the_reader_lacks(box, monkeypatch):
    """A result read from a background run has no output "above" it."""
    b = box()
    monkeypatch.setattr(cli, "main", lambda *_a, **_k: 1)
    doc = apply(b)
    assert (doc["exit_code"], doc["errors"]) == (1, [])
    assert "The run didn't finish, and it gave no error." in doc["receipt"]
    assert not any("above" in line for line in doc["receipt"])


# --- R79: an update that finished with a failed release is not a stopped run --------------


def _release_update(failed=()):
    """A release update's import result: brazil and australia, ``failed`` ones with a card."""
    card = SetupError("EMB-41", "The download of australia failed.", "Run the update again.")
    rows = [
        {
            "release": name,
            "outcome": "failed" if name in failed else "updated",
            "applied": 0 if name in failed else 1,
            "incomplete": False,
            "mode": "follow-current" if name == "brazil" else "pinned",
            "repeats": 1,
            "card": card if name in failed else None,
        }
        for name in ("brazil", "australia")
    ]
    releases = {"outcomes": rows, "proposals": [], "warnings": [], "pruned": [], "chosen": []}
    return {"mode": "releases", "applied": 0, "cursor": None, "releases": releases}


def _mac_install(box):
    """An existing install on a Mac with Claude Desktop, so every after-run step applies."""
    b = box(platform="darwin", have=("brew", "claude"), state=ALL_GOOD)
    make_existing(b)
    (b.ctx.home / "Applications" / "Claude.app").mkdir(parents=True)
    config = b.ctx.home / "Library" / "Application Support" / "Claude"
    config.mkdir(parents=True)
    (config / "claude_desktop_config.json").write_text('{"mcpServers": {}}\n')
    return b


ASKED = ("updates=on", "updates_time=07:30", "path_entry=yes", "claude_desktop=config")


def _answer_update(b, monkeypatch, capsys, *more):
    argv = ["install", "--json"]
    for item in ("mode=update", *ASKED, *more):
        argv += ["--answer", item]
    code = answers_main(b, monkeypatch, argv)
    return code, json.loads(capsys.readouterr().out)


def test_an_update_where_a_release_failed_finishes_names_it_and_exits_1(box, monkeypatch, capsys):
    b = _mac_install(box)
    b.deps["run_import"] = lambda *_a, **_k: _release_update(failed=("australia",))

    code, doc = _answer_update(b, monkeypatch, capsys)

    receipt = doc["receipt"]
    assert not any("didn't finish" in line or "stopped" in line for line in receipt)
    assert "The update finished, but a release failed: australia." in receipt
    assert "EMB-41: The download of australia failed." in receipt
    assert "To fix it: Run the update again." in receipt
    assert [c["code"] for c in doc["errors"]] == ["EMB-41"]
    # Everything after the run still happened: the Claude line, Desktop, the proposals.
    (line,) = [line for line in receipt if line.startswith("Claude Code: connected")]
    assert "new Claude Code session" in line and "/mcp" in line  # where to look for it
    kinds = sorted(p.kind for p in pending.list_proposals(b.ctx))
    assert kinds == ["desktop-config", "path-entry", "schedule-install"]
    assert code == doc["exit_code"] == 1 and doc["ok"] is False  # as the menu path


def test_an_update_whose_releases_all_worked_says_updated_and_waits_on_its_proposals(
    box, monkeypatch, capsys
):
    b = _mac_install(box)
    b.deps["run_import"] = lambda *_a, **_k: _release_update()

    code, doc = _answer_update(b, monkeypatch, capsys)

    assert "Updated embeddington." in doc["receipt"] and doc["errors"] == []
    assert not any("release failed" in line for line in doc["receipt"])
    assert len(pending.list_proposals(b.ctx)) == 3
    assert code == doc["exit_code"] == 3 and doc["ok"] is True


def test_an_update_that_really_stopped_keeps_its_stopped_receipt(box, monkeypatch, capsys):
    b = _mac_install(box)
    b.rec.fail_at = "compose"

    code, doc = _answer_update(b, monkeypatch, capsys)

    assert any(line.startswith("The run stopped: EMB-31") for line in doc["receipt"])
    assert not any("finished" in line for line in doc["receipt"])
    assert pending.list_proposals(b.ctx) == []  # nothing is proposed after a stopped run
    assert code == doc["exit_code"] == 1 and doc["ok"] is False


# --- R81: a fresh install through the plan where one release failed ---------------------


def test_a_plan_install_holding_one_release_and_failing_the_other_says_so_and_exits_1(
    box, tmp_path, monkeypatch, capsys
):
    from tests.installer.engine.test_release_changes import sized_stack
    from tests.installer.test_release_wizard import journal, real_import

    b = box()
    stack = sized_stack(tmp_path / "stack")
    del stack.feeds["b"]  # b's download fails; a is added
    b.deps["run_import"] = real_import(stack, tmp_path)
    argv = ["install", "--json"]
    for item in ("updates=on", "updates_time=07:30", "path_entry=yes"):
        argv += ["--answer", item]

    code = answers_main(b, monkeypatch, argv)
    doc = json.loads(capsys.readouterr().out)

    receipt = doc["receipt"]
    assert "The install finished, but a release failed: b." in receipt
    assert not any("didn't finish" in line or "stopped" in line for line in receipt)
    (card_line,) = [line for line in receipt if line.startswith("EMB-41")]
    assert "b wasn't added:" in card_line
    assert any("embeddington releases add b" in line for line in receipt)
    (card,) = doc["errors"]  # once, though the wizard also journaled it
    assert card["code"] == "EMB-41" and card["fix_command"] == "embeddington releases add b"
    assert len(journal()) == 1
    kinds = sorted(p.kind for p in pending.list_proposals(b.ctx))
    assert kinds == ["path-entry", "schedule-install"]  # the steps after the run went ahead
    assert code == doc["exit_code"] == 1 and doc["ok"] is False


# --- R83: a plan run stopped after a release failed still reports that release's card ----


def _plan_install(b, monkeypatch, capsys):
    argv = ["install", "--json"]
    for item in ("updates=on", "updates_time=07:30", "path_entry=yes"):
        argv += ["--answer", item]
    code = answers_main(b, monkeypatch, argv)
    return code, json.loads(capsys.readouterr().out)


def test_a_plan_install_stopped_after_a_release_failed_lists_both_cards_once(
    box, tmp_path, monkeypatch, capsys
):
    from tests.installer.engine.test_release_changes import sized_stack
    from tests.installer.test_release_wizard import journal, real_import

    b = box()
    stack = sized_stack(tmp_path / "stack")
    del stack.feeds["b"]
    b.deps["run_import"] = real_import(stack, tmp_path)

    def stop(_console):
        raise SetupError("EMB-44", "The stores didn't answer.", "Start them.")

    b.deps["proof_of_life"] = stop

    code, doc = _plan_install(b, monkeypatch, capsys)

    assert [c["code"] for c in doc["errors"]] == ["EMB-44", "EMB-41"]
    assert doc["errors"][1]["summary"].startswith("b wasn't added:")
    assert any(line.startswith("EMB-41: b wasn't added:") for line in doc["receipt"])
    assert sorted(e["code"] for e in journal()) == ["EMB-41", "EMB-44"]  # each once
    assert code == doc["exit_code"] == 1


def test_a_plan_install_where_every_add_failed_lists_every_card(box, tmp_path, monkeypatch, capsys):
    from tests.installer.engine.test_release_changes import sized_stack
    from tests.installer.test_release_wizard import journal, real_import

    b = box()
    stack = sized_stack(tmp_path / "stack")
    del stack.feeds["a"], stack.feeds["b"]
    b.deps["run_import"] = real_import(stack, tmp_path)

    code, doc = _plan_install(b, monkeypatch, capsys)

    summaries = sorted(c["summary"][:15] for c in doc["errors"])
    assert summaries == ["a wasn't added:", "b wasn't added:"]
    assert len(journal()) == 2
    assert code == doc["exit_code"] == 1


def test_a_plan_update_whose_retried_import_raised_reports_only_the_stop(box, monkeypatch, capsys):
    """The first import's failed release was retried away: it isn't this run's card."""
    from installer import cli

    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    b = _mac_install(box)
    imports = [lambda: _release_update(failed=("australia",))]

    def run_import(*_a, **_k):
        if imports:
            return imports.pop()()
        raise SetupError("EMB-45", "The second import failed.", "Run it again.")

    def settling(_console):
        raise SetupError("EMB-44", "The stores are settling.", "Wait.")

    b.deps["run_import"], b.deps["proof_of_life"] = run_import, settling

    code, doc = _answer_update(b, monkeypatch, capsys)

    assert [c["code"] for c in doc["errors"]] == ["EMB-45"]
    assert code == 1


def test_a_plan_runs_receipt_carries_the_release_notes(box, monkeypatch, capsys):
    """R85: what the wizard's receipt notes (a half-added release finished first) is said."""
    b = _mac_install(box)
    note = (
        "b was half added by an earlier run; finished it first; drop it with "
        "`embeddington releases drop b` if you don't want it."
    )
    result = _release_update()
    result["releases"]["warnings"] = [note]
    b.deps["run_import"] = lambda *_a, **_k: result

    code, doc = _answer_update(b, monkeypatch, capsys)

    assert f"Note: {note}" in doc["receipt"]
    assert code == doc["exit_code"] == 3 and doc["ok"] is True  # waiting on its proposals


# --- Minor 3: a releases answer on an install that already exists isn't used ------------


def _existing_releases_update():
    """An update of an install that holds releases: no ``chosen``, since nothing was chosen."""
    result = _release_update()
    del result["releases"]["chosen"]
    return result


def test_a_releases_answer_an_existing_install_didnt_use_is_said_with_the_add_command(
    box, monkeypatch, capsys
):
    """It chooses a new install's releases; an install that holds releases adds one with
    embeddington releases add, so a caller is never left believing it was added."""
    b = _mac_install(box)
    b.deps["run_import"] = lambda *_a, **_k: _existing_releases_update()
    argv = ["install", "--json", "--answer", "releases=zurich"]
    for item in ("mode=update", *ASKED):
        argv += ["--answer", item]

    code = answers_main(b, monkeypatch, argv)
    doc = json.loads(capsys.readouterr().out)

    (line,) = [line for line in doc["receipt"] if "releases answer" in line]
    assert "wasn't used" in line and "embeddington releases add zurich" in line
    assert code == doc["exit_code"] == 3  # waiting on its proposals, as without the answer


def test_a_releases_answer_on_a_single_release_install_names_the_migrate(box, monkeypatch, capsys):
    b = _mac_install(box)
    b.deps["run_import"] = lambda *_a, **_k: {
        "mode": "diffs",
        "applied": 1,
        "cursor": "abc",
        "baseline": None,
        "adopted_from": None,
        "retires_on": None,
    }
    argv = ["install", "--json", "--answer", "releases=brazil,zurich"]
    for item in ("mode=update", *ASKED):
        argv += ["--answer", item]

    answers_main(b, monkeypatch, argv)
    doc = json.loads(capsys.readouterr().out)

    (line,) = [line for line in doc["receipt"] if "releases answer" in line]
    assert "wasn't used" in line
    assert "embeddington releases migrate --releases brazil,zurich" in line


def test_a_releases_answer_a_fresh_install_used_is_not_called_unused(box, monkeypatch, capsys):
    b = _mac_install(box)
    b.deps["run_import"] = lambda *_a, **_k: _release_update()  # carries "chosen"
    argv = ["install", "--json", "--answer", "releases=brazil"]
    for item in ("mode=update", *ASKED):
        argv += ["--answer", item]

    answers_main(b, monkeypatch, argv)
    doc = json.loads(capsys.readouterr().out)

    assert not any("releases answer" in line for line in doc["receipt"])


def test_a_releases_answer_naming_only_releases_the_install_holds_is_not_called_unused(
    box, monkeypatch, capsys
):
    """An install whose first try stopped after its first add reads as existing: its next
    run updates and adds what the first try recorded, so an answer naming only releases it
    now holds was honoured, and no line says otherwise."""
    b = _mac_install(box)
    b.deps["run_import"] = lambda *_a, **_k: _existing_releases_update()  # brazil, australia
    argv = ["install", "--json", "--answer", "releases=brazil,australia"]
    for item in ("mode=update", *ASKED):
        argv += ["--answer", item]

    answers_main(b, monkeypatch, argv)
    doc = json.loads(capsys.readouterr().out)

    assert not any("releases answer" in line for line in doc["receipt"])


def _existing_update_with_an_add():
    """An unfinished first install's next run: it updated brazil and added australia."""
    result = _existing_releases_update()
    result["releases"]["outcomes"][1]["outcome"] = "added"
    return result


def _releases_answer_lines(b, monkeypatch, capsys, answer, result):
    b.deps["run_import"] = lambda *_a, **_k: result
    argv = ["install", "--json", "--answer", f"releases={answer}"]
    for item in ("mode=update", *ASKED):
        argv += ["--answer", item]
    answers_main(b, monkeypatch, argv)
    doc = json.loads(capsys.readouterr().out)
    return [line for line in doc["receipt"] if "releases answer" in line]


def test_releases_all_on_a_run_that_added_a_release_is_not_called_unused(box, monkeypatch, capsys):
    """#195: "all" can't be filtered against the index, but a run that added a release did
    what the caller asked, so no line says its answer wasn't used."""
    lines = _releases_answer_lines(
        _mac_install(box), monkeypatch, capsys, "all", _existing_update_with_an_add()
    )
    assert lines == []


def test_releases_all_on_a_run_that_added_nothing_is_still_called_unused(box, monkeypatch, capsys):
    lines = _releases_answer_lines(
        _mac_install(box), monkeypatch, capsys, "all", _existing_releases_update()
    )
    (line,) = lines
    assert "wasn't used" in line and "embeddington releases add NAME" in line


def test_a_named_answer_still_names_what_wasnt_held_when_the_run_added_a_release(
    box, monkeypatch, capsys
):
    lines = _releases_answer_lines(
        _mac_install(box), monkeypatch, capsys, "brazil,zurich", _existing_update_with_an_add()
    )
    (line,) = lines
    assert "embeddington releases add zurich" in line and "releases add brazil" not in line


def test_an_unused_releases_answer_names_only_the_releases_not_held(box, monkeypatch, capsys):
    b = _mac_install(box)
    b.deps["run_import"] = lambda *_a, **_k: _existing_releases_update()
    argv = ["install", "--json", "--answer", "releases=brazil,zurich"]
    for item in ("mode=update", *ASKED):
        argv += ["--answer", item]

    answers_main(b, monkeypatch, argv)
    doc = json.loads(capsys.readouterr().out)

    (line,) = [line for line in doc["receipt"] if "releases answer" in line]
    assert "embeddington releases add zurich" in line
    assert "releases add brazil" not in line


def test_answers_json_writes_progress_when_env_set(box, monkeypatch, capsys, tmp_path):
    b = box()
    path = tmp_path / "p.jsonl"
    b.ctx = dataclasses.replace(b.ctx, env={**b.ctx.env, "EMBEDDINGTON_PROGRESS_FILE": str(path)})
    code = answers_main(b, monkeypatch, ["install", "--json", "--answer", "updates=off"])
    # Not 0: nobody answered `path_entry`, and its default is a change that waits for a person.
    assert (code, waiting_kinds(json.loads(capsys.readouterr().out))) == (3, ["path-entry"])
    first = json.loads(path.read_text().splitlines()[0])
    assert (first["step"], first["state"]) == ("check", "start")


def test_a_macs_install_proposes_the_schedule_though_the_crontab_cant_be_read(box):
    b = box(platform="darwin", run=MacRun("", fail_read=True))
    result = apply(b, "updates=on", "path_entry=no")
    assert result["errors"] == []
    (waits,) = pending.list_proposals(b.ctx)
    assert waits.kind == "schedule-install"
    assert schedule.UNREAD_RISK in waits.preview["before"]


HALF_SEVEN = NIGHTLY.replace("0 6", "30 7") + "\n"
IN_PLACE = "Nothing to change for schedule-install: it's already in place."


def nightly_lines(result):
    return [line for line in result["receipt"] if "ightly" in line or "schedule-" in line]


@pytest.mark.parametrize("login", [True, False], ids=["desktop", "ssh"])
@pytest.mark.parametrize("answers", [(), ("updates_time=other",), ("updates_time=07:30",)])
@pytest.mark.parametrize("mode", ["update", "repair"])
def test_a_macs_line_is_left_on_cron_by_updates_on(box, answers, login, mode):
    b = box(platform="darwin", run=MacRun(HALF_SEVEN, login=login), state=ALL_GOOD)
    make_existing(b)
    move = pending.propose(b.ctx, "schedule-move", {}, why="") if login else None
    if move:
        pending.reject(b.ctx, move.id)
    result = apply(b, f"mode={mode}", "updates=on", "path_entry=no", *answers)
    assert result["exit_code"] == 0 and result["pending"] == [] and result["errors"] == []
    assert nightly_lines(result) == [IN_PLACE]
    assert pending.list_proposals(b.ctx) == []
    assert b.run.tab == HALF_SEVEN and not launchd.present(b.ctx.home)


@pytest.mark.parametrize("login", [True, False], ids=["desktop", "ssh"])
def test_a_named_time_is_given_to_a_macs_line_at_once(box, login):
    others = "MAILTO=a\n0 1 * * * backup\n"
    b = box(platform="darwin", run=MacRun(others + HALF_SEVEN, login=login))
    result = apply(b, "updates=on", "updates_time=09:15", "path_entry=no")
    assert result["exit_code"] == 0 and result["pending"] == [] and result["errors"] == []
    assert nightly_lines(result) == ["Nightly updates: on, now at 09:15."]
    assert cron.installed_time(b.run) == "09:15" and b.run.tab.startswith(others)
    assert not launchd.present(b.ctx.home) and pending.list_proposals(b.ctx) == []
    assert settings.load(b.ctx).get("updates.time") == "09:15"


@pytest.mark.parametrize("fail_write", [False, True], ids=["saved", "refused"])
@pytest.mark.parametrize("answers", [(), ("updates_time=09:15",)], ids=["no time", "a time"])
def test_updates_on_ends_an_earlier_off_on_a_macs_cron(box, answers, fail_write):
    b = box(platform="darwin", run=MacRun(HALF_SEVEN, fail_write=fail_write))
    settings.remember(b.ctx, "updates.enabled", "off")  # said while the crontab was unreadable
    apply(b, "updates=on", "path_entry=no", *answers)
    assert not settings.nightly_turned_off(b.ctx)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_updates_on_that_nobody_said_keeps_an_earlier_off(box, platform):
    mac = {"run": MacRun(HALF_SEVEN)} if platform == "darwin" else {"crontab": HALF_SEVEN.strip()}
    b = box(platform=platform, state=ALL_GOOD, **mac)
    make_existing(b)
    settings.remember(b.ctx, "updates.enabled", "off")
    apply(b, "mode=update", "path_entry=no")
    assert settings.nightly_turned_off(b.ctx)


def test_a_named_time_goes_to_a_macs_agent_and_line_both(box):
    b = box(platform="darwin", run=MacRun(HALF_SEVEN))
    write_agent(b.ctx.home)  # at 06:00: the line's own time still leaves it to change
    result = apply(b, "updates=on", "updates_time=07:30", "path_entry=no")
    assert result["exit_code"] == 0 and nightly_lines(result) == [
        "Nightly updates: on, now at 07:30."
    ]
    assert launchd.installed_time(b.ctx.home) == cron.installed_time(b.run) == "07:30"


def test_a_named_time_a_macs_crontab_refuses_is_said_and_not_saved(box):
    b = box(platform="darwin", run=MacRun(HALF_SEVEN, fail_write=True))
    result = apply(b, "updates=on", "updates_time=09:15", "path_entry=no")
    assert result["exit_code"] == 0 and result["errors"] == [] and result["pending"] == []
    [said] = [line for line in result["receipt"] if line.startswith("EMB-62")]
    assert "the update time wasn't changed" in said and "crontab -e" in said
    assert b.run.tab == HALF_SEVEN and settings.load(b.ctx).get("updates.time") is None


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
def test_a_named_time_off_a_mac_still_waits_for_a_person(box, platform):
    b = box(platform=platform, crontab=HALF_SEVEN.strip())
    result = apply(b, "updates=on", "updates_time=09:15", "path_entry=no")
    [waiting] = pending.list_proposals(b.ctx)
    assert (waiting.kind, waiting.params) == ("schedule-install", {"time": "09:15"})
    assert result["exit_code"] == 3 and crontab_only_read(b.run)


def test_a_macs_off_with_an_unreadable_crontab_waits_for_a_person(box):
    b = box(platform="darwin", run=MacRun(NIGHTLY, fail_read=True))
    apply(b, "updates=off", "path_entry=no")
    assert [p.kind for p in pending.list_proposals(b.ctx)] == ["schedule-remove"]
    assert settings.load(b.ctx).get("updates.enabled") != "off"


NO_NEW_CODE = "git pull failed (local changes?) — updating what I can."
THE_REST = "The rest was updated: the containers, the data and the settings."


def test_an_answered_update_without_the_new_code_says_what_was_updated(box, monkeypatch, capsys):
    b = _mac_install(box)
    b.deps["run_import"] = lambda *_a, **_k: _release_update()
    b.deps["git_pull"] = lambda _console: RunResult(1, "", "Not possible to fast-forward")

    code, doc = _answer_update(b, monkeypatch, capsys)

    assert doc["receipt"][0] == NO_NEW_CODE  # as in an update's own receipt
    assert doc["receipt"][1].startswith(THE_REST) and " update" in doc["receipt"][1]
    assert "Updated embeddington." not in doc["receipt"]
    assert (code, doc["errors"]) == (3, [])  # its proposals wait, as after any update


def test_an_answered_update_without_code_or_a_release_claims_neither(box, monkeypatch, capsys):
    b = _mac_install(box)
    b.deps["run_import"] = lambda *_a, **_k: _release_update(failed=("australia",))
    b.deps["git_pull"] = lambda _console: RunResult(1, "", "Not possible to fast-forward")

    _code, doc = _answer_update(b, monkeypatch, capsys)

    assert doc["receipt"][0] == NO_NEW_CODE
    assert "The update finished, but a release failed: australia." in doc["receipt"]
    assert not any(line.startswith(("The rest was", "Updated")) for line in doc["receipt"])


def test_an_answered_update_names_the_packages_it_could_not_refresh(box, monkeypatch, capsys):
    b = _mac_install(box)
    b.deps["run_import"] = lambda *_a, **_k: _release_update()
    b.deps["git_changed_files"] = lambda _pre: ["pyproject.toml"]
    b.deps["resync_venv"] = lambda _console: RunResult(1, "", "no")

    _code, doc = _answer_update(b, monkeypatch, capsys)

    assert doc["receipt"][0] == "Updated embeddington."
    assert doc["receipt"][1].startswith("Dependency re-sync failed")


@pytest.mark.parametrize("failed", [(), ("australia",)], ids=["tools-only", "a-release-too"])
def test_an_answered_update_whose_claude_tools_fail_warns(box, monkeypatch, capsys, failed):
    b = _mac_install(box)
    b.deps["run_import"] = lambda *_a, **_k: _release_update(failed=failed)
    b.deps["smoke_test_server"] = lambda: ("missing-tools", "kg_path")

    code, doc = _answer_update(b, monkeypatch, capsys)

    receipt = doc["receipt"]
    assert ("Updated embeddington." in receipt) is (not failed)
    at = receipt.index("A warning: the check of the Claude tools failed.")
    assert receipt[at + 1].startswith("EMB-52: ") and "kg_path" in receipt[at + 1]
    assert receipt[at + 2].startswith("To fix it: ")
    [card] = doc["warnings"]
    assert card["code"] == "EMB-52" and set(card) == set(cards.card(SetupError("EMB-52", "", "")))
    assert [c["code"] for c in doc["errors"]] == ["EMB-41"] * len(failed)
    assert code == doc["exit_code"] == (1 if failed else 3) and doc["ok"] is (not failed)
    assert [run["warnings"] for run in history.read(b.ctx.state_dir())] == [["EMB-52"]]


def test_an_answered_install_has_no_warnings_from_the_check_before_claude_desktop(box):
    """Desktop's own line says that; only an update checks the tools as a step."""
    b, _config = desktop_box(box)
    b.deps["smoke_test_server"] = lambda: ("deps", "no module named mcp")
    result = apply(b, "claude_desktop=extension", *QUIET)
    assert (result["exit_code"], result["warnings"]) == (0, [])


# --- answers to questions that aren't asked here ---------------------------------------------


def shell(b, *, claude=True, path="/usr/bin"):
    """The same machine from another shell: its PATH, and whether it finds Claude Code."""
    env = {**b.ctx.env, "SHELL": "/bin/zsh", "PATH": path}
    which = b.ctx.which
    b.ctx = dataclasses.replace(
        b.ctx, env=env, which=lambda name: which(name) if claude or name != "claude" else None
    )
    return b


def on_path(b):
    return f"{b.ctx.home / '.local' / 'bin'}:/usr/bin"


@pytest.mark.parametrize("claude", [True, False])
@pytest.mark.parametrize("found", [True, False])
def test_an_answer_that_another_shell_does_not_ask_for_is_left_out(box, claude, found):
    b = box()
    shell(b, claude=claude, path=on_path(b) if found else "/usr/bin")
    doc = plan_doc(b)
    asked = {q["id"] for q in doc["questions"]}
    assert ("claude_code" in asked, "path_entry" in asked) == (claude, not found)
    got = plan.parse_answers(doc, ["claude_code=yes", "path_entry=yes", "updates=off"])
    left = {} if claude else {"claude_code": "yes"}
    left |= {"path_entry": "yes"} if found else {}
    assert got.left_out == left
    assert set(got) == asked and got.given == {"claude_code", "path_entry", "updates"} - set(left)
    receipt = plan.apply_install(b.ctx, doc, got, deps=b.deps)["receipt"]
    said = [line for line in receipt if line.startswith("Left out")]
    assert len(said) == (1 if left else 0)
    for qid in left:
        assert qid in said[0]
    if not claude:
        assert "Claude Code wasn't found" in said[0]


def kept_answers(b, **answers):
    """The answers a run in the background keeps for the run that goes on after it."""
    copy = background.folder(b.ctx.state_dir()) / "answers.json"
    copy.write_text(json.dumps(answers))
    return str(copy)


def defaults_named(receipt):
    return [line for line in receipt if "the default was used" in line]


def test_the_receipt_names_the_defaults_that_the_kept_answers_leave_open(box, monkeypatch, capsys):
    """The first shell didn't find Claude Code, so nobody was asked; this one connects it."""
    b = box()
    kept = kept_answers(b, runtime="use", updates="off", path_entry="no")
    asked = {q["id"]: q["default"] for q in plan_doc(b)["questions"]}
    assert asked["claude_code"] == "yes"
    answers_main(b, monkeypatch, ["install", "--answers", kept, "--json"])
    said = defaults_named(json.loads(capsys.readouterr().out)["receipt"])
    open_ones = set(asked) - {"runtime", "updates", "path_entry"}
    assert len(said) == 1 and "claude_code (yes)" in said[0]
    for qid in open_ones - {"updates_time"}:
        assert f"{qid} ({asked[qid]})" in said[0]
    assert "updates_time" not in said[0]  # there is no nightly update to have a time
    for qid in ("runtime", "updates (", "path_entry"):
        assert qid not in said[0]


def test_a_nightly_time_nobody_gave_is_named(box, monkeypatch, capsys):
    b = box()
    answers_main(b, monkeypatch, ["install", "--answers", kept_answers(b, updates="on"), "--json"])
    said = defaults_named(json.loads(capsys.readouterr().out)["receipt"])
    assert "updates_time (" in said[0]


def test_kept_answers_that_answer_everything_name_no_default(box, monkeypatch, capsys):
    b = box()
    everything = {q["id"]: q["default"] for q in plan_doc(b)["questions"]}
    argv = ["install", "--answers", kept_answers(b, **everything), "--json"]
    answers_main(b, monkeypatch, argv)
    assert defaults_named(json.loads(capsys.readouterr().out)["receipt"]) == []


def test_answers_a_person_just_gave_name_no_default(box, monkeypatch, capsys, tmp_path):
    """Only what comes from an earlier run can surprise; the plan was just read otherwise."""
    b = box()
    own = tmp_path / "answers.json"
    own.write_text('{"updates": "off"}')
    answers_main(b, monkeypatch, ["install", "--answers", str(own), "--json"])
    assert defaults_named(json.loads(capsys.readouterr().out)["receipt"]) == []


def test_an_answer_for_claude_desktop_is_left_out_where_it_is_not_found(box):
    b = box()
    got = plan.parse_answers(plan_doc(b), ["claude_desktop=extension"])
    assert got.left_out == {"claude_desktop": "extension"} and "claude_desktop" not in got


@pytest.mark.parametrize("bad", ["claude_code=maybe", "path_entry=extension", "claude_desktop=yes"])
def test_a_wrong_value_is_refused_also_where_its_question_is_not_asked(box, bad):
    b = box()
    shell(b, claude=False, path=on_path(b))
    with pytest.raises(SetupError) as exc:
        plan.parse_answers(plan_doc(b), [bad])
    assert exc.value.code == "EMB-73" and bad.partition("=")[2] in exc.value.friendly


def test_what_may_be_left_out_takes_what_its_question_takes(box, monkeypatch):
    """The values are kept apart from the questions, as the question isn't there to ask."""
    b = box(platform="darwin", have=("claude", "brew"))
    shell(b)
    (b.ctx.home / "Applications" / "Claude.app").mkdir(parents=True)
    asked = {q["id"]: [o["value"] for o in q["options"]] for q in plan_doc(b)["questions"]}
    # Those about Windows are asked only in WSL2: test_windows_answers.py compares them.
    known = {
        qid: list(values)
        for qid, (values, _why) in plan.SOMETIMES_ASKED.items()
        if not qid.startswith("windows_")
    }
    assert known == {qid: asked.get(qid) for qid in known}


@pytest.mark.parametrize("answer", [(), ("claude_code=yes",)], ids=["refreshed", "connected"])
def test_an_answered_update_that_cannot_move_the_claude_server_warns(
    box, monkeypatch, capsys, answer
):
    b = _mac_install(box)
    b.deps["run_import"] = lambda *_a, **_k: _release_update()
    b.deps["mcp_deps_installed"] = lambda: False
    error = SetupError("EMB-51", "Moving the MCP server failed.", "Run pip.")
    failed = WiringResult("failed", "not-run", "not-offered", error=error)
    b.deps["ensure_claude_wiring"] = lambda _console: failed
    b.deps["claude_wiring"] = lambda _console, _yes, _input_fn: failed

    _code, doc = _answer_update(b, monkeypatch, capsys, *answer)

    receipt = doc["receipt"]
    at = receipt.index("A warning: the packages of Claude's server couldn't be installed.")
    assert receipt[at + 1] == "EMB-51: Moving the MCP server failed."
    assert receipt[at + 2] == "To fix it: Run pip."
    assert [card["code"] for card in doc["warnings"]] == ["EMB-51"]
    assert (doc["ok"], doc["errors"]) == (True, [])


# --- what a run says of the changes it leaves waiting (issue 274) -------------------------

EARLY = "0 3 * * * cd /srv/embeddington && .venv/bin/embeddington-setup --update --yes"


def told(b, *items):
    """Run the answers: each step's end that isn't a plain "done", the history's ``waiting``,
    the exit code and the kinds that wait."""
    doc, ends = plan_doc(b), []

    def on_step(step, state, detail=None):
        if state not in ("start", "done"):
            ends.append((step, state, detail))

    answers = plan.parse_answers(doc, list(items))
    result = plan.apply_install(b.ctx, doc, answers, deps=b.deps, on_step=on_step)
    entry = history.read(cli._state_dir())[0]
    return ends, entry["waiting"], result["exit_code"], waiting_kinds(result)


def turned_off(b):
    settings.save(b.ctx, {"updates.enabled": "off"})
    b.deps["install_cron"] = lambda *_a: "turned-off"


def line_there(b):
    b.deps["cron_present"] = lambda: True
    b.deps["install_cron"] = lambda *_a: "already"


@pytest.mark.parametrize("mode", ["install", "update"])
@pytest.mark.parametrize(
    ("before", "machine", "items", "step", "kind"),
    [
        (turned_off, {}, ("updates=on", "path_entry=no"), "updates", "schedule-install"),
        (line_there, {"crontab": NIGHTLY}, ("updates=on", "updates_time=03:00", "path_entry=no"),
         "updates", "schedule-install"),
        (line_there, {"crontab": NIGHTLY}, ("updates=off", "path_entry=no"),
         "updates", "schedule-remove"),
        (lambda b: None, {}, ("updates=off", "path_entry=yes"), "command", "path-entry"),
        (lambda b: None, {}, (*QUIET, "claude_desktop=config"), "claude", "desktop-config"),
    ],
    ids=["on-after-off", "new-time", "off", "path", "desktop"],
)  # fmt: skip
def test_a_step_waits_when_its_answer_leaves_a_change(
    box, mode, before, machine, items, step, kind
):
    desktop_app = {"platform": "darwin"} if kind == "desktop-config" else {}
    b = box(state=FRESH if mode == "install" else ALL_GOOD, **machine, **desktop_app)
    if mode == "update":
        make_existing(b)
        items = ("mode=update", *items)
    if kind == "desktop-config":
        (b.ctx.home / "Library" / "Application Support" / "Claude").mkdir(parents=True)
    before(b)
    assert told(b, *items) == ([(step, "waiting", kind)], True, 3, [kind])


@pytest.mark.parametrize("mode", ["install", "update"])
def test_a_step_waits_for_nothing_when_its_change_is_in_place(box, mode):
    b = box(state=FRESH if mode == "install" else ALL_GOOD, crontab=EARLY)
    if mode == "update":
        make_existing(b)
    line_there(b)
    items = ("mode=update",) if mode == "update" else ()
    ends = told(b, *items, "updates=on", "updates_time=03:00", "path_entry=no")
    assert ends == ([], False, 0, [])


def test_a_mac_whose_agent_gets_a_new_time_waits(box, monkeypatch):
    b = box(platform="darwin", run=MacRun(), state=ALL_GOOD)
    make_existing(b)
    write_agent(b.ctx.home)
    line_there(b)
    got = told(b, "mode=update", "updates=on", "updates_time=03:00", "path_entry=no")
    assert got == ([("updates", "waiting", "schedule-install")], True, 3, ["schedule-install"])


@pytest.mark.parametrize("mode", ["install", "update"])
def test_a_run_that_stops_after_a_step_leaves_nothing_waiting(box, mode):
    """It proposes its changes only at its end, so a run that never gets there left none."""
    b = box(state=FRESH if mode == "install" else ALL_GOOD)
    if mode == "update":
        make_existing(b)

    def stops():
        raise SetupError("EMB-99", "it stopped here", "fix it")

    b.deps["record_install_path"] = stops
    items = ("mode=update",) if mode == "update" else ()
    ends, waits, code, kinds = told(b, *items, "updates=on", "path_entry=yes")
    assert ("updates", "waiting", "schedule-install") in ends
    assert (waits, code, kinds) == (False, 1, [])
    assert pending.list_proposals(b.ctx) == []


def test_a_stopped_run_waits_for_what_an_earlier_one_left_in_pending(box):
    b = box()
    pending.propose(b.ctx, "schedule-install", {"time": "06:00"}, why="earlier")

    def stops():
        raise SetupError("EMB-99", "it stopped here", "fix it")

    b.deps["record_install_path"] = stops
    assert told(b, "updates=on", "path_entry=no")[1:3] == (True, 1)


def test_a_forecast_that_breaks_does_not_end_the_run(box, monkeypatch):
    b = box()
    monkeypatch.setattr(pending, "would_wait", lambda *_a, **_k: 1 / 0)
    ends, waits, code, kinds = told(b, "updates=on", "path_entry=yes")
    assert (ends, waits, code) == ([], False, 3)  # the changes wait all the same
    assert sorted(kinds) == ["path-entry", "schedule-install"]
