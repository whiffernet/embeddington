"""WSL2 in the whole commands: the offer to move an old line, receipts, status and uninstall.

Windows, PowerShell and the crontab are fakes, and home is tmp_path.
"""

import io
from datetime import datetime, timedelta, timezone

import pytest
from rich.console import Console

from installer import cli, cron, schedule, status, uninstall, windows_task
from installer.engine import context, pending
from installer.runner import RunResult, TimeoutExpired
from tests.installer.engine.test_unattended import (
    AGENT_RENEWED,
    CRON_RENEWED,
    MOVED_WRONG,
    WENT_WRONG,
    mac_update,
    marked,
    moves,
)
from tests.installer.engine.test_windows_schedule import LINE, OTHERS
from tests.installer.test_cli import ALL_GOOD, Recorder, make_deps
from tests.installer.test_schedule_wsl2 import WIN
from tests.installer.test_uninstall import MapRun, drive, receipt_line
from tests.installer.test_windows_side import windows as a_pc
from tests.installer.test_windows_task import (
    ENV,
    NAME,
    NO_POWERSHELL,
    REFUSED,
    Windows,
    linux_user,  # noqa: F401 (an autouse fixture)
)

UPDATE = ("--update", "--yes")
WHY = (
    "WSL2 shuts down when nothing uses it, and then your crontab runs nothing. Windows' own "
    "scheduler starts WSL2 for the update, and is told to run a missed one as soon as it can."
)


@pytest.fixture
def update(monkeypatch):
    """One run of a command on a WSL2, with the production schedule steps and the real queue."""
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")

    def run(ctx, argv=UPDATE, *, distro=True, **how):
        if distro:
            monkeypatch.setenv("WSL_DISTRO_NAME", ENV["WSL_DISTRO_NAME"])
        else:
            monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
        windows_task.forget()
        code, text, steps = mac_update(monkeypatch, ctx, argv, **how)
        return code, " ".join(text.split()), steps

    return run


def registered(machine):
    return machine.windows.count("RegisterTask")


# --- the offer to move ---------------------------------------------------------------------


@pytest.mark.parametrize("by_cron", [False, True], ids=["by hand", "by the old line"])
def test_an_update_offers_the_move_once_and_changes_no_schedule(wsl, update, by_cron):
    env = {} if by_cron else ENV  # cron hands no WSL_DISTRO_NAME on
    ctx, machine = wsl("absent", OTHERS + LINE, interactive=False, env=env)
    machine.windows.wslpath = RunResult(0, "\\\\wsl.localhost\\Ubuntu-24.04\\\n", "")
    code, text, steps = update(ctx, distro=not by_cron)
    assert code == 0 and CRON_RENEWED in text
    [move] = moves(ctx)
    assert (move.params, move.why) == ({}, WHY)
    assert f"embeddington approve {move.id}" in text and "Let Windows run" in text
    assert ("updates", "waiting", "schedule-move") in steps
    assert registered(machine) == 0 and cron.installed_time(machine) == "07:15"
    update(ctx, distro=not by_cron)
    assert [p.id for p in moves(ctx)] == [move.id]


def test_a_no_to_the_move_lasts(wsl, update):
    ctx, machine = wsl("absent", LINE, interactive=False)
    update(ctx)
    pending.reject(ctx, moves(ctx)[0].id)
    machine.tab = machine.tab.replace("15 7 ", "45 8 ")
    code, _text, steps = update(ctx)
    assert code == 0 and moves(ctx) == [] and marked(steps) == []
    assert registered(machine) == 0 and "45 8 " in machine.tab


@pytest.mark.parametrize("state", ["off", "unknown"])
def test_the_move_isnt_offered_against_windows(wsl, update, state):
    """Somebody turned the task off there, or Windows refuses: a yes could only go wrong."""
    ctx, machine = wsl(state, LINE, interactive=False)
    before = registered(machine)
    code, text, _steps = update(ctx)
    assert code == 0 and moves(ctx) == [] and registered(machine) == before
    assert CRON_RENEWED in text and "EMB-62" not in text


