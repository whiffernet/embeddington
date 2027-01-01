"""schedule.py on WSL2, where Windows' Task Scheduler can run the nightly update.

Windows, PowerShell and the crontab are fakes, and home is tmp_path.
"""

import base64
import io
import re
from types import SimpleNamespace

import pytest
from rich.console import Console

from installer import cli, cron, launchd, schedule, windows_task
from installer.engine import context
from installer.engine.reading import LookTimedOut
from installer.errors import SetupError
from installer.runner import RunResult, TimeoutExpired
from tests.installer.test_cli import Recorder, make_deps
from tests.installer.test_schedule import LINE, Machine
from tests.installer.test_windows_task import (
    ENV,
    NAME,
    NO_POWERSHELL,
    REFUSED,
    Windows,
    linux_user,  # noqa: F401 (an autouse fixture)
    switched_off,
)

OTHERS = "0 1 * * * backup\n"
WHICH = {"which": lambda _n: None}
TASK = "the task in Windows' Task Scheduler"


class Wsl(Machine):
    """A WSL2 with a crontab, and with Windows behind it."""

    def __init__(self, tab="", windows=None, **how):
        super().__init__(tab, **how)
        self.windows = windows or Windows()

    def __call__(self, cmd, **how):
        if cmd[0] == "wslpath" or cmd[0].endswith("powershell.exe"):
            return self.windows(cmd, **how)
        assert cmd[0] != "launchctl"
        return super().__call__(cmd, **how)

    def writes(self):
        return [cmd for cmd in self.calls if cmd[0] == "crontab" and cmd[1] != "-l"]


@pytest.fixture(autouse=True)
def no_launchd(monkeypatch):
    def no(*_a, **_k):
        raise AssertionError("touched launchd")

    for name in ("install", "remove", "refresh", "present", "installed_time", "desktop_login"):
        monkeypatch.setattr(launchd, name, no)


def there(home, tab="", time="07:30", **how):
    """A machine on which an older clone's task runs at ``time``."""
    machine = Wsl(tab, **how)
    windows_task.install(machine.windows, "/old/emb", time=time, env=ENV, home=home, **WHICH)
    windows_task.forget()
    return machine


def off(home, tab="", **how):
    machine = there(home, tab, **how)
    machine.windows.tasks[NAME] = switched_off(machine.windows.tasks[NAME], "Settings")
    return machine


def unknown(home, tab="", **how):
    machine = there(home, tab, **how)
    machine.windows.refuse = REFUSED
    return machine


def where(home):
    return {"platform": "wsl2", "env": ENV, "home": home}


def read(machine, home):
    kw = where(home)
    return (
        schedule.scheduler(machine, **kw),
        schedule.present(machine, **kw),
        schedule.installed_time(machine, **kw),
        schedule.on_old_cron(machine, **kw),
        schedule.unknown(machine, **kw),
    )


WIN = "Windows' Task Scheduler"


@pytest.mark.parametrize(
    "make, tab, answers",
    [
        (there, "", ("task-scheduler", True, "07:30", False, "")),
        (there, LINE, ("task-scheduler", True, "07:30", True, "")),
        (off, "", (None, False, None, False, "")),
        (off, LINE, ("cron", True, "07:15", True, "")),
        (unknown, "", (None, False, None, False, WIN)),
        (unknown, LINE, ("cron", True, "07:15", True, WIN)),
        (lambda _h, tab: Wsl(tab), "", (None, False, None, False, "")),
        (lambda _h, tab: Wsl(tab), LINE, ("cron", True, "07:15", True, "")),
    ],
    ids=["there", "both", "off", "off+line", "unknown", "unknown+line", "absent", "line"],
)
def test_what_each_reader_says(tmp_path, make, tab, answers):
    assert read(make(tmp_path, tab), tmp_path) == answers


def test_a_task_whose_time_cant_be_read_never_borrows_the_crontabs(tmp_path):
    machine = Wsl(LINE)
    machine.windows.tasks[NAME] = "<Task/>"
    assert schedule.scheduler(machine, **where(tmp_path)) == "task-scheduler"
    assert schedule.installed_time(machine, **where(tmp_path)) is None


def test_unknown_names_everything_that_couldnt_be_read(tmp_path):
    kw = where(tmp_path)
    assert schedule.unknown(Wsl(unreadable=True), **kw) == "your crontab"
    both = unknown(tmp_path, unreadable=True)
    assert schedule.unknown(both, **kw) == f"your crontab and {WIN}"
    late = Wsl(windows=Windows(answer=LookTimedOut(["powershell.exe", "-NoProfile"])))
    assert schedule.unknown(late, **kw) == WIN


