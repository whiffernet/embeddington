"""Unattended runs queue preview-first changes as Pending proposals instead of skipping them."""

import dataclasses
import io
from types import SimpleNamespace

import pytest
from rich.console import Console

from installer import cli, cron, docker_ladder, errors, launchd
from installer.claude_step import WiringResult
from installer.engine import pending, settings
from installer.runner import RunResult
from installer.state import InstallState
from tests.installer.conftest import FakeRun
from tests.installer.engine.test_appliers_schedule import (
    OTHERS,
    MacRun,
    agent_of,
    cron_job,
    mac,
)
from tests.installer.test_cli import Recorder, make_deps

ABSENT = RunResult(127, "", "not found")


def no_runtime(cmd, **_kw):
    return ABSENT


UNATTENDED = ["--yes"]


def waiting_ids(ctx):
    return sorted(p.id for p in pending.list_proposals(ctx))


def run_unattended(ctx, argv, *, path="pending-unattended", rec=None, cron="skipped-unattended"):
    """Run the wizard unattended on stubbed steps with the real queue; return (code, text)."""
    rec = rec or Recorder()
    queue = cli._ProposalQueue(lambda: ctx)
    deps = make_deps(rec)
    deps["propose"] = queue.propose
    deps["waiting"] = queue.waiting
    deps["offer_path_entry"] = lambda console, assume_yes, input_fn: path
    deps["install_cron"] = lambda console, assume_yes, input_fn: cron
    out = Console(file=io.StringIO(), force_terminal=False, width=200)
    code = cli.main(argv, console=out, deps=deps, input_fn=lambda: "")
    return code, out.file.getvalue()


def only_reads(run):
    return all(call["cmd"][:2] == ["crontab", "-l"] for call in run.calls)


def test_yes_install_proposes_schedule_and_path(ctx_factory):
    run = FakeRun()
    ctx = ctx_factory(assume_yes=True, run=run)
    code, text = run_unattended(ctx, UNATTENDED)
    assert code == 0
    proposals = {p.kind: p for p in pending.list_proposals(ctx)}
    assert set(proposals) == {"schedule-install", "path-entry"}
    assert proposals["schedule-install"].params == {"time": "06:00"}
    assert "Waiting for you" in text
    for p in proposals.values():
        assert f"embeddington approve {p.id}" in text
        assert p.preview["title"] in text
    # Nothing was applied: the crontab was only read and no profile was written.
    assert only_reads(run)
    assert not (ctx.home / ".zshrc").exists()


def test_two_unattended_updates_leave_one_pending_entry(ctx_factory):
    run = FakeRun()
    ctx = ctx_factory(assume_yes=True, run=run)
    from installer.state import InstallState

    state = InstallState(True, True, True, True, True, True)
    for _ in range(2):
        code, _text = run_unattended(ctx, ["--update", "--yes"], rec=Recorder(state=state))
        assert code == 0
        if _ == 0:
            first = waiting_ids(ctx)
    assert len(first) == 2
    assert waiting_ids(ctx) == first
    assert only_reads(run)


def test_interactive_receipt_has_no_waiting_section(ctx_factory):
    ctx = ctx_factory(run=FakeRun())
    code, text = run_unattended(ctx, [], path="on-path", cron="installed")
    assert code == 0
    assert "Waiting for you" not in text
    assert waiting_ids(ctx) == []


def test_waiting_titles_cannot_inject_markup(ctx_factory):
    ctx = ctx_factory(assume_yes=True, run=FakeRun())
    queue = cli._ProposalQueue(lambda: ctx)
    queue.propose("path-entry", {}, "why")
    queue._waiting[0] = ("[bold red]evil[/] \x1b[31mtitle", queue._waiting[0][1])
    out = Console(file=io.StringIO(), force_terminal=True, width=200)
    cli._waiting_section(out, {"waiting": queue.waiting})
    text = out.file.getvalue()
    assert "[bold red]evil[/]" in text
    assert "\x1b[31m" not in text


