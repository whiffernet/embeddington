"""WSL2 when Windows refuses or never answers: both are "not known", with the same outcome.

Windows, PowerShell and the crontab are fakes, and home is tmp_path.
"""

import dataclasses
from types import SimpleNamespace

import pytest

from installer import cli, declined, schedule, uninstall, windows_task
from installer.engine import context, pending, plan, settings
from installer.engine.appliers import ScheduleInstall, ScheduleMove, ScheduleRemove
from installer.engine.reading import LookTimedOut
from installer.errors import SetupError
from installer.runner import RunResult, TimeoutExpired
from tests.installer.conftest import without_windows
from tests.installer.engine.test_apply import apply, box, waiting_kinds  # noqa: F401
from tests.installer.engine.test_unattended import mac_update
from tests.installer.engine.test_windows_flows import Both, gone
from tests.installer.engine.test_windows_schedule import LINE, OTHERS, Job, approve, nightly
from tests.installer.test_schedule_wsl2 import WIN, Wsl
from tests.installer.test_windows_task import (
    ENV,
    NAME,
    NO_POWERSHELL,
    REFUSED,
    Windows,
    linux_user,  # noqa: F401 (an autouse fixture)
)

ENDS = 'the "embeddington update" task that ends in "Ubuntu-24.04 - tester"'
OLD_TASK = (
    "If you turned this on through Windows before, that task may still run: look in Task "
    'Scheduler in Windows for a name that starts with "embeddington update".'
)
NEVER = "made up for", "makes up for", "locked screen"


@pytest.fixture(params=["refused", "late"])
def silent(request, wsl):
    """``silent(state, tab)``: a WSL2 whose Windows refuses, or never answers."""

    def make(state="absent", tab="", **how):
        ctx, machine = wsl(state, tab, **how)
        if request.param == "late":
            machine.windows.answer = TimeoutExpired([windows_task.POWERSHELL], 30)
        else:
            machine.windows.refuse = REFUSED
        windows_task.forget()
        return ctx, machine

    return make


def where(ctx):
    return {"platform": "wsl2", "env": ctx.env, "home": ctx.home}


# --- a timeout is "unknown" wherever a refusal is (findings 1 and 2) -----------------------


@pytest.mark.parametrize("tab", ["", LINE])
def test_every_reader_says_the_same(silent, tab):
    ctx, machine = silent("there", tab)
    kw = where(ctx)
    assert schedule.scheduler(machine, **kw) == ("cron" if tab else None)
    assert schedule.present(machine, **kw) is bool(tab)
    assert schedule.installed_time(machine, **kw) == ("07:15" if tab else None)
    assert schedule.on_old_cron(machine, **kw) is bool(tab)
    assert schedule.unknown(machine, **kw) == WIN
    assert schedule.windows_not_asked(machine, platform="wsl2", env=ctx.env) is False


@pytest.mark.parametrize("state", ["there", "absent"])
def test_off_still_removes_the_line_and_says_what_is_left(silent, state):
    ctx, machine = silent(state, OTHERS + LINE)
    settings.save(ctx, {"updates.enabled": "on"})
    with pytest.raises(SetupError) as raised:
        approve(ctx, "schedule-remove")
    assert machine.tab == OTHERS and settings.load(ctx)["updates.enabled"] == "on"
    said = f"{raised.value.friendly} {raised.value.fix}"
    assert "line in your crontab was removed" in said and ENDS in said


def test_on_leaves_the_line_and_says_so(silent):
    ctx, machine = silent("absent", LINE)
    with pytest.raises(SetupError) as raised:
        approve(ctx, "schedule-install", {"time": "06:00"})
    assert raised.value.code == "EMB-62" and "still there" in raised.value.friendly
    assert machine.tab == LINE


@pytest.mark.parametrize("tab", ["", LINE])
def test_the_plan_is_made(silent, tab):
    ctx, _machine = silent("there", tab)
    assert nightly(ctx) == ("on", "your crontab, 07:15" if tab else f"{WIN} couldn't be read")