def test_unknown_on_a_mac_and_on_linux(tmp_path):
    mac = Machine(unreadable=True)
    assert schedule.unknown(mac, platform="darwin", home=tmp_path) == "your crontab"
    assert schedule.unknown(Machine(), platform="darwin", home=tmp_path) == ""
    linux = Machine(unreadable=True)
    assert schedule.unknown(linux, platform="linux", home=tmp_path) == ""
    assert linux.calls == []


@pytest.mark.parametrize("error", [TimeoutExpired("x", 30), LookTimedOut(["powershell.exe", "-N"])])
def test_a_timeout_of_windows_is_unknown(tmp_path, error):
    assert schedule.unknown(Wsl(LINE, Windows(answer=error)), **where(tmp_path)) == WIN


@pytest.mark.parametrize("error", [TimeoutExpired("x", 30), LookTimedOut(["powershell.exe", "-N"])])
def test_a_reader_lets_only_a_timeout_of_the_crontab_through(tmp_path, error):
    for ask in (schedule.scheduler, schedule.present, schedule.installed_time):
        assert ask(Wsl("", Windows(answer=error)), **where(tmp_path)) in (None, False)

        def run(cmd, **how):
            if cmd[0] == "crontab":
                raise error
            return Wsl()(cmd, **how)

        with pytest.raises(TimeoutExpired):
            ask(run, **where(tmp_path))


def test_the_words_for_wsl2(tmp_path):
    assert schedule.place("task-scheduler") == WIN
    assert schedule.missing("wsl2") == "this WSL2 has no nightly update"
    assert schedule.missing("wsl2", Wsl(), env=ENV) == "this WSL2 has no nightly update"


def install(machine, home, time="06:00", **kw):
    return schedule.install(machine, "/new/emb", time=time, **WHICH, **where(home), **kw)


def failed(change):
    with pytest.raises(SetupError) as raised:
        change()
    assert raised.value.code == "EMB-62"
    return raised.value


@pytest.mark.parametrize("make", [there, off, lambda _h, tab: Wsl(tab)])
@pytest.mark.parametrize("tab", ["", OTHERS + LINE])
def test_install_makes_the_task_and_then_drops_the_line(tmp_path, make, tab):
    machine = make(tmp_path, tab)
    order = []

    def run(cmd, **how):
        if cmd[0] == "crontab" and cmd[1] != "-l":
            order.append(len(machine.windows.tasks) and machine.windows.count("RegisterTask"))
        return machine(cmd, **how)

    before = machine.windows.count("RegisterTask")
    assert install(run, tmp_path) == "installed"
    assert read(machine, tmp_path)[:4] == ("task-scheduler", True, "06:00", False)
    assert machine.tab == (OTHERS if tab else "")
    assert order == ([before + 1] if tab else [])


@pytest.mark.parametrize("make", [off, lambda _h, tab, **how: Wsl(tab, **how)])
def test_install_takes_a_new_task_away_when_the_line_cant_go(tmp_path, make):
    """One that was off ran nothing, so only the line is left, as before."""
    machine = make(tmp_path, LINE, unwritable=True)
    error = failed(lambda: install(machine, tmp_path))
    assert machine.windows.tasks == {} and machine.tab == LINE
    assert "the nightly schedule wasn't changed and your crontab line is as it was" in (
        error.friendly
    )
    assert "macOS" not in error.friendly + error.fix


@pytest.mark.parametrize("make", [there, unknown])
def test_install_keeps_an_older_task_when_the_line_cant_go(tmp_path, make):
    machine = make(tmp_path, LINE, unwritable=True)
    windows_task.look(machine, env=ENV)  # so that only the look was refused
    machine.windows.refuse = None
    error = failed(lambda: install(machine, tmp_path))
    assert list(machine.windows.tasks) == [NAME] and machine.tab == LINE
    assert error.friendly == (
        f"Both are set up now: {TASK}, at 06:00, and the embeddington line in your crontab, "
        "which couldn't be removed."
    )


@pytest.mark.parametrize("answer", [Windows.failed(REFUSED), NO_POWERSHELL])
def test_install_names_a_new_task_that_couldnt_be_taken_away(tmp_path, answer):
    machine = Wsl(LINE, unwritable=True)

    def run(cmd, **how):
        if cmd[0] == "crontab" and cmd[1] != "-l":
            machine.windows.answer = answer
        return machine(cmd, **how)

    error = failed(lambda: install(run, tmp_path))
    assert "your crontab line is as it was" in error.friendly
    assert "new task in Windows' Task Scheduler couldn't be taken away" in error.friendly
    assert "Task Scheduler in Windows" in error.fix