def test_without_windows_nothing_is_offered(wsl, update):
    ctx, machine = wsl("absent", LINE, interactive=False)
    machine.windows.answer = NO_POWERSHELL
    code, text, steps = update(ctx)
    assert code == 0 and CRON_RENEWED in text and moves(ctx) == [] and marked(steps) == []


def test_yes_alone_turns_nothing_on(wsl, update):
    ctx, machine = wsl("absent", interactive=False)
    code, _text, steps = update(ctx)
    assert code == 0 and registered(machine) == 0 and machine.tab == ""
    [waits] = pending.list_proposals(ctx)
    assert waits.kind == "schedule-install" and WIN in " ".join(waits.preview["steps"])
    assert marked(steps) == [("updates", "waiting", "schedule-install")]


def test_a_task_turned_off_in_windows_stays_off(wsl, update):
    ctx, machine = wsl("off", interactive=False)
    before = dict(machine.windows.tasks)
    update(ctx)
    assert machine.windows.tasks == before and machine.tab == ""


def test_turned_on_again_by_a_person_it_keeps_its_time(wsl, update):
    ctx, machine = wsl("off")
    code, text, _steps = update(ctx, ("--update",), input_fn=lambda: "y")
    assert code == 0 and "Auto-updates: enabled (daily 07:30)" in text and "06:00" not in text
    assert windows_task.look(machine, env=ENV).time == "07:30"


# --- receipts ------------------------------------------------------------------------------


def test_an_update_renews_the_task(wsl, update):
    ctx, machine = wsl("there", interactive=False)
    code, text, _steps = update(ctx)
    assert code == 0 and AGENT_RENEWED in text and "cron" not in text
    assert str(ctx.repo_root) in machine.windows.tasks[NAME]


@pytest.mark.parametrize("tab", ["", LINE])
def test_a_windows_that_refuses_fails_an_update_only_without_a_line(wsl, update, tab):
    ctx, _machine = wsl("unknown", tab, interactive=False)
    code, text, _steps = update(ctx)
    assert code == 0
    assert (WENT_WRONG in text) is not bool(tab) and ("EMB-62" in text) is not bool(tab)
    assert (schedule.TASK_MAY_RUN in text) is bool(tab)


@pytest.mark.parametrize("outcome", ["declined", "skipped-unattended", "failed", "no-crontab"])
def test_a_receipt_beside_windows_never_asks_for_a_crontab_line(outcome):
    said = cli._cron_receipt(outcome, "/opt/emb", platform="wsl2", windows=True)
    assert said == cli._cron_receipt(outcome, "/opt/emb", platform="darwin")
    assert "crontab" not in said
    today = cli._cron_receipt(outcome, "/opt/emb", platform="wsl2")
    assert today == cli._cron_receipt(outcome, "/opt/emb", platform="linux")


def test_the_step_that_tells_the_receipts(wsl, monkeypatch):
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    monkeypatch.setenv("WSL_DISTRO_NAME", ENV["WSL_DISTRO_NAME"])

    def asks(machine):
        windows_task.forget()
        args = type("Args", (), {"yes": True})
        return cli._production_deps("/opt/emb", args, machine)["asks_windows"]()

    _ctx, machine = wsl("absent")
    assert asks(machine) is True
    machine.windows.answer = TimeoutExpired("x", 30)
    assert asks(machine) is True  # it is there, only slow
    machine.windows.answer = NO_POWERSHELL
    assert asks(machine) is False


# --- after the folder was moved ------------------------------------------------------------


def test_moved_points_the_task_at_the_new_folder(wsl, update):
    ctx, machine = wsl("there", interactive=False)
    code, text, _steps = update(ctx, ("--moved",))
    assert code == 0 and "✓ Nightly updates uses the new folder" in text
    assert str(ctx.repo_root) in machine.windows.tasks[NAME]


