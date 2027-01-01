"""The nightly update on WSL2 in the engine: previews, a person's yes, settings and time limits.

Windows, PowerShell and the crontab are fakes, and home is tmp_path.
"""

import dataclasses
import io
from types import SimpleNamespace

import pytest
from rich.console import Console

from installer import cli, cron, schedule, windows_task
from installer.engine import context, pending, plan, reading, settings
from installer.engine.appliers import ScheduleInstall, ScheduleMove, ScheduleRemove
from installer.errors import SetupError
from installer.runner import RunResult, TimeoutExpired
from tests.installer.conftest import without_windows
from tests.installer.test_schedule_wsl2 import OTHERS, WIN, Wsl
from tests.installer.test_windows_task import (
    ENV,
    NAME,
    NO_POWERSHELL,
    REFUSED,
    Windows,
    linux_user,  # noqa: F401 (an autouse fixture)
    switched_off,
)

NONE = "embeddington has no nightly update on this WSL2."
NO_TASK = "Windows has no embeddington task."
OFF = "Windows has an embeddington task, but it is turned off there."
SILENT = "Windows' Task Scheduler gave no answer, so it may have an embeddington task."
CREATE = "Create the embeddington task in Windows' Task Scheduler."
REPLACE = "Replace the embeddington task in Windows' Task Scheduler."
DELETE = "Delete the embeddington task in Windows' Task Scheduler."
REMOVE_LINE = "Remove the embeddington line from your crontab."
LINE_SAID = "Your crontab has an embeddington line that runs at 07:15."
LINE = "15 7 * * * cd /x && .venv/bin/embeddington-setup --yes\n"


@pytest.fixture
def wsl(ctx_factory):
    """Build an EngineContext on a WSL2, with its `Wsl` machine: ``wsl(state, tab)``."""

    def make(state="absent", tab="", *, time="07:30", interactive=True, env=ENV, **how):
        machine = Wsl(tab, **how)
        ctx = ctx_factory(run=machine, platform="wsl2", interactive=interactive, env=dict(env))
        if state != "absent":
            windows_task.install(
                machine.windows, "/old/emb", time=time, which=ctx.which, env=ctx.env, home=ctx.home
            )
        if state == "off":
            tasks = machine.windows.tasks
            tasks[NAME] = switched_off(tasks[NAME], "Settings")
        if state == "unknown":
            machine.windows.refuse = REFUSED
        windows_task.forget()
        return ctx, machine

    return make


def runs(ctx):
    command = windows_task.command(ctx.repo_root, which=ctx.which, env=ctx.env, home=ctx.home)
    return f"It runs: {command}"


@pytest.mark.parametrize(
    "state, before, step",
    [
        ("absent", NO_TASK, CREATE),
        ("there", "Windows updates embeddington every night at 07:30.", REPLACE),
        ("off", OFF, REPLACE),
        ("unknown", SILENT, CREATE),
    ],
)
@pytest.mark.parametrize("tab", ["", OTHERS + LINE])
def test_the_install_preview_says_what_is_and_what_will_be(wsl, state, before, step, tab):
    ctx, machine = wsl(state, tab)
    registered = machine.windows.count("RegisterTask")
    preview = ScheduleInstall().preview(ctx, {"time": "06:00"})
    assert preview.title == "Update embeddington every night at 06:00"
    assert preview.before == ([before, LINE_SAID] if tab else [before])
    assert preview.after[0].startswith("Windows updates embeddington every night at 06:00")
    assert "logged in to Windows" in preview.after[0]
    assert preview.after[1:] == [runs(ctx)]
    assert preview.steps[0] == step
    assert (REMOVE_LINE in preview.steps) is bool(tab)
    assert machine.writes() == [] and machine.windows.count("RegisterTask") == registered


def test_a_task_that_is_there_at_that_time_needs_nothing(wsl):
    ctx, _machine = wsl("there")
    assert ScheduleInstall().is_done(ctx, {"time": "07:30"}) is True
    preview = ScheduleInstall().preview(ctx, {"time": "07:30"})
    assert preview.steps == [] and preview.undo.startswith("Nothing to undo")


def test_a_task_without_one_time_says_so(wsl):
    ctx, machine = wsl("there")
    machine.windows.tasks[NAME] = "<Task/>"
    windows_task.forget()
    [said] = ScheduleInstall().preview(ctx, {"time": "07:30"}).before
    assert said == "Windows updates embeddington on its own schedule."