def test_install_refused_by_windows_leaves_the_line(tmp_path):
    machine = unknown(tmp_path, LINE)
    error = failed(lambda: install(machine, tmp_path))
    assert error.friendly.endswith("The embeddington line in your crontab is still there.")
    assert machine.tab == LINE and machine.writes() == []


def test_install_beside_an_unreadable_crontab_changes_nothing(tmp_path):
    machine = Wsl(LINE, unreadable=True)
    error = failed(lambda: install(machine, tmp_path))
    assert machine.windows.tasks == {}
    assert "Mac" not in error.friendly + error.fix


@pytest.mark.parametrize("change", [schedule.remove, schedule.turn_off])
@pytest.mark.parametrize("make", [there, off, lambda _h, tab: Wsl(tab)])
@pytest.mark.parametrize("tab", ["", OTHERS + LINE])
def test_remove_takes_both_away(tmp_path, change, make, tab):
    machine = make(tmp_path, tab)
    nothing = not machine.windows.tasks and not tab
    assert change(machine, **where(tmp_path)) == ("absent" if nothing else "removed")
    assert machine.windows.tasks == {} and machine.tab == (OTHERS if tab else "")


@pytest.mark.parametrize("change", [schedule.remove, schedule.turn_off])
def test_remove_drops_the_line_and_says_what_windows_didnt_do(tmp_path, change):
    machine = unknown(tmp_path, LINE)
    error = failed(lambda: change(machine, **where(tmp_path)))
    assert "embeddington" not in machine.tab and REFUSED in error.friendly
    assert error.friendly.endswith("The embeddington line in your crontab was removed.")
    assert REFUSED in failed(lambda: change(unknown(tmp_path), **where(tmp_path))).friendly


def test_remove_says_that_only_the_task_went(tmp_path):
    machine = there(tmp_path, LINE, unwritable=True)
    error = failed(lambda: schedule.remove(machine, **where(tmp_path)))
    assert machine.windows.tasks == {}
    assert error.friendly.startswith("The task in Windows' Task Scheduler is gone, but ")


def test_turn_off_isnt_stopped_by_an_unreadable_crontab(tmp_path):
    machine = there(tmp_path, LINE, unreadable=True)
    assert schedule.turn_off(machine, **where(tmp_path)) == "unread"
    assert machine.windows.tasks == {}


def set_time(machine, home, **kw):
    return schedule.set_time(machine, "/new/emb", "09:00", **WHICH, **where(home), **kw)


@pytest.mark.parametrize(
    "make, tab, outcome, time",
    [
        (there, "", "refreshed", "09:00"),
        (there, LINE, "refreshed", "09:00"),
        (off, "", "absent", None),
        (off, LINE, "refreshed", "09:00"),
        (lambda _h, tab: Wsl(tab), "", "absent", None),
        (lambda _h, tab: Wsl(tab), LINE, "refreshed", "09:00"),
    ],
)
def test_set_time_changes_what_is_there(tmp_path, make, tab, outcome, time):
    machine = make(tmp_path, tab)
    registered = machine.windows.count("RegisterTask")
    assert set_time(machine, tmp_path) == outcome
    assert schedule.installed_time(machine, **where(tmp_path)) == time
    assert cron.installed_time(machine) == ("09:00" if tab else None)
    assert machine.windows.count("RegisterTask") == registered + (make is there)


@pytest.mark.parametrize("how", [{"refuse": REFUSED}, {"answer": TimeoutExpired("x", 30)}])
def test_set_time_with_windows_not_answering_changes_only_a_line(tmp_path, how):
    machine = Wsl(LINE, Windows(**how))
    said = []
    assert set_time(machine, tmp_path, tell=said.append) == "refreshed"
    assert "0 9 * * *" in machine.tab and said == [schedule.TASK_OLD_TIME]
    assert WIN in failed(lambda: set_time(Wsl("", Windows(**how)), tmp_path)).friendly


def test_set_time_that_windows_refuses_though_it_can_be_read_leaves_the_line(tmp_path):
    machine = there(tmp_path, LINE)

    class Refuses(Windows):
        def play(self, script):
            return self.failed(REFUSED) if "RegisterTask" in script else super().play(script)

    refusing = Refuses()
    refusing.tasks = machine.windows.tasks
    machine.windows = refusing
    error = failed(lambda: set_time(machine, tmp_path))
    assert error.friendly.endswith("The embeddington line in your crontab is still there.")
    assert machine.tab == LINE


