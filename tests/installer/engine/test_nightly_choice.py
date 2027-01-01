"""The nightly update stays the way a person left it (issue 183), in the right folder (172)."""

import argparse
import io
import json
from datetime import datetime, timedelta, timezone

import pytest
from rich.console import Console

from installer import cli, cron, launchd
from installer.engine import history, pending, settings, verbs
from installer.state import InstallState
from tests.installer.conftest import write_agent
from tests.installer.engine.test_appliers_schedule import MAY_RUN, CrontabRun, MacRun
from tests.installer.test_cli import FRESH, Recorder, StepRecorder, make_deps

READY = InstallState(True, True, True, True, True, True)
LINE = "0 6 * * * cd /x && .venv/bin/embeddington-setup --yes\n"


def saved(ctx):
    return settings.load(ctx).get("updates.enabled")


def approve(ctx, kind, params):
    return pending.approve(ctx, pending.propose(ctx, kind, params, why="").id)


def update(ctx, *argv, answer="", present=None):
    """Run the update on stubbed steps, with the real queue and the real nightly step."""
    rec, steps = Recorder(state=READY), StepRecorder()
    queue = cli._ProposalQueue(lambda: ctx)
    deps = make_deps(rec)
    deps["propose"], deps["waiting"] = queue.propose, queue.waiting
    deps["offer_path_entry"] = lambda console, assume_yes, input_fn: "on-path"
    deps["cron_present"] = lambda: cron.cron_line_present(ctx.run) if present is None else present
    deps["install_cron"] = lambda console, assume_yes, input_fn: cli.offer_nightly(
        console, ctx, assume_yes=assume_yes, input_fn=input_fn
    )
    out = Console(file=io.StringIO(), force_terminal=False, width=200)
    code = cli.main(
        ["--update", *argv], console=out, deps=deps, input_fn=lambda: answer, on_step=steps
    )
    assert code == 0
    return out.file.getvalue(), steps.calls


def schedules(ctx, **kw):
    return [p for p in pending.list_proposals(ctx, **kw) if p.kind == "schedule-install"]


# ---- what a person approved is saved --------------------------------------------------


def test_approving_a_schedule_change_saves_the_choice(ctx_factory):
    ctx = ctx_factory(run=CrontabRun(LINE), interactive=True, input_fn=lambda: "y")
    settings.save(ctx, {"ui.theme": "synthwave"})
    approve(ctx, "schedule-remove", {})
    assert saved(ctx) == "off"
    approve(ctx, "schedule-install", {"time": "06:00"})
    assert saved(ctx) == "on"
    assert settings.load(ctx)["ui.theme"] == "synthwave"  # and nothing else is touched


def test_a_change_found_already_done_saves_the_choice_too(ctx_factory):
    run = CrontabRun(LINE)
    ctx = ctx_factory(run=run, interactive=True, input_fn=lambda: "y")
    waiting = pending.propose(ctx, "schedule-remove", {}, why="")
    run.tab = ""  # the person took the line out by hand before approving
    assert pending.approve(ctx, waiting.id).result == pending.ALREADY_DONE
    assert saved(ctx) == "off"


def test_saying_no_saves_nothing(ctx_factory):
    ctx = ctx_factory(run=CrontabRun(LINE), interactive=True, input_fn=lambda: "n")
    assert approve(ctx, "schedule-remove", {}).status == "pending"
    assert saved(ctx) is None


def test_a_settings_file_that_cannot_be_read_never_fails_the_approval(ctx_factory):
    ctx = ctx_factory(run=CrontabRun(LINE), interactive=True, input_fn=lambda: "y")
    path = ctx.state_dir() / settings.SETTINGS_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"[updates]\ntime = \n")  # not valid TOML
    assert approve(ctx, "schedule-remove", {}).status == "applied"
    assert path.read_bytes() == b"[updates]\ntime = \n"
    assert settings.nightly_turned_off(ctx)  # the approved change itself still says so


# ---- turned off stays off -------------------------------------------------------------


def turned_off_by_approval(ctx, run):
    run.tab = LINE
    approve(ctx, "schedule-remove", {})


def turned_off_by_setting(ctx, run):
    run.tab = LINE
    settings.set_value(ctx, "updates.enabled", "off")


def turned_off_with_no_line(ctx, run):
    settings.set_value(ctx, "updates.enabled", "off")


def turned_off_before_choices_were_saved(ctx, run):
    turned_off_by_approval(ctx, run)
    (ctx.state_dir() / settings.SETTINGS_NAME).unlink()


