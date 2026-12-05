"""The schedule appliers and the updates.* settings, against a stored fake crontab."""

from pathlib import Path

import pytest

from installer import cron
from installer.engine import changes, pending, settings
from installer.engine.appliers import ScheduleInstall, ScheduleRemove
from installer.engine.levels import Level, Route
from installer.errors import SetupError
from installer.runner import RunResult


class CrontabRun:
    """A fake runner holding one crontab: `crontab -l` reads it, `crontab <file>` replaces it."""

    def __init__(self, tab=None, fail_write=False):
        self.tab = tab
        self.fail_write = fail_write
        self.writes = []
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        if cmd == ["crontab", "-l"]:
            if self.tab is None:
                return RunResult(1, "", "no crontab for me")
            return RunResult(0, self.tab, "")
        if cmd[0] == "crontab":
            if self.fail_write:
                return RunResult(1, "", "denied")
            self.tab = Path(cmd[1]).read_text()
            self.writes.append(self.tab)
            return RunResult(0, "", "")
        return RunResult(0, "", "")  # pgrep and friends: a daemon is running


def line(ctx, time="06:00"):
    return cron.cron_line(ctx.repo_root, which=ctx.which, time=time)


def test_appliers_are_registered_as_preview_first():
    assert isinstance(changes.REGISTRY["schedule-install"], ScheduleInstall)
    assert isinstance(changes.REGISTRY["schedule-remove"], ScheduleRemove)
    for kind in ("schedule-install", "schedule-remove"):
        assert changes.REGISTRY[kind].level is Level.PREVIEW_FIRST


def test_schedule_install_preview_and_apply(ctx_factory):
    run = CrontabRun("MAILTO=a\n0 1 * * * backup\n")
    ctx = ctx_factory(run=run)
    change = ScheduleInstall()
    preview = change.preview(ctx, {"time": "07:30"})
    assert preview.before == ["There is no embeddington line in your crontab."]
    assert preview.after == [line(ctx, "07:30")]
    assert preview.backup is None
    assert any("no backup" in step for step in preview.steps)
    assert "embeddington settings set updates.enabled off" in preview.undo
    assert "approve" in preview.undo
    assert run.writes == []  # a preview never writes
    assert change.is_done(ctx, {"time": "07:30"}) is False
    message = change.apply(ctx, {"time": "07:30"})
    assert "07:30" in message
    assert run.tab == "MAILTO=a\n0 1 * * * backup\n" + line(ctx, "07:30") + "\n"
    assert change.is_done(ctx, {"time": "07:30"}) is True


def test_schedule_install_is_done_when_line_present(ctx_factory):
    ctx = ctx_factory()
    ctx = ctx_factory(run=CrontabRun(line(ctx, "06:00") + "\n"))
    change = ScheduleInstall()
    assert change.is_done(ctx, {"time": "06:00"}) is True
    assert change.is_done(ctx, {"time": "07:00"}) is False
    assert change.preview(ctx, {"time": "06:00"}).steps == []


def test_schedule_install_apply_failure_is_emb62(ctx_factory):
    ctx = ctx_factory(run=CrontabRun(None, fail_write=True))
    with pytest.raises(SetupError) as exc:
        ScheduleInstall().apply(ctx, {"time": "06:00"})
    assert exc.value.code == "EMB-62"


@pytest.mark.parametrize("params", [{}, {"time": "25:00"}, {"time": "06:00", "x": "1"}])
def test_schedule_install_rejects_bad_params(ctx_factory, params):
    with pytest.raises(SetupError) as exc:
        ScheduleInstall().preview(ctx_factory(run=CrontabRun()), params)
    assert exc.value.code == "EMB-72"


def test_schedule_remove_preview_apply_and_done(ctx_factory):
    ctx = ctx_factory()
    run = CrontabRun("0 1 * * * backup\n" + line(ctx, "07:30") + "\n")
    ctx = ctx_factory(run=run)
    change = ScheduleRemove()
    preview = change.preview(ctx, {})
    assert "07:30" in preview.before[0]
    assert preview.backup is None
    assert "embeddington settings set updates.enabled on" in preview.undo
    assert change.is_done(ctx, {}) is False
    change.apply(ctx, {})
    assert run.tab == "0 1 * * * backup\n"
    assert change.is_done(ctx, {}) is True
    with pytest.raises(SetupError) as exc:
        change.preview(ctx, {"time": "06:00"})
    assert exc.value.code == "EMB-72"


def test_set_enabled_off_unattended_is_queued_not_applied(ctx_factory):
    ctx = ctx_factory()
    run = CrontabRun(line(ctx, "07:30") + "\n")
    ctx = ctx_factory(run=run, assume_yes=True)
    outcome = settings.set_value(ctx, "updates.enabled", "off")
    assert outcome.route is Route.QUEUE and outcome.proposal_id
    assert run.writes == []
    entry = pending.get(ctx, outcome.proposal_id)
    assert (entry.kind, entry.params) == ("schedule-remove", {})
    assert not (ctx.state_dir() / settings.SETTINGS_NAME).exists()


