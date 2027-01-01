"""schedule.py: one door for the nightly schedule. The crontab is a fake and home is tmp_path."""

import io
from pathlib import Path

import pytest
from rich.console import Console

from installer import launchd, schedule
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun, without_windows, write_agent

LINE = "15 7 * * * cd /x && .venv/bin/embeddington-setup --yes\n"


def crontab(text):
    """A run whose every answer is this crontab."""
    return FakeRun([RunResult(0, text, "")] * 10)


@pytest.mark.parametrize("line", ["", LINE])
def test_the_agent_runs_it_on_a_mac_with_or_without_a_cron_line(tmp_path, line):
    write_agent(tmp_path)
    kw = {"platform": "darwin", "home": tmp_path}
    assert schedule.scheduler(crontab(line), **kw) == "launchd"
    assert schedule.present(crontab(line), **kw)
    assert schedule.installed_time(crontab(line), **kw) == "06:00"


def test_a_mac_with_only_the_cron_line_is_still_on_cron(tmp_path):
    kw = {"platform": "darwin", "home": tmp_path}
    assert schedule.scheduler(crontab(LINE), **kw) == "cron"
    assert schedule.present(crontab(LINE), **kw)
    assert schedule.installed_time(crontab(LINE), **kw) == "07:15"


def test_neither_is_no_schedule(tmp_path):
    kw = {"platform": "darwin", "home": tmp_path}
    assert schedule.scheduler(crontab(""), **kw) is None
    assert not schedule.present(crontab(""), **kw)
    assert schedule.installed_time(crontab(""), **kw) is None


def test_an_agent_whose_time_cant_be_read_never_borrows_the_crontabs(tmp_path):
    write_agent(tmp_path, StartCalendarInterval={"Hour": 6})
    assert schedule.installed_time(crontab(LINE), platform="darwin", home=tmp_path) is None


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
def test_linux_never_looks_for_an_agent(tmp_path, monkeypatch, platform):
    def no(*_a, **_k):
        raise AssertionError("looked for an agent")

    monkeypatch.setattr(launchd, "present", no)
    monkeypatch.setattr(launchd, "installed_time", no)
    write_agent(tmp_path)
    kw = {"platform": platform, "home": tmp_path}
    assert schedule.scheduler(crontab(""), **kw) is None
    assert schedule.scheduler(crontab(LINE), **kw) == "cron"
    assert schedule.installed_time(crontab(LINE), **kw) == "07:15"


def test_no_platform_means_this_machines(tmp_path, monkeypatch):
    write_agent(tmp_path)
    monkeypatch.setattr(schedule.sys, "platform", "darwin")
    assert schedule.scheduler(crontab(""), home=tmp_path) == "launchd"
    monkeypatch.setattr(schedule.sys, "platform", "linux")
    assert schedule.scheduler(crontab(""), home=tmp_path) is None


@pytest.mark.parametrize(
    "platform, line, agent, due",
    [
        ("darwin", LINE, False, True),
        ("darwin", LINE, True, True),
        ("darwin", "", True, False),
        ("darwin", "", False, False),
        ("linux", LINE, False, False),
        ("wsl2", LINE, False, False),
    ],
)
def test_a_move_is_due_while_a_mac_has_a_cron_line(tmp_path, platform, line, agent, due):
    """On WSL2 without Windows; `test_schedule_wsl2.py` has the one with it."""
    if agent:
        write_agent(tmp_path)
    run = crontab(line) if platform != "wsl2" else without_windows(crontab(line))
    got = schedule.on_old_cron(run, platform=platform, home=tmp_path)
    assert got is due


def test_place_names_where_the_schedule_is():
    assert schedule.place("launchd") == "a launchd agent"
    assert schedule.place("cron") == "your crontab"