@pytest.mark.parametrize("tab", ["", LINE])
def test_the_rest_of_the_answers_is_carried_out(silent, tab, monkeypatch):
    ctx, machine = silent("absent", tab)
    for step in ("_claude_code_line", "_desktop"):
        monkeypatch.setattr(plan, step, lambda *_a, **_k: None)
    job = Job("updates", "updates_time", "path_entry")
    answers = {"updates": "on", "updates_time": "09:00", "path_entry": "yes"}
    plan._after_the_run(ctx, {"questions": []}, answers, {}, machine, job)
    assert job.kinds == (["path-entry"] if tab else ["schedule-install", "path-entry"])
    if tab:
        assert "0 9 * * *" in machine.tab and "may still run too" in " ".join(job.receipt)


@pytest.mark.parametrize("how", [{"refuse": REFUSED}, {"answer": TimeoutExpired("x", 30)}])
def test_a_whole_install_keeps_its_result(box, how, tmp_path, monkeypatch):  # noqa: F811
    user = SimpleNamespace(pw_name="tester", pw_dir=str(tmp_path))
    monkeypatch.setattr("pwd.getpwuid", lambda _uid: user)
    here = RunResult(0, "\\\\wsl.localhost\\Ubuntu-24.04\\\n", "")
    machine = Wsl("", Windows(**how, wslpath=here))
    b = box(platform="wsl2", run=machine)
    result = apply(b, "updates=on", "updates_time=09:00", "path_entry=yes")
    assert waiting_kinds(result) == ["schedule-install", "path-entry"]
    assert result["receipt"] and machine.tab == ""
    assert schedule.unknown(machine, platform="wsl2", env=b.ctx.env, home=b.ctx.home) == WIN


def test_the_real_change_waits_too(silent):
    ctx, _machine = silent("absent")
    assert pending.propose(ctx, "schedule-install", {"time": "06:00"}, why="x").status == "pending"


# --- what was shown is what happens (findings 4, 5 and 7) ----------------------------------


def test_an_off_never_forgets_the_task_after_a_slow_crontab(wsl):
    ctx, machine = wsl("there", LINE)
    preview = ScheduleRemove().preview(ctx, {})

    def slow(cmd, **how):
        answer = machine(cmd, **how)
        if cmd == ["crontab", "-l"]:  # longer than a look is remembered
            windows_task.forget()
            machine.windows.answer = NO_POWERSHELL
        return answer

    with pytest.raises(SetupError) as raised:
        ScheduleRemove().apply_seen(dataclasses.replace(ctx, run=slow), {}, preview)
    assert raised.value.code == "EMB-62" and "may still run" in raised.value.friendly
    assert NAME in machine.windows.tasks


@pytest.mark.parametrize("change, params", [(ScheduleInstall(), {"time": "06:00"}), (None, {})])
def test_a_preview_survives_windows_going_away_while_it_is_made(wsl, change, params):
    ctx, machine = wsl("there", LINE)

    def slow(cmd, **how):
        answer = machine(cmd, **how)
        if cmd == ["crontab", "-l"]:
            windows_task.forget()
            machine.windows.answer = NO_POWERSHELL
        return answer

    preview = (change or ScheduleMove()).preview(dataclasses.replace(ctx, run=slow), params)
    assert preview.before[0] == "Windows updates embeddington every night at 07:30."


@pytest.mark.parametrize(
    "kind, params", [("schedule-install", {"time": "06:00"}), ("schedule-remove", {})]
)
@pytest.mark.parametrize("back", [True, False], ids=["came back", "went away"])
def test_a_change_that_isnt_as_shown_still_waits(wsl, monkeypatch, kind, params, back):
    ctx, machine = wsl("there", LINE)
    there, away = (None, NO_POWERSHELL) if back else (NO_POWERSHELL, None)
    machine.windows.answer = away
    real = schedule.turn_off if kind == "schedule-remove" else schedule.install

    def then(*args, **how):
        machine.windows.answer = there
        return real(*args, **how)

    monkeypatch.setattr(schedule, real.__name__, then)
    proposal = pending.propose(ctx, kind, params, why="because")
    with pytest.raises(SetupError) as raised:
        pending.apply_prepared(ctx, pending.prepare_approval(ctx, proposal.id))
    assert raised.value.code == "EMB-72" and "nothing was changed" in raised.value.friendly
    assert f"approve {proposal.id}" in raised.value.fix_command
    assert [p.id for p in pending.list_proposals(ctx)] == [proposal.id]
    assert machine.tab == LINE


def test_the_shown_preview_has_no_new_key(wsl):
    ctx, _machine = wsl("there")
    preview = ScheduleRemove().preview(ctx, {})
    assert preview.about == "task-scheduler"
    assert set(preview.to_dict()) == {"title", "before", "after", "steps", "backup", "undo"}