def test_path_entry_for_an_unsupported_shell_keeps_the_manual_note(ctx_factory):
    ctx = ctx_factory(assume_yes=True, run=FakeRun(), env={"SHELL": "/bin/sh"})
    code, text = run_unattended(ctx, UNATTENDED)
    assert code == 0
    assert [p.kind for p in pending.list_proposals(ctx)] == ["schedule-install"]
    assert "add ~/.local/bin to your PATH" in text
    assert "path-entry" not in text


def test_unattended_run_does_not_repropose_a_rejected_change(ctx_factory):
    ctx = ctx_factory(assume_yes=True, run=FakeRun())
    run_unattended(ctx, UNATTENDED)
    path_entry = next(p for p in pending.list_proposals(ctx) if p.kind == "path-entry")
    pending.reject(ctx, path_entry.id)
    code, text = run_unattended(ctx, UNATTENDED)
    assert code == 0
    assert [p.kind for p in pending.list_proposals(ctx)] == ["schedule-install"]
    assert path_entry.id not in text
    assert path_entry.preview["title"] not in text
    on_disk = list((ctx.state_dir() / "pending").glob("path-entry-*.json"))
    assert len(on_disk) == 1


def test_an_explicit_proposal_after_a_rejection_still_goes_through(ctx_factory):
    ctx = ctx_factory(run=FakeRun())
    first = pending.propose(ctx, "path-entry", {}, why="")
    pending.reject(ctx, first.id)
    again = pending.propose(ctx, "path-entry", {}, why="")
    assert again.status == "pending" and again.id != first.id


def test_skip_if_rejected_returns_the_rejected_entry_and_writes_nothing(ctx_factory):
    ctx = ctx_factory(run=FakeRun())
    first = pending.propose(ctx, "path-entry", {}, why="")
    pending.reject(ctx, first.id)
    files = sorted((ctx.state_dir() / "pending").iterdir())
    got = pending.propose(ctx, "path-entry", {}, why="", skip_if_rejected=True)
    assert (got.id, got.status) == (first.id, "rejected")
    assert sorted((ctx.state_dir() / "pending").iterdir()) == files


def test_an_unattended_update_with_a_corrupt_settings_file_completes_and_leaves_it(
    ctx_factory,
):
    """M-11: the nightly update reads settings.toml only for the schedule time; a file it
    can't parse means the default time, never a failed update or a rewritten file."""
    from installer.state import InstallState

    ctx = ctx_factory(assume_yes=True, run=FakeRun())
    path = ctx.state_dir() / settings.SETTINGS_NAME
    path.parent.mkdir(parents=True)
    path.write_bytes(b"[updates]\ntime = \n")  # not valid TOML
    before = path.read_bytes()
    state = InstallState(True, True, True, True, True, True)
    code, _text = run_unattended(ctx, ["--update", "--yes"], rec=Recorder(state=state))
    assert code == 0
    assert path.read_bytes() == before
    schedule = [p for p in pending.list_proposals(ctx) if p.kind == "schedule-install"]
    assert [p.params for p in schedule] == [{"time": "06:00"}]


def _rejected_then_proposed_again(ctx, kind, params):
    first = pending.propose(ctx, kind, params, why="")
    assert first.status == "pending"
    pending.reject(ctx, first.id)
    files = sorted((ctx.state_dir() / "pending").iterdir())
    got = pending.propose(ctx, kind, params, why="", skip_if_rejected=True)
    assert (got.id, got.status) == (first.id, "rejected")
    assert sorted((ctx.state_dir() / "pending").iterdir()) == files
    assert pending.list_proposals(ctx) == []  # nothing queued


def test_a_rejected_schedule_install_stays_rejected(ctx_factory):
    """The nightly run proposes the schedule again every night: a person's no stands."""
    _rejected_then_proposed_again(ctx_factory(run=FakeRun()), "schedule-install", {"time": "06:00"})