@pytest.mark.parametrize(
    "turn_off",
    [
        turned_off_by_approval,
        turned_off_by_setting,
        turned_off_with_no_line,
        turned_off_before_choices_were_saved,
    ],
)
def test_an_unattended_update_does_not_bring_it_back(ctx_factory, turn_off):
    run = CrontabRun("")
    turn_off(ctx_factory(run=run, interactive=True, input_fn=lambda: "y"), run)
    assert "embeddington" not in run.tab
    ctx = ctx_factory(run=run, assume_yes=True)
    text, steps = update(ctx, "--yes")
    assert pending.list_proposals(ctx) == []
    assert "Waiting for you" not in text
    assert ("updates", "done", None) in steps


@pytest.mark.parametrize("last", ["on", "off"])
def test_with_nothing_saved_the_last_approved_change_decides(ctx_factory, last):
    ticks = iter(range(100))
    start = datetime(2026, 12, 5, tzinfo=timezone.utc)
    ctx = ctx_factory(
        run=CrontabRun(LINE if last == "on" else ""),
        interactive=True,
        input_fn=lambda: "y",
        clock=lambda: start + timedelta(minutes=next(ticks)),
    )
    changes = [("schedule-remove", {}), ("schedule-install", {"time": "06:00"})]
    for kind, params in changes if last == "on" else reversed(changes):
        assert approve(ctx, kind, params).status == "applied"
    (ctx.state_dir() / settings.SETTINGS_NAME).unlink()
    assert settings.nightly_turned_off(ctx) is (last == "off")


def test_the_real_wizard_step_knows_it_was_turned_off(ctx_factory):
    """The steps `embeddington update` really runs with, on a fake crontab."""
    run = CrontabRun("")
    ctx = ctx_factory(run=run)
    deps = cli._production_deps(ctx.repo_root, argparse.Namespace(yes=True), run)
    quiet = Console(file=io.StringIO())
    assert deps["install_cron"](quiet, True, lambda: "") == "skipped-unattended"
    settings.save(ctx, {"updates.enabled": "off"})
    assert deps["install_cron"](quiet, True, lambda: "") == "turned-off"
    assert deps["install_cron"](quiet, False, lambda: "") == "declined"
    assert run.writes == []


# ---- whether an unattended run waits for the person --------------------------------------


def unattended(ctx, argv, capsys):
    """Run ``argv`` with ``--json`` on the real queue: its exit code, the end of its updates
    step, its history entry and what it says is waiting."""
    steps = StepRecorder()
    queue = cli._ProposalQueue(lambda: ctx)
    deps = make_deps(Recorder(state=READY if "--update" in argv else FRESH))
    deps["propose"], deps["waiting"] = queue.propose, queue.waiting
    deps["install_cron"] = lambda console, assume_yes, input_fn: cli.offer_nightly(
        console, ctx, assume_yes=assume_yes, input_fn=input_fn
    )
    main = cli.main

    def watched(*args, on_step=None, **kwargs):
        return main(*args, on_step=steps, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli, "main", watched)
        code = verbs.flow_json_verb(
            argparse.Namespace(json=True), ctx, kind="update-result", argv=argv, deps=deps,
            input_fn=lambda: "",
        )  # fmt: skip
    doc = json.loads(capsys.readouterr().out)
    [end] = [(state, what) for step, state, what in steps.calls if step == "updates"][1:]
    return (
        code,
        end,
        history.read(cli._state_dir())[0]["waiting"],
        [p["id"] for p in doc["pending"]],
    )


@pytest.mark.parametrize("argv", [["--update", "--yes"], ["--yes"]], ids=["update", "install"])
def test_a_run_waits_for_the_person_only_while_the_schedule_does(ctx_factory, capsys, argv):
    ctx = ctx_factory(run=CrontabRun(""), assume_yes=True)

    newly_queued = unattended(ctx, argv, capsys)
    [proposal] = schedules(ctx)
    waits = (3, ("waiting", "schedule-install"), True, [proposal.id])
    assert newly_queued == waits
    assert unattended(ctx, argv, capsys) == waits  # the same one, from the run before

    pending.reject(ctx, proposal.id)
    assert unattended(ctx, argv, capsys) == (0, ("done", None), False, [])


def test_turned_on_again_means_it_can_be_proposed_again(ctx_factory):
    run = CrontabRun(LINE)
    person = ctx_factory(run=run, interactive=True, input_fn=lambda: "y")
    approve(person, "schedule-remove", {})
    approve(person, "schedule-install", {"time": "06:00"})
    run.tab = ""  # the crontab was lost
    ctx = ctx_factory(run=run, assume_yes=True)
    text, steps = update(ctx, "--yes")
    [waiting] = schedules(ctx)
    assert f"embeddington approve {waiting.id}" in text
    assert ("updates", "waiting", "schedule-install") in steps


def test_the_wizards_own_yes_and_enter_after_off(ctx_factory):
    """At a terminal it may ask again, but Enter leaves it off; a typed yes is remembered."""
    run = CrontabRun("")
    ctx = ctx_factory(run=run, interactive=True)
    settings.save(ctx, {"updates.enabled": "off"})
    update(ctx, answer="")
    assert run.tab == "" and saved(ctx) == "off"
    update(ctx, answer="y")
    assert "embeddington-setup --yes" in run.tab and saved(ctx) == "on"


