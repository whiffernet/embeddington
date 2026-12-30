"""schedule.py: one door for the nightly schedule. The crontab is a fake and home is tmp_path."""

import io

import pytest
from rich.console import Console

from installer import launchd, schedule
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun, write_agent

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
    if agent:
        write_agent(tmp_path)
    got = schedule.on_cron_on_a_mac(crontab(line), platform=platform, home=tmp_path)
    assert got is due


def test_place_names_where_the_schedule_is():
    assert schedule.place("launchd") == "a launchd agent"
    assert schedule.place("cron") == "your crontab"


@pytest.mark.parametrize(
    "platform, words",
    [
        ("darwin", "this Mac has no nightly update"),
        ("linux", "your crontab has no embeddington line"),
        ("wsl2", "your crontab has no embeddington line"),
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
    assert schedule.install(run, "/opt/emb", time="06:00", **kw) == "installed"
    assert [c["cmd"][0] for c in run.calls][:2] == ["crontab", "crontab"]
    assert schedule.remove(crontab(LINE), platform=platform, home=tmp_path) == "removed"
    assert schedule.set_time(crontab(LINE), "/opt/emb", "08:00", **kw) == "refreshed"
    assert schedule.set_time(crontab(""), "/opt/emb", "08:00", **kw) == "absent"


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
    assert run.calls == [] and not launchd.present(tmp_path)


def test_mac_offer_a_no_changes_nothing(tmp_path):
    run = FakeRun()
    outcome, text, _asked = offer(run, tmp_path, answer="n")
    assert outcome == "declined" and "Set up daily auto-updates at 06:00?" in text
    assert run.calls == [] and not launchd.present(tmp_path)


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


def test_mac_offer_shows_why_it_failed(tmp_path):
    run = FakeRun([RunResult(1, "", "crontab: permission denied")])
    outcome, text, _asked = offer(run, tmp_path)
    assert outcome == "failed" and "EMB-62" in text
    assert not launchd.present(tmp_path)


def test_linux_offer_is_crons(tmp_path):
    run = FakeRun([RunResult(127, "", "")])
    assert offer(run, tmp_path, platform="linux")[0] == "no-crontab"