def test_a_rejected_runtime_install_stays_rejected(ctx_factory, monkeypatch):
    from installer.engine import appliers

    monkeypatch.setattr(appliers, "_read_os_release", lambda: 'ID=ubuntu\nID_LIKE="debian"\n')
    ctx = dataclasses.replace(
        ctx_factory(platform="linux", run=no_runtime), exists=lambda _p: False
    )
    _rejected_then_proposed_again(ctx, "runtime-install", {"runtime": "docker-engine"})


def proposed_time(ctx):
    queue = cli._ProposalQueue(lambda: ctx)
    assert queue.propose("schedule-install", {}, "why")
    [proposal] = pending.list_proposals(ctx)
    return proposal.params["time"]


def test_schedule_time_defaults_to_six(ctx_factory):
    assert proposed_time(ctx_factory(assume_yes=True, run=FakeRun())) == "06:00"


def test_schedule_time_uses_the_saved_setting(ctx_factory):
    ctx = ctx_factory(assume_yes=True, run=FakeRun())
    settings.save(ctx, {"updates.time": "07:45"})
    assert proposed_time(ctx) == "07:45"


def test_schedule_time_prefers_the_time_already_in_the_crontab(ctx_factory):
    from installer import cron

    line = cron.cron_line(ctx_factory().repo_root, time="09:15") + "\n"
    ctx = ctx_factory(assume_yes=True, run=FakeRun([RunResult(0, line, "")] * 3))
    settings.save(ctx, {"updates.time": "07:45"})
    assert settings.schedule_install_params(ctx) == {"time": "09:15"}


def emb20(ctx, *, platform, os_release="", propose=None, brew=True):
    out = Console(file=io.StringIO(), width=200)
    with pytest.raises(errors.SetupError) as exc:
        docker_ladder.ensure_docker(
            out,
            FakeRun([ABSENT]),
            platform=platform,
            assume_yes=True,
            which=(lambda n: "/opt/homebrew/bin/brew" if brew and n == "brew" else None),
            os_release_text=os_release,
            input_fn=lambda: "",
            sleep=lambda s: None,
            exists=lambda p: False,
            env={"PATH": "/usr/bin"},
            home="/home/tester",
            propose=propose,
        )
    return exc.value


def test_emb20_under_yes_names_the_approve_id(ctx_factory):
    ctx = ctx_factory(assume_yes=True, run=no_runtime, platform="darwin")
    ctx = dataclasses.replace(ctx, which={"brew": "/opt/homebrew/bin/brew"}.get)
    queue = cli._ProposalQueue(lambda: ctx)
    err = emb20(ctx, platform="macos", propose=queue.propose)
    assert err.code == "EMB-20"
    [proposal] = pending.list_proposals(ctx)
    assert proposal.kind == "runtime-install" and proposal.params == {"runtime": "orbstack"}
    assert f"embeddington approve {proposal.id}" in err.fix


def test_emb20_on_linux_proposes_docker_engine(ctx_factory):
    ctx = ctx_factory(assume_yes=True, run=no_runtime, platform="linux")
    queue = cli._ProposalQueue(lambda: ctx)
    err = emb20(
        ctx, platform="linux", os_release="ID=ubuntu\nID_LIKE=debian\n", propose=queue.propose
    )
    [proposal] = pending.list_proposals(ctx)
    assert proposal.params == {"runtime": "docker-engine"}
    assert f"embeddington approve {proposal.id}" in err.fix


def test_emb20_without_a_propose_callable_is_unchanged():
    err = emb20(None, platform="macos", propose=None)
    assert err.code == "EMB-20"
    assert "embeddington approve" not in err.fix


def test_emb20_when_proposing_fails_keeps_the_old_text():
    def refuse(kind, params, why):
        raise errors.SetupError("EMB-72", "no", "no")

    err = emb20(None, platform="macos", propose=refuse)
    assert err.code == "EMB-20"
    assert "embeddington approve" not in err.fix