@pytest.mark.parametrize(
    "platform, words",
    [
        ("darwin", "this Mac has no nightly update"),
        ("linux", "your crontab has no embeddington line"),
        ("wsl2", "this WSL2 has no nightly update"),
    ],
)
def test_missing_words_the_absent_schedule(platform, words):
    assert schedule.missing(platform) == words


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
def test_linux_turns_it_on_and_off_with_cron_alone(tmp_path, monkeypatch, platform):
    def no(*_a, **_k):
        raise AssertionError("touched launchd")

    for name in ("install", "remove", "refresh", "present", "desktop_login"):
        monkeypatch.setattr(launchd, name, no)
    run = FakeRun([RunResult(1, "", "no crontab for me")])
    kw = {"platform": platform, "env": {}, "home": tmp_path}
    on = without_windows if platform == "wsl2" else lambda it: it
    assert schedule.install(on(run), "/opt/emb", time="06:00", **kw) == "installed"
    assert [c["cmd"][0] for c in run.calls][:2] == ["crontab", "crontab"]
    assert schedule.remove(on(crontab(LINE)), platform=platform, home=tmp_path) == "removed"
    assert schedule.set_time(on(crontab(LINE)), "/opt/emb", "08:00", **kw) == "refreshed"
    assert schedule.set_time(on(crontab("")), "/opt/emb", "08:00", **kw) == "absent"


def test_linux_a_time_that_cant_be_written_says_so_as_before(tmp_path):
    run = FakeRun([RunResult(0, LINE, ""), RunResult(1, "", "denied")])
    with pytest.raises(SetupError) as raised:
        schedule.set_time(run, "/opt/emb", "08:00", platform="linux", env={}, home=tmp_path)
    assert raised.value.friendly == (
        "Couldn't write the crontab, so the update time wasn't changed."
    )
    assert raised.value.fix == "Change the time yourself with `crontab -e`, or try again."


def offer(run, home, platform="darwin", answer="y", **kw):
    console = Console(file=io.StringIO(), width=200)
    asked = []

    def reply(*_a):
        asked.append(True)
        return answer

    kw = {"assume_yes": False, "default": True, "env": {}, **kw}
    outcome = schedule.offer(
        console, run, "/opt/emb", input_fn=reply, platform=platform, home=home, **kw
    )
    return outcome, console.file.getvalue(), asked


def test_mac_offer_under_yes_touches_nothing(tmp_path):
    run = FakeRun()
    assert offer(run, tmp_path, assume_yes=True) == ("skipped-unattended", "", [])
    assert [c["cmd"] for c in run.calls] == [["crontab", "-l"]] and not launchd.present(tmp_path)


def test_mac_offer_a_no_changes_nothing(tmp_path):
    run = FakeRun()
    outcome, text, _asked = offer(run, tmp_path, answer="n")
    assert outcome == "declined" and "Set up daily auto-updates at 06:00?" in text
    assert [c["cmd"] for c in run.calls] == [["crontab", "-l"]] and not launchd.present(tmp_path)


def test_mac_offer_a_yes_installs_the_agent(tmp_path):
    run = FakeRun([RunResult(1, "", "no crontab for me")])
    assert offer(run, tmp_path)[0] == "installed"
    assert launchd.installed_time(tmp_path) == "06:00"
    assert not any(c["cmd"][0] == "crontab" and c["cmd"][1] != "-l" for c in run.calls)


def test_mac_offer_without_a_login_starts_at_the_next(tmp_path):
    # crontab -l twice (offer, then install), launchctl enable, launchctl print
    none, ok = RunResult(127, "", ""), RunResult(0, "", "")
    run = FakeRun([none, none, ok, RunResult(125, "", "")])
    assert offer(run, tmp_path)[0] == "installed-next-login"


def test_mac_offer_a_yes_with_an_unreadable_crontab_shows_why_it_failed(tmp_path):
    outcome, text, asked = offer(Machine(LINE, unreadable=True), tmp_path)
    assert outcome == "failed" and "EMB-62" in text and asked == [True]
    assert not launchd.present(tmp_path)


@pytest.mark.parametrize("person", [True, False], ids=["person", "nobody"])
def test_mac_offer_turns_on_beside_an_unreadable_crontab_on_a_persons_word(tmp_path, person):
    outcome, text, asked = offer(Machine("", unreadable=True), tmp_path, person=person)
    assert outcome == ("installed" if person else "failed")
    assert launchd.present(tmp_path) is person and len(asked) == 1 + person
    assert ("the update runs twice every night" in " ".join(text.split())) is person