def test_set_time_with_one_of_both_says_which(tmp_path):
    machine = there(tmp_path, LINE, unwritable=True)
    error = failed(lambda: set_time(machine, tmp_path))
    assert error.friendly.startswith("The task in Windows' Task Scheduler runs at 09:00, but ")


def test_set_time_beside_an_unreadable_crontab(tmp_path):
    said = []
    machine = there(tmp_path, unreadable=True)
    assert set_time(machine, tmp_path, tell=said.append) == "refreshed"
    assert said == [schedule.LINE_MAY_RUN]
    error = failed(lambda: set_time(Wsl(LINE, unreadable=True), tmp_path))
    assert "Couldn't read your crontab" in error.friendly and "Mac" not in error.fix


def renew(machine, home):
    console = Console(file=io.StringIO(), width=1000)
    outcome = schedule.refresh(console, machine, "/new/emb", **WHICH, **where(home))
    return outcome, " ".join(console.file.getvalue().split())


@pytest.mark.parametrize(
    "make, tab, outcome",
    [
        (there, "", "refreshed"),
        (there, LINE, "refreshed"),
        (off, "", "absent"),
        (off, LINE, "refreshed"),
        (lambda _h, tab: Wsl(tab), "", "absent"),
        (lambda _h, tab: Wsl(tab), LINE, "refreshed"),
    ],
)
def test_refresh_renews_what_is_there_and_never_makes_a_task(tmp_path, make, tab, outcome):
    machine = make(tmp_path, tab)
    before = dict(machine.windows.tasks)
    assert renew(machine, tmp_path) == (outcome, "")
    assert ("/new/emb" in machine.tab) is bool(tab)
    if make is there:
        assert "/new/emb" in machine.windows.tasks[NAME]
        assert windows_task.look(machine, env=ENV).time == "07:30"
    else:
        assert machine.windows.tasks == before
    assert renew(machine, tmp_path) == ("absent" if outcome == "absent" else "unchanged", "")


def test_refresh_shows_that_windows_didnt_answer(tmp_path):
    outcome, said = renew(unknown(tmp_path), tmp_path)
    assert outcome == "failed" and "EMB-62" in said and REFUSED in said
    machine = unknown(tmp_path, LINE)
    outcome, said = renew(machine, tmp_path)
    # Where Windows always refuses, every update would fail beside a line that works.
    assert outcome == "refreshed" and said == schedule.TASK_MAY_RUN and "/new/emb" in machine.tab
    assert renew(machine, tmp_path) == ("unchanged", "")
    late = Wsl(windows=Windows(answer=TimeoutExpired("x", 120)))
    assert renew(late, tmp_path)[0] == "failed"


def test_refresh_shows_a_task_that_couldnt_be_renewed(tmp_path):
    """Windows can be read, so this isn't one that always refuses."""
    machine = there(tmp_path, LINE)

    def run(cmd, **how):
        machine.windows.refuse = None
        if cmd[0].endswith("powershell.exe"):
            script = base64.b64decode(cmd[4]).decode("utf-16-le")
            machine.windows.refuse = REFUSED if "RegisterTask" in script else None
        return machine(cmd, **how)

    outcome, said = renew(run, tmp_path)
    assert outcome == "failed" and REFUSED in said and "crontab is still there" in said


def test_set_time_notices_windows_going_away_half_way(tmp_path):
    machine = there(tmp_path, LINE)

    def run(cmd, **how):
        answer = machine(cmd, **how)
        if cmd[0] == "crontab":  # a slow one: what Windows said before isn't remembered
            windows_task.forget()
            machine.windows.answer = NO_POWERSHELL
        return answer

    error = failed(lambda: set_time(run, tmp_path))
    assert "update time wasn't changed" in error.friendly and machine.tab == LINE


def test_refresh_shows_a_line_that_couldnt_be_renewed(tmp_path):
    outcome, said = renew(there(tmp_path, LINE, unwritable=True), tmp_path)
    assert outcome == "failed" and "The task in Windows' Task Scheduler was renewed." in said
    assert "macOS" not in said


def test_refresh_beside_an_unreadable_crontab(tmp_path):
    outcome, said = renew(there(tmp_path, unreadable=True), tmp_path)
    assert outcome == "refreshed" and "may still run" in said