def test_moved_is_done_with_a_line_where_windows_always_refuses(wsl, update):
    ctx, machine = wsl("unknown", LINE, interactive=False)
    code, text, _steps = update(ctx, ("--moved",))
    assert code == 0 and "✓ Nightly updates uses the new folder" in text
    assert str(ctx.repo_root) in machine.tab and schedule.TASK_MAY_RUN in text


def test_moved_with_one_of_both_says_to_look_above(wsl, update):
    ctx, _machine = wsl("there", LINE, interactive=False, unwritable=True)
    code, text, _steps = update(ctx, ("--moved",))
    assert code == 1 and MOVED_WRONG in text and "couldn't be pointed" not in text


def test_moved_without_windows_has_todays_words(wsl, update):
    ctx, machine = wsl("absent", LINE, interactive=False, unwritable=True)
    machine.windows.answer = NO_POWERSHELL
    code, text, _steps = update(ctx, ("--moved",))
    assert code == 1 and "Nightly updates couldn't be pointed at the new folder" in text


# --- status, check and the notice ----------------------------------------------------------


@pytest.mark.parametrize(
    "name, unread, label",
    [
        ("task-scheduler", "", "task-scheduler 07:30"),
        (None, "", None),
        (None, WIN, "unknown"),
        ("unknown", "", "unknown"),
    ],
)
def test_the_schedule_is_unknown_and_not_none(name, unread, label):
    deps = {
        "scheduler": lambda: name,
        "cron_time": lambda: "07:30",
        "schedule_unknown": lambda: unread,
    }
    assert status.schedule_label(deps) == label


def test_the_check_shows_a_schedule_that_isnt_known():
    deps = {**make_deps(Recorder(state=ALL_GOOD)), "schedule_unknown": lambda: WIN}
    out = Console(file=io.StringIO(), width=300)
    cli.main(["--check"], console=out, deps=deps, input_fn=lambda: "")
    assert "nightly schedule unknown" in out.file.getvalue()


def test_the_notice_doesnt_call_it_not_set_up():
    old = (datetime.now(timezone.utc) - timedelta(days=47)).isoformat()
    rec = Recorder(state=ALL_GOOD, update_record={"at": old, "version": "v0.1.0"})
    deps = {**make_deps(rec), "schedule_unknown": lambda: WIN}
    out = Console(file=io.StringIO(), width=300)
    cli.main([], console=out, deps=deps, input_fn=lambda: "q")
    said = out.file.getvalue()
    assert f"{WIN} couldn't be read" in said and "aren't set up" not in said


# --- uninstall -----------------------------------------------------------------------------

ASK = "Remove the nightly-update task in Windows' Task Scheduler?"


class Both(MapRun):
    """A computer with everything `MapRun` has, and Windows behind it.

    ``folder`` is where Linux finds every folder of Windows.
    """

    def __init__(self, windows, mapping=None, folder="/no/such/folder"):
        super().__init__(mapping)
        self.windows, self.folder = windows, folder

    def __call__(self, cmd, **how):
        if cmd[:2] == ["wslpath", "-u"]:
            return RunResult(0, f"{self.folder}\n", "")
        if cmd[0] == "wslpath" or cmd[0].endswith("powershell.exe"):
            return self.windows(cmd, **how)
        return super().__call__(cmd, **how)


def gone(tmp_path, windows, answers=(), *, crontab="", mapping=None, **how):
    """An uninstall on WSL2; returns what it said, in one line, and as it was."""
    windows_task.forget()
    windows.wslpath = RunResult(0, "\\\\wsl.localhost\\Ubuntu-24.04\\\n", "")
    run = Both(windows, mapping, tmp_path)
    _rc, _rec, out = drive(
        tmp_path, [*answers, *["n"] * 6], run=run, platform="wsl2", crontab=crontab, **how
    )
    return " ".join(out.split()), out


@pytest.mark.parametrize("crontab", ["", LINE])
@pytest.mark.parametrize("state", ["there", "off"])
def test_uninstall_takes_the_task_away(wsl, tmp_path, state, crontab):
    _ctx, machine = wsl(state)
    text, out = gone(tmp_path, machine.windows, ["y"] * (2 if crontab else 1), crontab=crontab)
    detail = "1 task, turned off in Windows" if state == "off" else "1 task"
    assert f"nightly-update task in Windows' Task Scheduler ({detail})" in text and ASK in text
    assert machine.windows.tasks == {} and "task" in receipt_line(out, "Removed:")
    assert ("cron" in receipt_line(out, "Removed:")) is bool(crontab)
    assert "may still be" not in text