def test_what_a_yes_covers_doesnt_hang_on_the_words(wsl):
    ctx, machine = wsl("there")
    preview = dataclasses.replace(ScheduleRemove().preview(ctx, {}), before=["In other words."])
    assert ScheduleRemove().apply_seen(ctx, {}, preview) == "Nightly updates are off."
    assert machine.windows.tasks == {}


def test_a_move_with_nothing_left_to_move_is_done(silent):
    ctx, machine = silent("absent", LINE)
    proposal = pending.propose(ctx, "schedule-move", {}, why="because")
    machine.tab = OTHERS  # by hand
    with pytest.raises(SetupError) as raised:
        pending.prepare_approval(ctx, proposal.id)
    assert raised.value.code == "EMB-82" and "Already done" in raised.value.friendly
    preview = ScheduleMove().preview(ctx, {})
    assert preview.steps == []
    machine.windows.answer = machine.windows.refuse = None
    assert "no embeddington line" in ScheduleMove().apply_seen(ctx, {}, preview)
    assert machine.windows.tasks == {} and machine.tab == OTHERS


# --- words that are always true (findings 3 and 6) -----------------------------------------


def test_nothing_promises_that_a_missed_update_runs(wsl, monkeypatch):
    ctx, _machine = wsl("absent", LINE)
    told = "Windows is told to run a missed update as soon as it can, once you are logged in again"
    after = " ".join(ScheduleMove().preview(ctx, {}).after)
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    why = []
    deps = {"move_due": lambda: True, "propose": lambda _k, _p, said: why.append(said)}
    cli._queue_move(None, deps, "refreshed")
    assert told in after and "told to run a missed one as soon as it can" in why[0]
    assert not any(promise in after + why[0] for promise in NEVER)


@pytest.mark.parametrize("state", ["absent", "there", "off", "unknown"])
@pytest.mark.parametrize("no", [False, True], ids=["", "after a no"])
def test_the_offer_is_announced_only_when_it_comes(wsl, state, no):
    ctx, machine = wsl(state, LINE)
    if no:
        declined.said_no(ctx.state_dir(), "schedule-move", {})
    job = Job("updates")
    plan._on_old_cron(ctx, "06:00", False, machine, job)
    said = " ".join(job.receipt)
    assert "your crontab still runs them" in said
    assert ("the next update offers" in said) is (state in ("absent", "there") and not no)


# --- how to delete the task (findings 8 and 9) ---------------------------------------------


@pytest.mark.parametrize("answer", [NO_POWERSHELL, TimeoutExpired("x", 30)])
def test_an_uninstall_names_only_this_distributions_task(wsl, answer):
    ctx, machine = wsl()
    ctx.repo_root.mkdir(exist_ok=True)
    machine.windows.answer = answer
    run = Both(machine.windows)

    def sentence(env):
        windows_task.forget()
        found = uninstall.survey(run, ctx.repo_root, env=env, home=ctx.home, platform="wsl2")
        return found.unseen[-1]

    assert f"delete {ENDS}." in sentence(ctx.env) and "any task" not in sentence(ctx.env)
    unnamed = {key: value for key, value in ctx.env.items() if key not in ENV}
    machine.windows.wslpath = RunResult(1, "", "no")
    said = sentence(unnamed)
    assert "any task" not in said and "the name of this distribution" in said


def test_a_refused_deletion_names_no_command_that_is_going_away(wsl, tmp_path):
    _ctx, machine = wsl("there")

    class Refuses(Windows):
        def play(self, script):
            return self.failed(REFUSED) if "DeleteTask" in script else super().play(script)

    refusing = Refuses()
    refusing.tasks = machine.windows.tasks
    text, _out = gone(tmp_path, refusing, ["y"], mapping={})
    assert "EMB-62" in text and "delete" in text and "settings set" not in text


# --- a Windows that always refuses, and one that can't be asked (findings 10 and 11) -------


def test_a_new_time_reaches_the_line_and_warns_of_a_task(silent):
    ctx, machine = silent("there", OTHERS + LINE)
    note = settings.set_value(ctx, "updates.time", "09:00").note
    assert "0 9 * * *" in machine.tab and machine.tab.startswith(OTHERS)
    assert WIN in note and "made earlier may still run too, at its old time" in note
    assert settings.load(ctx)["updates.time"] == "09:00"