def test_emb20_without_an_installable_runtime_proposes_nothing():
    calls = []
    err = emb20(
        None, platform="macos", brew=False, propose=lambda *a: calls.append(a) or "x-000000"
    )
    assert err.code == "EMB-20" and calls == []


WENT_WRONG = "Auto-updates: something went wrong, see the error above"
MAC_LINE = "30 7 * * * cd /x && .venv/bin/embeddington-setup --yes\n"


def test_a_macs_refused_schedule_is_not_called_not_set_up(ctx_factory, monkeypatch):
    # crontab -l, then `launchctl print gui/<uid>`: a line and nobody logged in.
    answers = {"crontab": RunResult(0, MAC_LINE, ""), "launchctl": RunResult(125, "", "")}

    def run(cmd, **_kw):
        return answers.get(cmd[0], RunResult(0, "", ""))

    monkeypatch.setattr(cli.sys, "platform", "darwin")
    ctx = ctx_factory(assume_yes=True, run=run, platform="darwin")
    code, text = run_unattended(ctx, UNATTENDED)
    assert code == 0
    assert "EMB-62" in text
    assert "Auto-updates: not changed, see the error above" in text
    assert "not set up" not in text
    assert "schedule-install" not in [p.kind for p in pending.list_proposals(ctx)]


@pytest.mark.parametrize("platform", ["darwin", "linux"])
@pytest.mark.parametrize("how", ["refresh failed", "queue refused"])
def test_a_macs_update_whose_schedule_failed_is_not_called_current(monkeypatch, platform, how):
    from installer.state import InstallState

    monkeypatch.setattr(cli.sys, "platform", platform)
    rec = Recorder(state=InstallState(True, True, True, True, True, True))
    deps = make_deps(rec)
    # Nothing else to report, so that the "already current" sentence is due.
    deps["ensure_claude_wiring"] = lambda _c: WiringResult("present", "verified", "current")
    if how == "refresh failed":
        deps["cron_present"] = lambda: True
        deps["refresh_cron"] = lambda _c: "failed"
    else:

        def refuse(*_a):
            raise errors.SetupError("EMB-62", "can't from here", "log in")

        deps["propose"] = refuse
    out = Console(file=io.StringIO(), force_terminal=False, width=200)
    assert cli.main(["--update", "--yes"], console=out, deps=deps, input_fn=lambda: "") == 0
    text = out.file.getvalue()
    if platform == "darwin":
        assert WENT_WRONG in text and "already current" not in text
        assert "One-time upgrades applied" not in text
    else:
        assert WENT_WRONG not in text and "already current" in text


# --- a Mac's update: renew what is there, offer the move off cron -------------------------

MOVE_WHY = (
    "Your Mac skips the nightly update when it is asleep at that time. "
    "macOS's own scheduler catches up."
)
CRON_RENEWED = "Auto-updates: cron refreshed to the current self-upgrading form"
AGENT_RENEWED = "Auto-updates: the nightly schedule was renewed"
MOVED_WRONG = "✗ Nightly updates: something went wrong, see the error above"