def test_set_enabled_on_proposes_install_with_the_right_time(ctx_factory):
    # nothing saved, nothing installed: the default
    ctx = ctx_factory(run=CrontabRun())
    first = settings.set_value(ctx, "updates.enabled", "on")
    assert pending.get(ctx, first.proposal_id).params == {"time": "06:00"}
    # a saved time wins when there is no schedule yet
    ctx2 = ctx_factory(run=CrontabRun())
    settings.set_value(ctx2, "updates.time", "08:15")
    second = settings.set_value(ctx2, "updates.enabled", "on")
    assert pending.get(ctx2, second.proposal_id).params == {"time": "08:15"}


def test_set_enabled_on_interactive_installs_after_approval(ctx_factory):
    run = CrontabRun()
    ctx = ctx_factory(run=run, interactive=True, input_fn=lambda _p="": "y")
    outcome = settings.set_value(ctx, "updates.enabled", "on")
    assert outcome.route is Route.CONFIRM
    assert run.tab == line(ctx) + "\n"


def test_set_time_rewrites_existing_line_without_asking(ctx_factory):
    ctx = ctx_factory()
    run = CrontabRun("0 1 * * * backup\n" + line(ctx, "06:00") + "\n")
    ctx = ctx_factory(run=run)  # not interactive: nobody to ask
    outcome = settings.set_value(ctx, "updates.time", "07:45")
    assert outcome.route is Route.APPLY and outcome.proposal_id is None
    assert run.tab == "0 1 * * * backup\n" + line(ctx, "07:45") + "\n"
    assert cron.installed_time(run) == "07:45"


def test_set_time_under_yes_still_rewrites_the_line(ctx_factory):
    ctx = ctx_factory()
    run = CrontabRun(line(ctx, "06:00") + "\n")
    ctx = ctx_factory(run=run, assume_yes=True, interactive=False)
    assert settings.set_value(ctx, "updates.time", "05:10").route is Route.APPLY
    assert cron.installed_time(run) == "05:10"
    assert pending.list_proposals(ctx) == []


def test_set_time_without_a_schedule_only_saves(ctx_factory):
    run = CrontabRun("0 1 * * * backup\n")
    ctx = ctx_factory(run=run)
    settings.set_value(ctx, "updates.time", "08:00")
    assert run.writes == []
    assert settings.load(ctx)["updates.time"] == "08:00"


def test_set_time_failure_is_emb62_and_saves_nothing(ctx_factory):
    ctx = ctx_factory()
    run = CrontabRun(line(ctx) + "\n", fail_write=True)
    ctx = ctx_factory(run=run)
    with pytest.raises(SetupError) as exc:
        settings.set_value(ctx, "updates.time", "07:00")
    assert exc.value.code == "EMB-62"
    assert "updates.time" not in settings.load(ctx)


def test_the_crontab_outranks_a_saved_value(ctx_factory):
    ctx = ctx_factory(run=CrontabRun())
    settings.set_value(ctx, "updates.time", "08:00")
    settings.save(ctx, {**settings.load(ctx), "updates.enabled": "off"})
    # a line appears by hand at 05:45
    hand = "45 5 * * * cd /x && .venv/bin/embeddington-setup --yes\n"
    views = {v.key: v for v in settings.view(ctx_factory(run=CrontabRun(hand)))}
    assert (views["updates.time"].value, views["updates.time"].source) == ("05:45", "detected")
    assert "08:00" in views["updates.time"].evidence
    assert (views["updates.enabled"].value, views["updates.enabled"].source) == ("on", "detected")
    assert "off" in views["updates.enabled"].evidence
    # no schedule: the saved time is what a future install will use; a stale "on" is not true
    settings.save(ctx, {**settings.load(ctx), "updates.enabled": "on"})
    views = {v.key: v for v in settings.view(ctx_factory(run=CrontabRun()))}
    assert (views["updates.time"].value, views["updates.time"].source) == ("08:00", "you")
    assert views["updates.enabled"].value == "off"
    assert "crontab" in views["updates.enabled"].evidence


def test_schedule_apply_never_writes_over_an_unreadable_crontab(ctx_factory):
    class Unreadable(CrontabRun):
        def __call__(self, cmd, **kw):
            if cmd == ["crontab", "-l"]:
                self.calls.append(list(cmd))
                return RunResult(1, "", "crontab: permission denied")
            return super().__call__(cmd, **kw)

    run = Unreadable("0 1 * * * backup\n")
    ctx = ctx_factory(run=run)
    with pytest.raises(SetupError) as exc:
        ScheduleInstall().apply(ctx, {"time": "06:00"})
    assert exc.value.code == "EMB-62"
    with pytest.raises(SetupError) as exc:
        ScheduleRemove().apply(ctx, {})
    assert exc.value.code == "EMB-62"
    assert run.writes == []
