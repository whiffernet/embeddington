"""schedule.py: one door for the nightly schedule. The crontab is a fake and home is tmp_path."""

import pytest

from installer import launchd, schedule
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