def test_the_install_preview_stops_at_an_unreadable_crontab(wsl):
    ctx, _machine = wsl(unreadable=True)
    with pytest.raises(SetupError) as raised:
        ScheduleInstall().preview(ctx, {"time": "06:00"})
    assert raised.value.code == "EMB-62" and "Mac" not in raised.value.fix


def approve(ctx, kind, params=None, *, between=None):
    """What a person does: propose, look, say yes."""
    proposal = pending.propose(ctx, kind, params or {}, why="because")
    prepared = pending.prepare_approval(ctx, proposal.id)
    if between:
        between()
    return pending.apply_prepared(ctx, prepared)


@pytest.mark.parametrize("state", ["absent", "there", "off"])
@pytest.mark.parametrize("tab", ["", OTHERS + LINE])
def test_approving_an_install_does_what_was_shown(wsl, state, tab):
    ctx, machine = wsl(state, tab)
    done = approve(ctx, "schedule-install", {"time": "06:00"})
    assert done.status == "applied" and done.result == "Nightly updates are on, at 06:00."
    assert windows_task.look(machine, env=ctx.env) == windows_task.Look("there", "06:00")
    assert machine.tab == (OTHERS if tab else "")
    assert settings.load(ctx)["updates.enabled"] == "on"


@pytest.mark.parametrize(
    "state, before, steps, after",
    [
        ("there", "Windows updates embeddington every night at 07:30.", [DELETE], [NONE]),
        ("off", OFF, [DELETE], [NONE]),
        ("absent", NO_TASK, [], [NONE]),
    ],
)
@pytest.mark.parametrize("tab", ["", OTHERS + LINE])
def test_the_off_preview_and_its_yes(wsl, state, before, steps, after, tab):
    ctx, machine = wsl(state, tab)
    preview = ScheduleRemove().preview(ctx, {})
    assert preview.before == ([before, LINE_SAID] if tab else [before])
    assert preview.after == after
    assert preview.steps[: len(steps)] == steps
    assert (REMOVE_LINE in preview.steps) is bool(tab)
    assert bool(preview.steps) is not preview.undo.startswith("Nothing to undo")
    if state == "there" or tab:
        assert approve(ctx, "schedule-remove").result == "Nightly updates are off."
        assert machine.windows.tasks == {} and machine.tab == (OTHERS if tab else "")
    else:  # one that is turned off in Windows runs nothing
        assert ScheduleRemove().is_done(ctx, {}) is True


def test_off_with_an_unreadable_crontab_warns_about_a_line(wsl):
    ctx, machine = wsl("there", LINE, unreadable=True)
    change = ScheduleRemove()
    assert change.is_done(ctx, {}) is False
    preview = change.preview(ctx, {})
    assert "couldn't be read" in preview.before[1]
    assert preview.after[0] == "Windows' Task Scheduler no longer runs the update."
    assert approve(ctx, "schedule-remove").result.endswith(schedule.LINE_MAY_RUN)
    assert machine.windows.tasks == {}


@pytest.mark.parametrize("tab", ["", LINE])
def test_an_off_that_windows_doesnt_answer_is_tried_and_never_saved(wsl, tab):
    ctx, machine = wsl("unknown", tab)
    settings.save(ctx, {"updates.enabled": "on"})
    change = ScheduleRemove()
    assert change.is_done(ctx, {}) is False
    preview = change.preview(ctx, {})
    assert preview.before[0] == SILENT and preview.steps[0] == DELETE
    assert any("how to delete" in said for said in preview.after)
    with pytest.raises(SetupError) as raised:
        approve(ctx, "schedule-remove")
    assert raised.value.code == "EMB-62" and REFUSED in raised.value.friendly
    assert settings.load(ctx)["updates.enabled"] == "on"
    assert machine.windows.count("DeleteTask") == 1 and machine.tab.strip() == ""


def test_settings_set_off_isnt_saved_either(wsl, monkeypatch):
    ctx, _machine = wsl("unknown")
    monkeypatch.setattr(pending, "approve", lambda c, i: _say_yes(c, i))
    with pytest.raises(SetupError, match=REFUSED):
        settings.set_value(ctx, "updates.enabled", "off")
    assert "updates.enabled" not in settings.load(ctx)


def _say_yes(ctx, id):
    return pending.apply_prepared(ctx, pending.prepare_approval(ctx, id))