def offer(machine, home, answer="y", assume_yes=False, **kw):
    console = Console(file=io.StringIO(), width=1000)
    asked = []

    def reply(*_a):
        asked.append(True)
        return answer

    how = {"assume_yes": assume_yes, "input_fn": reply, **where(home), **kw}
    outcome = schedule.offer(console, machine, "/new/emb", **how)
    return outcome, console.file.getvalue(), len(asked)


@pytest.mark.parametrize("make", [off, lambda _h: Wsl()])
def test_offer_asks_where_nothing_runs(tmp_path, make):
    machine = make(tmp_path)
    before = dict(machine.windows.tasks)
    assert offer(machine, tmp_path, assume_yes=True) == ("skipped-unattended", "", 0)
    assert offer(machine, tmp_path, answer="n")[::2] == ("declined", 1)
    assert machine.windows.tasks == before and machine.tab == ""
    assert offer(machine, tmp_path)[::2] == ("installed", 1)
    assert schedule.scheduler(machine, **where(tmp_path)) == "task-scheduler"


@pytest.mark.parametrize("default", [True, False])
def test_enter_leaves_a_task_that_is_turned_off_in_windows(tmp_path, default):
    machine = off(tmp_path)
    before = dict(machine.windows.tasks)
    outcome, said, asked = offer(machine, tmp_path, answer="", default=default)
    assert (outcome, asked, machine.windows.tasks) == ("declined", 1, before)
    assert "turned off there" in said


@pytest.mark.parametrize("starts, time", [("T07:30:00", "07:30"), ("T07:30:00Z", "06:00")])
def test_a_yes_turns_it_on_again_at_its_old_time(tmp_path, monkeypatch, starts, time):
    machine, asked = off(tmp_path), []
    machine.windows.tasks[NAME] = machine.windows.tasks[NAME].replace("T07:30:00", starts)
    confirm = schedule.ui.confirm
    monkeypatch.setattr(
        schedule.ui,
        "confirm",
        lambda con, text, **how: asked.append(text) or confirm(con, text, **how),
    )
    assert offer(machine, tmp_path)[0] == "installed"
    assert schedule.installed_time(machine, **where(tmp_path)) == time
    assert asked == [f"Turn it on again, daily at {time}?"]


@pytest.mark.parametrize("assume_yes", [True, False])
@pytest.mark.parametrize("make, tab", [(there, ""), (there, LINE), (off, LINE)])
def test_offer_renews_what_is_there(tmp_path, make, tab, assume_yes):
    machine = make(tmp_path, tab)
    assert offer(machine, tmp_path, assume_yes=assume_yes) == ("refreshed", "", 0)


@pytest.mark.parametrize("assume_yes", [True, False])
@pytest.mark.parametrize(
    "answer",
    [Windows.failed(REFUSED), TimeoutExpired("x", 30), LookTimedOut(["powershell.exe", "-"])],
)
def test_offer_never_takes_no_answer_for_no_task(tmp_path, answer, assume_yes):
    machine = Wsl(windows=Windows(answer=answer))
    outcome, said, asked = offer(machine, tmp_path, assume_yes=assume_yes)
    assert (outcome, asked) == ("failed", 0) and "EMB-62" in said
    assert machine.tab == ""


def test_offer_beside_an_unreadable_crontab_asks_for_no_word_about_a_mac(tmp_path):
    outcome, said, asked = offer(Wsl(unreadable=True), tmp_path, person=True)
    assert (outcome, asked) == ("failed", 1) and "Mac" not in said


# --- no Windows program can be started: everything is as on plain Linux -------------------


def everything(platform, home, tab, **broken):
    """What every function answers, prints and writes, each on a machine of its own."""
    said = []
    kw = {"platform": platform, "env": ENV, "home": home}
    console = Console(file=io.StringIO(), width=1000)
    for ask in (
        lambda m: schedule.scheduler(m, **kw),
        lambda m: schedule.present(m, **kw),
        lambda m: schedule.installed_time(m, **kw),
        lambda m: schedule.on_old_cron(m, **kw),
        lambda m: schedule.unknown(m, **kw),
        lambda m: schedule.missing(platform, m, env=ENV),
        lambda m: schedule.install(m, "/new/emb", time="06:00", **WHICH, **kw),
        lambda m: schedule.remove(m, **kw),
        lambda m: schedule.turn_off(m, **kw),
        lambda m: schedule.set_time(m, "/new/emb", "09:00", **WHICH, **kw),
        lambda m: schedule.refresh(console, m, "/new/emb", **WHICH, **kw),
        lambda m: offer(m, home, platform=platform),
        lambda m: offer(m, home, answer="n", platform=platform),
        lambda m: offer(m, home, assume_yes=True, platform=platform),
    ):
        machine = Wsl(tab, Windows(answer=NO_POWERSHELL), **broken)
        try:
            got = ask(machine)
        except SetupError as err:
            got = (err.code, err.friendly, err.fix, err.fix_command)
        calls = [re.sub(r"\S*embeddington-\S+\.cron", "FILE", " ".join(c)) for c in machine.calls]
        said.append((got, machine.tab, calls, console.file.getvalue()))
        if platform == "linux":
            assert machine.windows.calls == []
    return said