def test_someone_who_never_chose_is_asked_with_yes_as_the_default(ctx_factory):
    run = CrontabRun("")
    ctx = ctx_factory(run=run, interactive=True)
    update(ctx, answer="")
    assert "embeddington-setup --yes" in run.tab


def test_the_install_receipt_says_it_is_off_and_how_to_turn_it_on():
    line = cli._cron_receipt("turned-off", "/opt/emb")
    assert "off" in line and "embeddington settings set updates.enabled on" in line
    assert "crontab line" not in line


# ---- one schedule waits at a time -----------------------------------------------------


def test_a_changed_time_leaves_one_proposal_with_the_new_time(ctx_factory):
    ctx = ctx_factory(run=CrontabRun(""), assume_yes=True)
    update(ctx, "--yes")
    [old] = schedules(ctx)
    settings.set_value(ctx, "updates.time", "07:30")
    text, _steps = update(ctx, "--yes")
    [new] = schedules(ctx)
    assert new.params == {"time": "07:30"} and new.id in text and old.id not in text
    replaced = pending.get(ctx, old.id)
    assert (replaced.status, replaced.result) == ("withdrawn", f"withdrawn: replaced by {new.id}")


def test_an_older_entry_left_by_an_earlier_version_goes_too(ctx_factory, monkeypatch):
    ctx = ctx_factory(run=CrontabRun(""), assume_yes=True)
    from installer.engine.appliers import ScheduleInstall

    with monkeypatch.context() as before:
        before.setattr(ScheduleInstall, "one_waiting", False)
        pending.propose(ctx, "schedule-install", {"time": "06:00"}, why="")
        kept = pending.propose(ctx, "schedule-install", {"time": "07:30"}, why="")
    assert len(schedules(ctx)) == 2
    settings.save(ctx, {"updates.time": "07:30"})
    update(ctx, "--yes")
    assert [p.id for p in schedules(ctx)] == [kept.id]


def test_a_time_asked_for_by_name_is_not_replaced_by_the_usual_one(ctx_factory):
    ctx = ctx_factory(run=CrontabRun(""), assume_yes=True)
    asked = pending.propose(ctx, "schedule-install", {"time": "05:00"}, why="")
    update(ctx, "--yes")
    assert [p.id for p in schedules(ctx)] == [asked.id]


def test_other_kinds_may_have_several_waiting(ctx_factory):
    ctx = ctx_factory(run=CrontabRun(""), assume_yes=True)
    path_entry = pending.propose(ctx, "path-entry", {}, why="")
    pending.propose(ctx, "schedule-install", {"time": "05:00"}, why="")
    pending.propose(ctx, "schedule-install", {"time": "06:00"}, why="")
    assert pending.get(ctx, path_entry.id).status == "pending"
    assert len(schedules(ctx, include_resolved=True)) == 2


# ---- the engine's own edits name the state folder -------------------------------------


def test_every_edit_to_the_line_names_this_installs_state_folder(ctx_factory, tmp_path):
    folder = tmp_path / "elsewhere"
    run = CrontabRun("")
    ctx = ctx_factory(
        run=run, interactive=True, input_fn=lambda: "y", env={"EMBEDDINGTON_HOME": str(folder)}
    )
    part = f"EMBEDDINGTON_HOME={folder} .venv/bin/embeddington-setup"
    proposal = pending.propose(ctx, "schedule-install", {"time": "06:00"}, why="")
    assert part in proposal.preview["after"][0]
    pending.approve(ctx, proposal.id)
    assert part in run.tab
    settings.set_value(ctx, "updates.time", "07:30")
    assert part in run.tab and run.tab.startswith("30 7 ")


# --- a Mac (#213) ----------------------------------------------------------------------


def offer_on_a_mac(ctx, *, assume_yes=False, answer="y"):
    console = Console(file=io.StringIO(), width=200)
    return cli.offer_nightly(console, ctx, assume_yes=assume_yes, input_fn=lambda: answer)


def test_an_unattended_run_on_a_mac_touches_no_schedule(ctx_factory):
    run = MacRun("")
    ctx = ctx_factory(run=run, platform="darwin", assume_yes=True)
    assert offer_on_a_mac(ctx, assume_yes=True) == "skipped-unattended"
    assert run.verbs() == [] and not launchd.present(ctx.home) and saved(ctx) is None


def test_a_yes_that_waits_for_the_next_login_is_remembered(ctx_factory):
    ctx = ctx_factory(run=MacRun("", login=False), platform="darwin", interactive=True)
    assert offer_on_a_mac(ctx) == "installed-next-login"
    assert saved(ctx) == "on" and launchd.present(ctx.home)