def test_the_move_preview_and_its_yes(wsl):
    ctx, machine = wsl("absent", OTHERS + LINE)
    change = ScheduleMove()
    assert change.is_done(ctx, {}) is False
    preview = change.preview(ctx, {})
    assert preview.title == "Let Windows run the nightly update"
    assert preview.before == [NO_TASK, LINE_SAID]
    assert "07:15" in preview.after[0] and preview.after[1] == runs(ctx)
    assert preview.steps[:2] == [CREATE, REMOVE_LINE]
    assert approve(ctx, "schedule-move").status == "applied"
    assert windows_task.look(machine, env=ctx.env).time == "07:15" and machine.tab == OTHERS
    assert change.is_done(ctx, {}) is True
    assert change.preview(ctx, {}).steps == []


def test_the_move_needs_windows(ctx_factory):
    ctx = ctx_factory(run=without_windows(Wsl(LINE)), platform="wsl2")
    with pytest.raises(SetupError) as raised:
        ScheduleMove().preview(ctx, {})
    assert raised.value.code == "EMB-62" and "Mac" not in raised.value.friendly
    with pytest.raises(SetupError, match="only for a Mac: elsewhere cron runs the nightly update"):
        ScheduleMove().preview(ctx_factory(run=Wsl(LINE), platform="linux"), {})


# --- what a person approves is what happens ------------------------------------------------

CHANGES = [
    (ScheduleInstall(), {"time": "06:00"}),
    (ScheduleRemove(), {}),
    (ScheduleMove(), {}),
]


@pytest.mark.parametrize("change, params", CHANGES, ids=["on", "off", "move"])
def test_windows_that_went_away_after_the_preview_changes_nothing(wsl, change, params):
    ctx, machine = wsl("there", LINE)
    preview = change.preview(ctx, params)
    tasks = dict(machine.windows.tasks)
    machine.windows.answer = NO_POWERSHELL
    with pytest.raises(SetupError) as raised:
        change.apply_seen(ctx, params, preview)
    assert raised.value.code == "EMB-62" and "nothing was changed" in raised.value.friendly
    assert machine.tab == LINE and machine.windows.tasks == tasks and machine.writes() == []


@pytest.mark.parametrize("change, params", CHANGES[:2], ids=["on", "off"])
def test_windows_that_came_back_after_the_preview_changes_nothing(wsl, change, params):
    ctx, machine = wsl("there", LINE)
    machine.windows.answer = NO_POWERSHELL
    preview = change.preview(ctx, params)
    machine.windows.answer = None
    with pytest.raises(SetupError) as raised:
        change.apply_seen(ctx, params, preview)
    assert raised.value.code == "EMB-62" and "nothing was changed" in raised.value.friendly
    assert machine.tab == LINE and machine.writes() == []
    assert machine.windows.count("DeleteTask") == 0 and machine.windows.count("RegisterTask") == 1


def test_a_preview_that_went_out_of_date_is_never_applied(wsl):
    ctx, machine = wsl("absent", LINE)

    def gone():
        machine.windows.answer = NO_POWERSHELL
        windows_task.forget()

    with pytest.raises(SetupError) as raised:
        approve(ctx, "schedule-install", {"time": "06:00"}, between=gone)
    assert "changed while you were looking" in raised.value.friendly and machine.tab == LINE


@pytest.mark.parametrize("change, params", CHANGES, ids=["on", "off", "move"])
@pytest.mark.parametrize("late", [True, False], ids=["no answer in time", "refused"])
def test_a_change_that_worked_is_done_though_windows_then_says_nothing(wsl, change, params, late):
    ctx, machine = wsl("there", LINE)
    change.apply(ctx, params)
    machine.windows.answer = TimeoutExpired("x", 30) if late else Windows.failed(REFUSED)
    windows_task.forget()
    assert change.took(ctx, params) is True


def test_a_change_that_didnt_take_is_still_seen(wsl):
    ctx, _machine = wsl("there", LINE)
    assert ScheduleInstall().took(ctx, {"time": "06:00"}) is False
    assert ScheduleRemove().took(ctx, {}) is False
    assert ScheduleMove().took(ctx, {}) is False


# --- no Windows program can be started ------------------------------------------------------