def test_a_new_time_with_nothing_to_change_still_fails(silent):
    ctx, _machine = silent("there")
    with pytest.raises(SetupError):
        settings.set_value(ctx, "updates.time", "09:00")
    assert "updates.time" not in settings.load(ctx)


@pytest.mark.parametrize("tab", ["", LINE])
def test_a_new_time_without_windows_has_the_sentence_of_on_and_off(ctx_factory, tab):
    ctx = ctx_factory(run=without_windows(Wsl(tab)), platform="wsl2")
    assert settings.set_value(ctx, "updates.time", "09:00").note == OLD_TASK
    linux = dataclasses.replace(ctx, run=Wsl(tab), platform="linux")
    assert settings.set_value(linux, "updates.time", "09:00").note == ""


@pytest.mark.parametrize("no", [True, False], ids=["after a no", "nobody chose"])
@pytest.mark.parametrize("flow", ["--update", "--repair"])
def test_an_attended_run_after_a_no_shows_no_error(silent, monkeypatch, no, flow):
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    monkeypatch.setenv("WSL_DISTRO_NAME", ENV["WSL_DISTRO_NAME"])
    ctx, _machine = silent("absent")
    if no:
        settings.save(ctx, {"updates.enabled": "off"})
    asked = []
    code, text, _steps = mac_update(
        monkeypatch, ctx, (flow,), input_fn=lambda *_: asked.append(1) or ""
    )
    assert code == 0 and ("EMB-62" in text) is not no
    assert settings.load(ctx).get("updates.enabled") == ("off" if no else None)


@pytest.mark.parametrize("crontab", ["hangs", "unreadable"])
@pytest.mark.parametrize("flow", ["--update", "--repair"])
def test_after_a_no_a_line_that_may_run_is_named(silent, monkeypatch, crontab, flow):
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    monkeypatch.setenv("WSL_DISTRO_NAME", ENV["WSL_DISTRO_NAME"])
    ctx, machine = silent("absent", unreadable=crontab == "unreadable")
    settings.save(ctx, {"updates.enabled": "off"})

    def run(cmd, **how):
        if crontab == "hangs" and cmd[0] == "crontab":
            raise LookTimedOut(cmd)  # as `reading.limited_run` hands it on
        return machine(cmd, **how)

    code, text, _steps = mac_update(monkeypatch, dataclasses.replace(ctx, run=run), (flow,))
    assert code == 0 and "Receipt" in text
    assert "EMB-62" in text and "crontab -" in text and "off, as you chose" not in text


@pytest.mark.parametrize(
    "how, note", [({"refuse": REFUSED}, "TASK_OLD_TIME"), ({"answer": NO_POWERSHELL}, "OLD_TASK")]
)
@pytest.mark.parametrize("by", ["settings", "answers"])
def test_a_new_time_that_missed_the_task_says_so_though_windows_is_back(wsl, how, note, by):
    ctx, machine = wsl("there", LINE)
    for name, value in how.items():
        setattr(machine.windows, name, value)
    windows_task.forget()

    def slow(cmd, **kw):
        answer = machine(cmd, **kw)
        if cmd[0] == "crontab" and cmd[1] != "-l":  # the line is written: Windows answers again
            machine.windows.refuse = machine.windows.answer = None
            windows_task.forget()
        return answer

    ctx = dataclasses.replace(ctx, run=slow)
    if by == "settings":
        said = settings.set_value(ctx, "updates.time", "09:00").note
    else:
        job = Job("updates", "updates_time")
        plan._on_old_cron(ctx, "09:00", True, slow, job)
        said = " ".join(job.receipt)
    assert getattr(schedule, note) in said and "0 9 * * *" in machine.tab
    assert schedule.installed_time(machine, **where(ctx)) == "07:30"


def test_the_installers_steps_say_the_same(silent, monkeypatch):
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    monkeypatch.setenv("WSL_DISTRO_NAME", ENV["WSL_DISTRO_NAME"])
    ctx, machine = silent("there")
    deps = cli._production_deps(ctx.repo_root, SimpleNamespace(yes=True), machine)
    assert deps["cron_present"]() is False and deps["scheduler"]() is None
    assert deps["schedule_unknown"]() == WIN and deps["asks_windows"]() is True
    assert deps["cron_time"]() is None and deps["move_due"]() is False