@pytest.mark.parametrize("receipt", ["install", "update"])
def test_the_receipt_says_when_a_mac_starts(receipt):
    if receipt == "install":
        text = cli._cron_receipt("installed-next-login", "/opt/emb", platform="darwin")
    else:
        did = {"data_mode": "up_to_date"}
        text = cli._update_receipt(did, 1, 1, False, "installed-next-login", "/opt/emb")
    assert "enabled (daily 06:00)" in text
    assert "They start the next time you log in on this Mac's desktop." in text


@pytest.mark.parametrize("outcome", ["declined", "skipped-unattended"])
def test_a_macs_receipt_names_the_setting_and_no_crontab_line(outcome):
    text = cli._cron_receipt(outcome, "/opt/emb", platform="darwin")
    assert text == (
        "  Auto-updates: not set up. To enable later: embeddington settings set updates.enabled on"
    )


def test_an_unattended_update_on_a_mac_leaves_an_unreadable_crontab_to_a_person(ctx_factory):
    ctx = ctx_factory(run=MacRun("", fail_read=True), platform="darwin", assume_yes=True)
    text, steps = update(ctx, "--yes", present=False)
    assert [p.kind for p in pending.list_proposals(ctx)] == ["schedule-install"]
    assert "Waiting for you" in text and "EMB-62" not in text
    assert ("updates", "waiting", "schedule-install") in steps
    assert not launchd.present(ctx.home) and saved(ctx) is None


def test_a_macs_receipt_after_a_failed_offer(ctx_factory):
    run = MacRun(LINE, fail_write=True)
    ctx = ctx_factory(run=run, platform="darwin", interactive=True)
    write_agent(ctx.home)
    outcome = offer_on_a_mac(ctx)
    assert outcome == "failed" and saved(ctx) is None
    assert cli._cron_receipt(outcome, "/x", platform="darwin") == (
        "  Auto-updates: not changed, see the error above. To enable later: "
        "embeddington settings set updates.enabled on"
    )


@pytest.mark.parametrize(
    "answers, there, outcome, kept",
    [
        ("yy", True, "installed", "on"),
        ("yn", True, "failed", None),
        ("y", False, "failed", None),
        ("n", True, "declined", "off"),
    ],
    ids=["no line in it", "not sure", "nobody at a terminal", "no"],
)
def test_a_mac_with_an_unreadable_crontab_goes_by_what_a_person_says(
    ctx_factory, answers, there, outcome, kept
):
    """A line may still run: only a person can say that there is none, and a no says so."""
    run = MacRun(LINE, fail_read=True)
    ctx = ctx_factory(run=run, platform="darwin", interactive=there)
    console = Console(file=io.StringIO(), width=200)
    left = list(answers)
    got = cli.offer_nightly(console, ctx, assume_yes=False, input_fn=lambda *_: left.pop(0))
    said = " ".join(console.file.getvalue().replace("│", " ").split())
    assert (got, saved(ctx), left) == (outcome, kept, [])
    assert (MAY_RUN in said) is (outcome == "declined")
    assert ("EMB-62" in said) is (outcome == "failed")
    assert ("still turns the nightly update on" in said) is (outcome == "failed")
    assert launchd.present(ctx.home) is (outcome == "installed")


@pytest.mark.parametrize("before", [None, "on", "off"])
@pytest.mark.parametrize("outcome", ["refreshed", "unchanged"])
def test_renewing_a_macs_line_saves_no_answer(ctx_factory, outcome, before):
    run = MacRun(LINE)
    ctx = ctx_factory(run=run, platform="darwin", interactive=True)
    if before:
        settings.save(ctx, {"updates.enabled": before})
    if outcome == "unchanged":
        offer_on_a_mac(ctx)
    assert offer_on_a_mac(ctx) == outcome
    assert saved(ctx) == before and not launchd.present(ctx.home)


def test_an_unattended_run_leaves_a_line_alone_after_an_off(ctx_factory):
    run = MacRun(LINE)
    ctx = ctx_factory(run=run, platform="darwin", assume_yes=True)
    settings.save(ctx, {"updates.enabled": "off"})
    assert offer_on_a_mac(ctx, assume_yes=True) == "turned-off"
    assert run.tab == LINE and run.verbs() == []


@pytest.mark.parametrize("outcome", ["refreshed", "unchanged"])
@pytest.mark.parametrize("time, shown", [("07:30", "on (daily 07:30)."), (None, "on.")])
def test_a_macs_receipt_after_a_renewal_has_the_time_and_the_way_off(outcome, time, shown):
    text = cli._cron_receipt(outcome, "/opt/emb", platform="darwin", time=time)
    assert text == (
        f"  Auto-updates: {shown} To turn them off: embeddington settings set updates.enabled off"
    )