def test_uninstall_without_a_task_says_nothing_about_windows(tmp_path):
    text, _out = gone(tmp_path, a_pc())
    before, after = text.split("Deliberately not touched")
    assert "Windows" not in before and "Task Scheduler" not in after


@pytest.mark.parametrize(
    "windows, why",
    [
        ({"refuse": REFUSED}, f"{WIN} gave no answer"),
        ({"answer": TimeoutExpired("x", 30)}, f"{WIN} gave no answer"),
        ({"answer": NO_POWERSHELL}, "No Windows program can be started from here"),
    ],
    ids=["refused", "late", "no Windows"],
)
def test_uninstall_goes_on_and_says_that_a_task_may_be_left(tmp_path, windows, why):
    text, out = gone(tmp_path, Windows(**windows), ["y"], crontab=LINE)
    said = text.index(why)
    assert said < text.index("docker containers") and "embeddington update" in text[said:]
    assert 'delete the "embeddington update" task that ends in "' in text
    assert ASK not in text and "cron" in receipt_line(out, "Removed:")


def test_uninstall_shows_a_task_that_couldnt_be_deleted(wsl, tmp_path):
    _ctx, machine = wsl("there")
    windows = machine.windows

    class Refuses(Windows):
        def play(self, script):
            return self.failed(REFUSED) if "DeleteTask" in script else super().play(script)

    refusing = Refuses()
    refusing.tasks = windows.tasks
    text, out = gone(tmp_path, refusing, ["y"])
    assert "EMB-62" in text and "task" in receipt_line(out, "FAILED")


def test_uninstall_never_says_the_nightly_update_is_gone_when_it_may_not_be():
    went = uninstall._went
    assert went(["task"], [], False) == "The nightly update is removed."
    assert went(["cron"], ["task"], False) == went(["cron"], [], True) == ""


def test_the_survey_hands_over_every_sentence(wsl, tmp_path):
    """The app shows these, and reads nothing twice."""
    ctx, machine = wsl("unknown", unreadable=True)
    ctx.repo_root.mkdir(exist_ok=True)
    run = Both(machine.windows, {"crontab -l": RunResult(1, "", "denied")})
    found = uninstall.survey(run, ctx.repo_root, env=ctx.env, home=ctx.home, platform="wsl2")
    crontab, claude, task = found.unseen
    assert crontab == uninstall.CRONTAB_UNREAD and WIN in task
    assert "Claude on Windows may still have" in claude
    mac = uninstall.survey(run, ctx.repo_root, env=ctx.env, home=ctx.home, platform="darwin")
    assert mac.unseen == [uninstall.CRONTAB_UNREAD]


def test_a_crontab_that_hangs_doesnt_stop_an_uninstall(tmp_path):
    """The command gives its looks a limit; the app's own reading still gets its card."""
    from installer.engine.reading import LookTimedOut

    class Late(MapRun):
        def __call__(self, cmd, **how):
            if cmd == ["crontab", "-l"]:
                raise LookTimedOut(cmd)
            return super().__call__(cmd, **how)

    _rc, _rec, out = drive(tmp_path, ["n"] * 6, run=Late(), platform="linux", crontab=None)
    assert uninstall.CRONTAB_UNREAD in " ".join(out.split())


def test_the_command_hands_wsl2_on_to_the_uninstall(monkeypatch, tmp_path):
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    seen = {}
    monkeypatch.setattr(uninstall, "run_uninstall", lambda *_a, **how: seen.update(how) or 0)
    args = type("Args", (), {"yes": True})
    cli._production_deps(tmp_path, args, MapRun())["run_uninstall"](None, True, False, None)
    assert seen["platform"] == "wsl2"