def mac_update(monkeypatch, ctx, argv=("--update", "--yes"), input_fn=lambda: ""):
    """One run with the production schedule steps and the real queue, on ``ctx``'s Mac."""
    monkeypatch.setattr(cli.sys, "platform", ctx.platform.replace("wsl2", "linux"))
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: ctx.home))
    real = cli._production_deps(ctx.repo_root, SimpleNamespace(yes=True), ctx.run)
    queue = cli._ProposalQueue(lambda: ctx)
    rec = Recorder(state=InstallState(True, True, True, True, True, True))
    deps = make_deps(rec)
    for name in (
        "cron_present",
        "cron_time",
        "scheduler",
        "schedule_unknown",
        "asks_windows",
        "refresh_cron",
        "move_due",
    ):
        deps[name] = real[name]
    deps["install_cron"] = lambda console, assume_yes, input_fn: cli.offer_nightly(
        console, ctx, assume_yes=assume_yes, input_fn=input_fn
    )
    deps["propose"], deps["waiting"] = queue.propose, queue.waiting
    deps["ensure_claude_wiring"] = lambda _c: WiringResult("present", "verified", "current")
    out = Console(file=io.StringIO(), force_terminal=False, width=1000)
    steps = []
    code = cli.main(
        list(argv),
        console=out,
        deps=deps,
        input_fn=input_fn,
        on_step=lambda *a: steps.append(a),
    )
    return code, out.file.getvalue(), steps


def marked(steps):
    return [s for s in steps if s[1] == "waiting"]


def moves(ctx):
    return [p for p in pending.list_proposals(ctx) if p.kind == "schedule-move"]


def stale_agent(ctx, time="07:30"):
    """An agent from before the clone moved."""
    launchd.install(MacRun(), "/old/emb", time=time, which=lambda _n: None, env={}, home=ctx.home)


def launchctl_calls(run):
    return [c for c in run.calls if c[0] == "launchctl"]


@pytest.mark.parametrize("changed", ["clone", "runtime"])
def test_a_macs_update_renews_the_agent(ctx_factory, monkeypatch, changed):
    run = MacRun(OTHERS)
    ctx = mac(ctx_factory, run)
    monkeypatch.setattr("shutil.which", lambda *_a, **_k: "/opt/one/docker")
    if changed == "clone":
        stale_agent(ctx)
    else:
        launchd.install(MacRun(), ctx.repo_root, time="07:30", env=ctx.env, home=ctx.home)
        monkeypatch.setattr("shutil.which", lambda *_a, **_k: "/opt/two/docker")
    code, text, steps = mac_update(monkeypatch, ctx)
    assert code == 0 and AGENT_RENEWED in text and "cron" not in text
    written = agent_of(ctx).decode()
    assert str(ctx.repo_root) in written
    assert ("/opt/two" if changed == "runtime" else "/opt/one") in written
    assert run.verbs() == ["enable", "bootout", "bootstrap"]
    assert moves(ctx) == [] and marked(steps) == []


def test_an_update_the_agent_started_never_calls_launchctl_for_it(ctx_factory, monkeypatch):
    run = MacRun(OTHERS)
    ctx = mac(ctx_factory, run)
    stale_agent(ctx)
    monkeypatch.setenv("XPC_SERVICE_NAME", launchd.LABEL)
    code, text, _steps = mac_update(monkeypatch, ctx)
    assert code == 0 and AGENT_RENEWED in text
    assert str(ctx.repo_root) in agent_of(ctx).decode()
    assert launchctl_calls(run) == []


def test_a_macs_update_renews_the_line_and_proposes_the_move_once(ctx_factory, monkeypatch):
    run = MacRun(cron_job(ctx_factory).replace(str(ctx_factory().repo_root), "/old/emb"))
    ctx = mac(ctx_factory, run)
    code, text, steps = mac_update(monkeypatch, ctx)
    assert code == 0 and CRON_RENEWED in text
    assert str(ctx.repo_root) in run.tab and "/old/emb" not in run.tab
    [move] = moves(ctx)
    assert (move.params, move.why) == ({}, MOVE_WHY)
    assert f"embeddington approve {move.id}" in text
    assert ("updates", "waiting", "schedule-move") in steps
    assert agent_of(ctx) is None
    code, _text, steps = mac_update(monkeypatch, ctx)
    assert code == 0 and [p.id for p in moves(ctx)] == [move.id]
    assert ("updates", "waiting", "schedule-move") in steps