def test_mac_offer_enter_is_no_word_about_an_unreadable_crontab(tmp_path):
    outcome, text, _asked = offer(Machine(LINE, unreadable=True), tmp_path, answer="", person=True)
    assert outcome == "failed" and "EMB-62" in text and not launchd.present(tmp_path)


def test_mac_install_on_a_persons_word_still_takes_a_line_it_can_read(tmp_path):
    machine = Machine(LINE)
    schedule.install(
        machine, "/opt/emb", time="06:00", platform="darwin", env={}, home=tmp_path, no_line=True
    )
    assert launchd.present(tmp_path) and "embeddington" not in machine.tab


def test_mac_offer_a_no_with_an_unreadable_crontab_says_a_line_may_run(tmp_path):
    outcome, text, _asked = offer(Machine(LINE, unreadable=True), tmp_path, answer="n")
    assert outcome == "declined" and "EMB-62" not in text
    assert "an embeddington line in it may still run" in " ".join(text.split())


def test_mac_offer_under_yes_asks_nothing_about_a_crontab_it_cant_read(tmp_path):
    machine = Machine(LINE, unreadable=True)
    assert offer(machine, tmp_path, assume_yes=True) == ("skipped-unattended", "", [])


@pytest.mark.parametrize("assume_yes", [True, False], ids=["unattended", "attended"])
@pytest.mark.parametrize("has_agent, lined", [(True, False), (False, True), (True, True)])
def test_mac_offer_renews_what_is_there_and_asks_nothing(tmp_path, has_agent, lined, assume_yes):
    if has_agent:
        old_agent(tmp_path)
    machine = Machine(LINE if lined else "")
    got = offer(machine, tmp_path, assume_yes=assume_yes)
    assert got == ("refreshed", "", [])
    assert launchd.present(tmp_path) is has_agent
    assert ("/opt/emb" in machine.tab) is lined
    assert offer(machine, tmp_path, assume_yes=assume_yes) == ("unchanged", "", [])


def test_mac_offer_shows_why_the_line_couldnt_be_renewed(tmp_path):
    machine = Machine(LINE, unwritable=True)
    outcome, text, asked = offer(machine, tmp_path)
    assert outcome == "failed" and asked == [] and machine.tab == LINE
    assert LINE_KEPT in " ".join(text.split())


def test_linux_offer_is_crons(tmp_path):
    run = FakeRun([RunResult(127, "", "")])
    assert offer(run, tmp_path, platform="linux")[0] == "no-crontab"


# --- refresh: what an update and --moved renew ------------------------------------------


class Machine:
    """A crontab and a `launchctl`; each can be made to fail."""

    def __init__(self, tab="", *, unreadable=False, unwritable=False, bootstrap=0):
        self.tab, self.calls, self.bootstrap = tab, [], bootstrap
        self.unreadable, self.unwritable = unreadable, unwritable

    def __call__(self, cmd, **_kw):
        self.calls.append(list(cmd))
        if cmd == ["crontab", "-l"]:
            if self.unreadable:
                return RunResult(1, "", "crontab: permission denied")
            return RunResult(0, self.tab, "")
        if cmd[0] == "crontab":
            if self.unwritable:
                return RunResult(1, "", "denied")
            self.tab = Path(cmd[1]).read_text()
        if cmd[:2] == ["launchctl", "bootstrap"]:
            return RunResult(self.bootstrap, "", "Input/output error")
        return RunResult(0, "", "")


NO_DOCKER = {"which": lambda _n: None}


LINE_KEPT = (
    "Couldn't write the crontab, so your crontab line is as it was. It may still name an "
    "old folder or container runtime."
)


def renew(machine, home, platform="darwin", env=None):
    console = Console(file=io.StringIO(), width=1000)
    outcome = schedule.refresh(
        console,
        machine,
        "/new/emb",
        platform=platform,
        env={} if env is None else env,
        home=home,
        **NO_DOCKER,
    )
    return outcome, " ".join(console.file.getvalue().split())


def old_agent(home):
    launchd.install(Machine(), "/old/emb", time="07:15", env={}, home=home, **NO_DOCKER)


def agent_text(home):
    return launchd.agent_path(home).read_text()