@pytest.mark.parametrize("tab", ["", LINE])
@pytest.mark.parametrize("change, params", CHANGES[:2], ids=["on", "off"])
def test_without_windows_a_preview_is_crons_with_one_warning(ctx_factory, change, params, tab):
    """A task from before Windows programs were switched off would still run."""
    ctx = ctx_factory(run=without_windows(Wsl(tab)), platform="wsl2")
    ours = change.preview(ctx, params)
    linux = change.preview(dataclasses.replace(ctx, platform="linux", run=Wsl(tab)), params)
    assert ours.before[:-1] == linux.before and "may still run" in ours.before[-1]
    assert "Task Scheduler" in ours.before[-1]
    assert dataclasses.replace(ours, before=linux.before) == linux
    assert change.apply_seen(ctx, params, ours) == change.apply(
        dataclasses.replace(ctx, platform="linux", run=Wsl(tab)), params
    )


# --- settings -------------------------------------------------------------------------------


def shown(ctx, key):
    view = next(v for v in settings.view(ctx) if v.key == key)
    return view.value, view.source, view.evidence


def test_the_settings_say_on_when_windows_runs_it(wsl):
    ctx, _machine = wsl("there")
    assert shown(ctx, "updates.enabled") == (
        "on",
        "detected",
        "a task in Windows' Task Scheduler runs it",
    )
    assert shown(ctx, "updates.time") == (
        "07:30",
        "detected",
        "read from the task in Windows' Task Scheduler",
    )


@pytest.mark.parametrize("saved", [{}, {"updates.enabled": "on", "updates.time": "05:00"}])
def test_the_settings_never_call_it_off_when_windows_says_nothing(wsl, saved):
    ctx, machine = wsl("unknown")
    settings.save(ctx, saved)
    for answer in (None, TimeoutExpired("powershell.exe", 30)):
        machine.windows.answer = answer
        windows_task.forget()
        for key in ("updates.enabled", "updates.time"):
            value, source, evidence = shown(ctx, key)
            assert (value, source) == ("unknown", "unknown") and WIN in evidence


def test_a_line_is_shown_though_windows_says_nothing(wsl):
    ctx, _machine = wsl("unknown", LINE)
    assert shown(ctx, "updates.enabled")[0] == "on"
    assert shown(ctx, "updates.time")[0] == "07:15"


def test_a_task_that_is_off_is_off(wsl):
    ctx, _machine = wsl("off")
    settings.save(ctx, {"updates.enabled": "on"})
    assert shown(ctx, "updates.enabled") == (
        "off",
        "default",
        "settings.toml says on, but this WSL2 has no nightly update",
    )


def test_a_new_time_that_reaches_nothing_isnt_saved(wsl):
    ctx, _machine = wsl("unknown")
    with pytest.raises(SetupError):
        settings.set_value(ctx, "updates.time", "09:00")
    assert "updates.time" not in settings.load(ctx)


def test_a_new_time_beside_an_unreadable_crontab_warns(wsl):
    ctx, machine = wsl("there", LINE, unreadable=True)
    assert settings.set_value(ctx, "updates.time", "09:00").note == schedule.LINE_MAY_RUN
    assert windows_task.look(machine, env=ctx.env).time == "09:00"


# --- the plan's questions and what the answers ask for -------------------------------------


def nightly(ctx):
    question = next(q for q in plan._updates_questions(ctx, True) if q.id == "updates")
    picked = next(o for o in question.options if o.value == question.default)
    return question.default, picked.evidence["source"]


@pytest.mark.parametrize(
    "state, saved, answer",
    [
        ("there", {}, ("on", f"{WIN}, 07:30")),
        ("absent", {}, ("off", "this WSL2 has no nightly update")),
        ("unknown", {}, ("on", f"{WIN} couldn't be read")),
        ("unknown", {"updates.enabled": "off"}, ("off", f"{WIN} couldn't be read")),
    ],
)
def test_the_question_never_takes_no_answer_for_off(wsl, state, saved, answer):
    ctx, _machine = wsl(state)
    settings.save(ctx, saved)
    assert nightly(ctx) == answer


class Job:
    """What `plan` tells its job."""

    def __init__(self, *given):
        self.given, self.receipt, self.kinds = given, [], []

    def in_place(self, kind):
        self.kinds.append(kind)

    def propose(self, kind, *_a, **_k):
        self.kinds.append(kind)