def test_a_rejected_move_is_never_proposed_again_and_cron_stays(ctx_factory, monkeypatch):
    run = MacRun(cron_job(ctx_factory))
    ctx = mac(ctx_factory, run)
    mac_update(monkeypatch, ctx)
    pending.reject(ctx, moves(ctx)[0].id)
    tab, setting = run.tab, settings.load(ctx).get("updates.enabled")
    # A new time changes what the move would look like; the no still stands.
    run.tab = tab = tab.replace("30 7 ", "45 8 ")
    code, _text, steps = mac_update(monkeypatch, ctx)
    assert code == 0 and moves(ctx) == [] and marked(steps) == []
    assert run.tab == tab and settings.load(ctx).get("updates.enabled") == setting
    assert agent_of(ctx) is None


def test_a_cut_off_move_renews_both_and_approving_leaves_the_agent(ctx_factory, monkeypatch):
    run = MacRun(cron_job(ctx_factory).replace(str(ctx_factory().repo_root), "/old/emb"))
    ctx = mac(ctx_factory, run, interactive=True, input_fn=lambda _p="": "y")
    stale_agent(ctx)
    code, text, _steps = mac_update(monkeypatch, ctx)
    assert code == 0 and AGENT_RENEWED in text
    assert str(ctx.repo_root) in agent_of(ctx).decode() and str(ctx.repo_root) in run.tab
    [move] = moves(ctx)
    assert pending.approve(ctx, move.id).status == "applied"
    assert run.tab == OTHERS + "# mine\n" and launchd.present(ctx.home)


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
def test_no_move_off_a_mac(ctx_factory, monkeypatch, platform):
    run = MacRun(cron_job(ctx_factory))
    ctx = ctx_factory(run=run, platform=platform)
    code, text, steps = mac_update(monkeypatch, ctx)
    assert code == 0 and moves(ctx) == [] and marked(steps) == []
    assert launchctl_calls(run) == [] and "launchd" not in text


def test_no_move_while_nobody_is_on_the_desktop(ctx_factory, monkeypatch):
    run = MacRun(cron_job(ctx_factory), login=False)
    ctx = mac(ctx_factory, run)
    code, text, steps = mac_update(monkeypatch, ctx)
    assert code == 0 and moves(ctx) == [] and marked(steps) == []
    assert "EMB-62" not in text


@pytest.mark.parametrize("broken", ["agent", "line"])
def test_a_failed_refresh_is_shown_and_the_update_ends(ctx_factory, monkeypatch, broken):
    if broken == "agent":
        run = MacRun(OTHERS, bootstrap=5)
    else:
        run = MacRun(cron_job(ctx_factory).replace("cd ", "cd /old && cd "), fail_write=True)
    ctx = mac(ctx_factory, run)
    if broken == "agent":
        stale_agent(ctx)
    code, text, steps = mac_update(monkeypatch, ctx)
    assert code == 0 and "EMB-62" in text
    assert WENT_WRONG in text and "renewed" not in text and "refreshed" not in text
    assert ("receipt", "start", None) in steps
    assert len(moves(ctx)) == (1 if broken == "line" else 0)


@pytest.mark.parametrize("current", [True, False], ids=["line current", "line renewed"])
def test_a_refused_move_is_shown_and_the_update_goes_on(ctx_factory, monkeypatch, current):
    run = MacRun(cron_job(ctx_factory))
    if current:
        cron.refresh_cron_line(run, ctx_factory().repo_root)
    looks = []

    def leaves_after_the_first_look(cmd, **kw):
        if cmd[:2] == ["launchctl", "print"]:
            looks.append(cmd)
            run.login = len(looks) == 1
        return run(cmd, **kw)

    ctx = mac(ctx_factory, leaves_after_the_first_look)
    code, text, steps = mac_update(monkeypatch, ctx)
    assert code == 0 and "EMB-62" in text and "already current" not in text
    assert (WENT_WRONG in text) is current
    assert (CRON_RENEWED in text) is not current
    assert moves(ctx) == [] and marked(steps) == []