@pytest.mark.parametrize("broken", [{}, {"unwritable": True}, {"unreadable": True}])
@pytest.mark.parametrize("tab", ["", OTHERS + LINE])
def test_without_windows_everything_is_as_on_linux(tmp_path, tab, broken):
    assert everything("wsl2", tmp_path, tab, **broken) == everything(
        "linux", tmp_path, tab, **broken
    )


def test_a_caller_can_learn_that_windows_wasnt_asked(tmp_path):
    blind = Wsl(windows=Windows(answer=NO_POWERSHELL))
    assert schedule.windows_not_asked(blind, platform="wsl2", env=ENV) is True
    for machine in (Wsl(), unknown(tmp_path)):
        assert schedule.windows_not_asked(machine, platform="wsl2", env=ENV) is False
    for platform in ("linux", "darwin"):
        other = Machine()
        assert schedule.windows_not_asked(other, platform=platform, env=ENV) is False
        assert other.calls == []


def test_a_container_on_a_wsl2_machine_is_as_on_linux(tmp_path):
    run = Machine(LINE)

    def container(cmd, **how):
        if cmd[0] != "crontab":
            return RunResult(127, "", f"command not found: {cmd[0]}")
        return run(cmd, **how)

    kw = {"platform": "wsl2", "env": {}, "home": tmp_path}
    assert schedule.set_time(container, "/new/emb", "09:00", **WHICH, **kw) == "refreshed"
    assert schedule.scheduler(container, **kw) == "cron"


# --- the wizard and `update`: WSL2 isn't taken for Linux ----------------------------------


@pytest.fixture
def steps(tmp_path, monkeypatch):
    """The production steps on a WSL2, for the machine that is handed in."""
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setenv("WSL_DISTRO_NAME", ENV["WSL_DISTRO_NAME"])
    return lambda machine: cli._production_deps("/new/emb", SimpleNamespace(yes=True), machine)


def test_the_production_steps_see_the_task(tmp_path, steps):
    machine = there(tmp_path)
    deps = steps(machine)
    assert deps["cron_present"]() is True and deps["scheduler"]() == "task-scheduler"
    assert deps["cron_time"]() == "07:30" and deps["schedule_unknown"]() == ""
    assert deps["refresh_cron"](Console(file=io.StringIO())) == "refreshed"
    assert "/new/emb" in machine.windows.tasks[NAME]
    windows_task.forget()
    assert steps(unknown(tmp_path))["schedule_unknown"]() == WIN


def test_the_move_is_due_with_a_line_also_beside_a_task(tmp_path, steps):
    """A move that was cut off leaves both, and then the update runs twice."""
    assert steps(there(tmp_path, LINE))["move_due"]() is True
    assert steps(there(tmp_path))["move_due"]() is False


def test_moved_says_that_windows_gave_no_answer(tmp_path, steps):
    real = steps(unknown(tmp_path))
    deps = make_deps(Recorder())
    for name in ("cron_present", "schedule_unknown", "refresh_cron"):
        deps[name] = real[name]
    out = io.StringIO()
    assert cli._moved_flow(Console(file=out, width=300), deps) == 1
    assert "EMB-62" in out.getvalue() and "Nightly updates" in out.getvalue()


def test_the_receipts_know_the_task():
    said = cli._cron_receipt("unchanged", "/opt/emb", platform="wsl2", time="07:30")
    assert said.startswith("  Auto-updates: on (daily 07:30).") and "crontab" not in said
    did = {"data_mode": "up_to_date", "applied": 0}
    said = cli._update_receipt(
        did, 1, 1, False, "refreshed", "/opt/emb", platform="wsl2", scheduler="task-scheduler"
    )
    assert "the nightly schedule was renewed" in said and "cron refreshed" not in said