def test_an_answered_off_waits_for_a_person_when_windows_says_nothing(wsl):
    ctx, _machine = wsl("unknown")
    asked = plan._schedule_change(ctx, None, {"updates": "off"}, ctx.run, Job("updates"))
    assert asked[0] == "schedule-remove"


def test_an_answered_on_leaves_an_old_line_and_says_so(wsl):
    ctx, machine = wsl("absent", LINE)
    answers = {"updates": "on"}
    job = Job("updates")
    assert plan._schedule_change(ctx, None, answers, ctx.run, job) is None
    plan._on_old_cron(ctx, "06:00", False, ctx.run, job)
    [said] = job.receipt
    assert "crontab" in said and "the next update offers" in said
    assert machine.tab == LINE and machine.windows.tasks == {}


# --- time limits ---------------------------------------------------------------------------


@pytest.mark.parametrize("env", [ENV, {}], ids=["powershell", "wslpath"])
def test_every_look_at_windows_has_a_time_limit_of_its_own(env):
    windows = Windows(
        answer=TimeoutExpired(["/x/powershell.exe"], 30), wslpath=TimeoutExpired(["wslpath"], 30)
    )
    with pytest.raises(reading.LookTimedOut) as raised:
        windows_task.look(windows, env=env)
    assert windows.limits + windows.wslpath_limits == [30]
    said = f"{raised.value.friendly} {raised.value.fix}"
    assert "Windows' Task Scheduler didn't answer within 30 seconds" in said
    assert "nightly task wasn't changed" in said and "crontab" not in said


def test_a_look_that_ran_out_of_time_isnt_waited_for_again_at_once():
    windows = Windows(answer=TimeoutExpired(["/x/powershell.exe"], 30))
    for _ in range(3):
        with pytest.raises(reading.LookTimedOut):
            windows_task.look(windows, env=ENV)
    assert len(windows.calls) == 1


def test_the_document_has_a_card_for_windows(wsl):
    ctx, machine = wsl()
    machine.windows.answer = TimeoutExpired([windows_task.POWERSHELL], 30)
    late = reading.Reading(ctx)
    with pytest.raises(TimeoutExpired):
        schedule.scheduler(late.ctx.run, platform="wsl2", env=ctx.env, home=ctx.home)
    card = late.unavailable["updates"]
    assert card["code"] == "EMB-62" and "Windows' Task Scheduler" in card["summary"]


@pytest.mark.parametrize("cmd", [["crontab", "-l"], ["launchctl", "print", "x"], ["crontab", "f"]])
def test_a_bare_run_gets_the_limits_of_a_look(cmd):
    asked = []
    reading.limited_run(lambda c, **how: asked.append(how) or RunResult(0, "", ""))(cmd)
    assert (asked[0].get("timeout") == 30) is (cmd != ["crontab", "f"])


def test_the_settings_still_find_a_line(wsl):
    ctx, _machine = wsl("absent", LINE)
    assert cron.installed_time(ctx.run) == shown(ctx, "updates.time")[0] == "07:15"


@pytest.mark.parametrize("platform", ["linux", "darwin", "wsl2"])
def test_the_installers_looks_at_the_crontab_have_a_limit(tmp_path, monkeypatch, platform):
    """A crontab that hangs held up every update for good."""
    monkeypatch.setattr(context, "this_platform", lambda: platform)
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda _cls: tmp_path))
    limits = []

    def run(cmd, **how):
        if cmd == ["crontab", "-l"]:
            limits.append(how.get("timeout"))
            raise TimeoutExpired(cmd, how.get("timeout"))
        return RunResult(127, "", "not found")

    deps = cli._production_deps(tmp_path, SimpleNamespace(yes=True), run)
    # What wasn't read isn't taken for none: then the next step renews it, and says why it can't.
    assert deps["cron_present"]() is True and deps["scheduler"]() == "unknown"
    assert deps["cron_time"]() is None and deps["move_due"]() is False
    assert deps["refresh_cron"](Console(file=io.StringIO())) == "failed"
    assert set(limits) == {reading.COMMAND_SECONDS}


def test_the_status_document_keeps_its_own_limits(tmp_path, monkeypatch):
    def run(cmd, **_how):
        raise TimeoutExpired(cmd, 30)

    asks = SimpleNamespace(store_seconds=1, count=lambda ask: ask)
    deps = cli._production_deps(tmp_path, SimpleNamespace(yes=False), run, reading=asks)
    with pytest.raises(TimeoutExpired):
        deps["scheduler"]()