@pytest.mark.parametrize("works", [True, False])
def test_moved_points_a_macs_agent_at_the_new_folder(ctx_factory, monkeypatch, works):
    run = MacRun(OTHERS, bootstrap=0 if works else 5)
    ctx = mac(ctx_factory, run)
    stale_agent(ctx)
    code, text, _steps = mac_update(monkeypatch, ctx, argv=("--moved",))
    assert code == (0 if works else 1)
    assert ("✓ Nightly updates uses the new folder" in text) is works
    assert (MOVED_WRONG in text) is not works
    assert (str(ctx.repo_root) in agent_of(ctx).decode()) is works
    assert moves(ctx) == []


def test_moved_proposes_no_move_though_an_update_would(ctx_factory, monkeypatch):
    run = MacRun(cron_job(ctx_factory))
    ctx = mac(ctx_factory, run)
    code, text, _steps = mac_update(monkeypatch, ctx, argv=("--moved",))
    assert code == 0 and "✓ Nightly updates uses the new folder" in text
    assert moves(ctx) == []


def test_moved_renews_an_agent_beside_an_unreadable_crontab(ctx_factory, monkeypatch):
    ctx = mac(ctx_factory, MacRun("", fail_read=True))
    stale_agent(ctx)
    code, text, _steps = mac_update(monkeypatch, ctx, argv=("--moved",))
    assert code == 0 and "✓ Nightly updates uses the new folder" in text and "EMB-62" not in text
    assert str(ctx.repo_root) in agent_of(ctx).decode()
    assert "an embeddington line in it may still run" in " ".join(text.split())


def test_moved_never_passes_over_an_unreadable_crontab_without_an_agent(ctx_factory, monkeypatch):
    ctx = mac(ctx_factory, MacRun(cron_job(ctx_factory), fail_read=True))
    code, text, _steps = mac_update(monkeypatch, ctx, argv=("--moved",))
    assert code == 1 and MOVED_WRONG in text and "so it was left alone" in text
    assert "couldn't be pointed" not in text and "✓ Nightly updates" not in text


def test_moved_says_nothing_about_a_schedule_a_mac_hasnt_got(ctx_factory, monkeypatch):
    ctx = mac(ctx_factory, MacRun(OTHERS))
    code, text, _steps = mac_update(monkeypatch, ctx, argv=("--moved",))
    assert code == 0 and "Nightly updates" not in text


# --- a Mac's repair: the schedule that is there is renewed, never moved on the side ---------

ON_AT_0730 = (
    "Auto-updates: on (daily 07:30). To turn them off: "
    "embeddington settings set updates.enabled off"
)


def old_line(ctx_factory, time="07:30"):
    """The crontab of a Mac from before launchd, with a line from before the clone moved."""
    return cron_job(ctx_factory, time).replace(str(ctx_factory().repo_root), "/old/emb")


@pytest.mark.parametrize("argv", [("--repair",), ("--repair", "--yes")], ids=["attended", "yes"])
@pytest.mark.parametrize("login", [True, False], ids=["desktop", "ssh"])
@pytest.mark.parametrize("has", ["line", "agent", "both"])
def test_a_repair_renews_a_macs_schedule_and_asks_nothing(
    ctx_factory, monkeypatch, has, login, argv
):
    run = MacRun(OTHERS if has == "agent" else old_line(ctx_factory))
    ctx = mac(ctx_factory, run)
    if has != "agent":
        pending.reject(ctx, pending.propose(ctx, "schedule-move", {}, why="").id)
    if has != "line":
        stale_agent(ctx)
    run.login, asked = login, []
    code, text, steps = mac_update(
        monkeypatch, ctx, argv, input_fn=lambda *_: asked.append(True) or ""
    )
    assert code == 0 and asked == [] and "Set up daily auto-updates" not in text
    assert ON_AT_0730 in text and "EMB-62" not in text
    if has == "agent":
        assert run.tab == OTHERS
    else:
        assert cron.installed_time(run) == "07:30"
        assert str(ctx.repo_root) in run.tab and "/old/emb" not in run.tab
    if has == "line":
        assert agent_of(ctx) is None
    else:
        assert launchd.installed_time(ctx.home) == "07:30"
        assert str(ctx.repo_root) in agent_of(ctx).decode()
    assert moves(ctx) == [] and marked(steps) == []
    assert settings.load(ctx).get("updates.enabled") is None