@pytest.mark.parametrize("has_agent, lined", [(True, False), (False, True), (True, True)])
def test_refresh_renews_what_a_mac_has(tmp_path, has_agent, lined):
    if has_agent:
        old_agent(tmp_path)
    machine = Machine(LINE if lined else "")
    assert renew(machine, tmp_path) == ("refreshed", "")
    assert launchd.present(tmp_path) is has_agent
    if has_agent:
        assert "/new/emb" in agent_text(tmp_path)
        assert launchd.installed_time(tmp_path) == "07:15"
    assert ("/new/emb" in machine.tab) is lined
    assert renew(machine, tmp_path) == ("unchanged", "")


def test_refresh_with_nothing_scheduled_makes_nothing(tmp_path):
    machine = Machine()
    assert renew(machine, tmp_path) == ("absent", "")
    assert machine.calls == [["crontab", "-l"]] and not launchd.present(tmp_path)


def test_refresh_under_the_agent_writes_the_file_and_leaves_launchctl_alone(tmp_path):
    old_agent(tmp_path)
    machine = Machine()
    env = {"XPC_SERVICE_NAME": launchd.LABEL}
    assert renew(machine, tmp_path, env=env) == ("refreshed", "")
    assert "/new/emb" in agent_text(tmp_path)
    assert not any(c[0] == "launchctl" for c in machine.calls)


def test_refresh_an_agent_that_cant_be_loaded_is_shown(tmp_path):
    old_agent(tmp_path)
    outcome, said = renew(Machine(bootstrap=5), tmp_path)
    assert outcome == "failed" and "EMB-62" in said
    assert "crontab" not in said
    assert "/old/emb" in agent_text(tmp_path)


def test_refresh_a_failed_agent_still_renews_the_line_and_says_it_runs(tmp_path):
    old_agent(tmp_path)
    machine = Machine(LINE, bootstrap=5)
    outcome, said = renew(machine, tmp_path)
    assert outcome == "failed" and "EMB-62" in said
    assert "The embeddington line in your crontab is still there." in said
    assert "/new/emb" in machine.tab


@pytest.mark.parametrize("has_agent", [True, False])
def test_refresh_a_line_that_cant_be_written_is_shown(tmp_path, has_agent):
    if has_agent:
        old_agent(tmp_path)
    machine = Machine(LINE, unwritable=True)
    outcome, said = renew(machine, tmp_path)
    assert outcome == "failed" and "EMB-62" in said
    assert LINE_KEPT in said
    assert "keeps running" not in said and "is still there" not in said
    assert ("The launchd agent was renewed." in said) is has_agent
    assert machine.tab == LINE


@pytest.mark.parametrize("has_agent", [True, False])
def test_refresh_an_unreadable_crontab_is_not_taken_for_an_empty_one(tmp_path, has_agent):
    if has_agent:
        old_agent(tmp_path)
    outcome, said = renew(Machine(LINE, unreadable=True), tmp_path)
    if has_agent:  # it came once the line was gone, or on a person's word that there is none
        assert outcome == "refreshed" and "may still run" in said and "EMB-62" not in said
        # A nightly update that changes nothing doesn't say it again.
        assert renew(Machine(LINE, unreadable=True), tmp_path) == ("unchanged", "")
        return
    assert outcome == "failed"
    assert "Couldn't read your crontab" in said and "so it was left alone" in said
    assert "is still there" not in said


def test_refresh_both_failing_shows_both(tmp_path):
    old_agent(tmp_path)
    outcome, said = renew(Machine(LINE, unwritable=True, bootstrap=5), tmp_path)
    assert outcome == "failed" and said.count("EMB-62") >= 2
    assert "was renewed" not in said and "is still there" not in said


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
@pytest.mark.parametrize("broken", [{}, {"unwritable": True}, {"unreadable": True}])
def test_linux_refresh_is_crons_and_silent(tmp_path, monkeypatch, platform, broken):
    def no(*_a, **_k):
        raise AssertionError("touched launchd")

    for name in ("present", "refresh"):
        monkeypatch.setattr(launchd, name, no)
    machine = Machine(LINE, **broken)
    run = without_windows(machine) if platform == "wsl2" else machine
    outcome, said = renew(run, tmp_path, platform=platform)
    assert outcome == ("failed" if broken else "refreshed")
    assert said == ""