@pytest.mark.parametrize("argv", [("--repair",), ("--repair", "--yes")], ids=["attended", "yes"])
def test_a_repair_offers_a_mac_on_cron_the_move(ctx_factory, monkeypatch, argv):
    run = MacRun(old_line(ctx_factory))
    ctx = mac(ctx_factory, run)
    code, text, steps = mac_update(monkeypatch, ctx, argv)
    [move] = moves(ctx)
    assert code == 0 and (move.params, move.why) == ({}, MOVE_WHY)
    assert f"embeddington approve {move.id}" in text and ON_AT_0730 in text
    assert marked(steps) == [("updates", "waiting", "schedule-move")]
    assert agent_of(ctx) is None and cron.installed_time(run) == "07:30"


def test_a_repair_after_an_off_offers_no_move(ctx_factory, monkeypatch):
    before = old_line(ctx_factory)
    run = MacRun(before)
    ctx = mac(ctx_factory, run)
    settings.save(ctx, {"updates.enabled": "off"})
    code, text, steps = mac_update(monkeypatch, ctx, ("--repair", "--yes"))
    assert code == 0 and "Auto-updates: off, as you chose." in text
    assert moves(ctx) == [] and marked(steps) == [] and run.tab == before


@pytest.mark.parametrize("flow", ["--update", "--repair"])
def test_no_move_is_offered_in_a_folder_macos_keeps_private(ctx_factory, monkeypatch, flow):
    run = MacRun(old_line(ctx_factory))
    ctx = mac(ctx_factory, run)
    inside = dataclasses.replace(ctx, repo_root=ctx.home / "Documents" / "embeddington")
    code, _text, steps = mac_update(monkeypatch, inside, (flow, "--yes"))
    assert code == 0 and moves(ctx) == [] and marked(steps) == []
    assert str(inside.repo_root) in run.tab and launchctl_calls(run) == []


@pytest.mark.parametrize("how", ["approved", "wizard"])
def test_updates_are_quiet_after_an_off_with_an_unreadable_crontab(ctx_factory, monkeypatch, how):
    run = MacRun(cron_job(ctx_factory), fail_read=True)
    ctx = mac(ctx_factory, run, interactive=True, input_fn=lambda _p="": "y")
    if how == "approved":
        stale_agent(ctx)
        settings.set_value(ctx, "updates.enabled", "off")
    else:
        mac_update(monkeypatch, ctx, ("--update",), input_fn=lambda *_: "n")
    unattended = dataclasses.replace(ctx, interactive=False)
    asked = []
    for _ in range(2):
        code, text, steps = mac_update(
            monkeypatch, unattended, input_fn=lambda *_: asked.append(True) or ""
        )
        assert code == 0 and "EMB-62" not in text and "crontab" not in text
        assert asked == [] and marked(steps) == [] and pending.list_proposals(ctx) == []
    assert settings.load(ctx)["updates.enabled"] == "off"


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
def test_a_repair_off_a_mac_looks_for_no_move(ctx_factory, monkeypatch, platform):
    run = MacRun(cron_job(ctx_factory))
    ctx = ctx_factory(run=run, platform=platform)
    settings.save(ctx, {"updates.enabled": "off"})  # so that the offer itself reads nothing
    code, _text, steps = mac_update(monkeypatch, ctx, ("--repair", "--yes"))
    assert code == 0 and run.calls == []
    assert moves(ctx) == [] and marked(steps) == []
