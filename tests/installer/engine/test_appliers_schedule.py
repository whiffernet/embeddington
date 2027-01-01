"""The schedule appliers and the updates.* settings, against a stored fake crontab."""

import dataclasses
from pathlib import Path

import pytest

from installer import cron, launchd, schedule
from installer.engine import appliers, changes, pending, settings
from installer.engine.appliers import ScheduleInstall, ScheduleMove, ScheduleRemove
from installer.engine.levels import Level, Route
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import without_windows, write_agent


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


@pytest.mark.parametrize("platform,warned", [("linux", True), ("wsl2", True), ("darwin", False)])
def test_only_a_mac_skips_the_note_about_the_cron_daemon(ctx_factory, platform, warned):
    crontab = CrontabRun()

    def run(cmd, **kw):
        return crontab(cmd, **kw) if cmd[0] == "crontab" else RunResult(1, "", "")  # none found

    run = without_windows(run) if platform == "wsl2" else run
    message = ScheduleInstall().apply(ctx_factory(run=run, platform=platform), {"time": "06:00"})
    assert message.startswith("Nightly updates are on, at 06:00.")
    assert ("No cron daemon was detected" in message) is warned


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


@pytest.mark.parametrize("change", [ScheduleRemove(), ScheduleInstall()], ids=lambda c: c.kind)
def test_the_preview_says_commented_out_embeddington_lines_go_too(ctx_factory, change):
    """R63: the edit drops a hand-disabled (#-prefixed) embeddington line as well; the
    preview a person approves must say so rather than promise every other line stays."""
    ctx = ctx_factory()
    disabled = "# " + line(ctx, "05:00")
    run = CrontabRun("0 1 * * * backup\n" + disabled + "\n" + line(ctx, "07:30") + "\n")
    ctx = ctx_factory(run=run)
    params = {} if change.kind == "schedule-remove" else {"time": "08:00"}
    preview = change.preview(ctx, params)
    said = " ".join(preview.steps)
    assert "commented-out embeddington lines are removed too" in said
    assert "no backup" in said
    change.apply(ctx, params)
    assert disabled not in run.tab  # the behaviour the preview now names
    assert run.tab.startswith("0 1 * * * backup\n")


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


class UnreadableCrontab(CrontabRun):
    """`crontab -l` fails for a reason other than "no crontab"; writes are recorded."""

    SAID = "crontab: cannot open https://ci:CANARYTOK@spool.example/tabs: Permission denied"

    def __call__(self, cmd, **kw):
        if cmd == ["crontab", "-l"]:
            self.calls.append(list(cmd))
            return RunResult(1, "", self.SAID)
        return super().__call__(cmd, **kw)


def test_set_time_on_an_unreadable_crontab_carries_what_crontab_said(ctx_factory):
    """#13: the EMB-62 card shows `crontab -l`'s own words as evidence, redacted, and
    nothing is written or saved."""
    run = UnreadableCrontab("")
    ctx = ctx_factory(run=run)
    with pytest.raises(SetupError) as exc:
        settings.set_value(ctx, "updates.time", "07:00")
    err = exc.value
    assert err.code == "EMB-62"
    assert err.evidence is not None
    assert (err.evidence.command, err.evidence.exit_code) == ("crontab -l", 1)
    assert "Permission denied" in err.evidence.output_tail
    assert "spool.example/tabs" in err.evidence.output_tail
    shown = err.friendly + err.fix + err.evidence.output_tail
    assert "CANARYTOK" not in shown
    assert run.writes == []
    assert "updates.time" not in settings.load(ctx)


class LongUnreadableCrontab(UnreadableCrontab):
    # 21 + 35 + 173 = 229 characters: keeping the last 200 cuts just after "https://",
    # which would leave a schemeless "ci:CANARYTOK@..." that no URL scrub can see.
    SAID = (
        "crontab: cannot open "
        + "https://ci:CANARYTOK@spool.example/"
        + ": Permission denied "
        + "x" * 153
    )


def test_the_crontab_error_is_redacted_before_it_is_cut_short(ctx_factory):
    """N-2: redact first, then keep the last 200 characters, in the card and its evidence."""
    assert len(LongUnreadableCrontab.SAID) == 229
    ctx = ctx_factory(run=LongUnreadableCrontab(""))
    with pytest.raises(SetupError) as exc:
        settings.set_value(ctx, "updates.time", "07:00")
    err = exc.value
    assert err.code == "EMB-62"
    shown = err.friendly + err.fix + err.evidence.output_tail
    assert "CANARYTOK" not in shown
    assert err.evidence.output_tail.endswith("x" * 153)
    assert len(err.evidence.output_tail) <= 200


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


# --- a Mac: launchd ------------------------------------------------------------------

OTHERS = "MAILTO=a\n0 1 * * * backup\n"
PLIST = f"~/Library/LaunchAgents/{launchd.LABEL}.plist"
NONE_ON_A_MAC = "embeddington has no nightly update on this Mac."
NEXT_LOGIN = "They start the next time you log in on this Mac's desktop."
TURN_ON = "embeddington settings set updates.enabled on"
LOG_IN = f"Log in on the Mac's desktop, then run `{TURN_ON}` there."
MAY_RUN = (
    "Your crontab couldn't be read, so an embeddington line in it may still run: look with "
    "`crontab -e`."
)
UNREADABLE = "Your crontab couldn't be read, so an embeddington line may still be in it."
EITHER = " Your crontab couldn't be changed either: look with `crontab -e`."
NOBODY = "Nobody is logged in on this Mac's desktop."
LINE_THERE = "The embeddington line in your crontab is still there."


class MacRun(CrontabRun):
    """A Mac's runner: the stored crontab, and a `launchctl` that answers by its verb."""

    def __init__(
        self, tab=None, *, login=True, bootstrap=0, fail_write=False, fail_read=False, on_write=None
    ):
        super().__init__(tab, fail_write)
        self.login = login
        # One exit code for every bootstrap, or a list used up one call at a time (then 0).
        self.bootstrap = bootstrap
        self.fail_read = fail_read
        self.on_write = on_write

    def __call__(self, cmd, **kw):
        if cmd[0] == "launchctl":
            self.calls.append(list(cmd))
            if cmd[1] == "print":
                return RunResult(0 if self.login else 125, "not an interface", "")
            if cmd[1] == "bootstrap":
                rc = self.bootstrap
                if isinstance(rc, list):
                    rc = rc.pop(0) if rc else 0
                return RunResult(rc, "", "Input/output error")
            return RunResult(0, "", "")
        if cmd == ["crontab", "-l"] and self.fail_read:
            self.calls.append(list(cmd))
            return RunResult(1, "", "crontab: permission denied")
        if cmd[0] == "crontab" and cmd[1] != "-l":
            if self.on_write:
                self.on_write()
        return super().__call__(cmd, **kw)

    def verbs(self):
        """What changed something, in order: launchctl's verbs and "crontab"."""
        changed = []
        for cmd in self.calls:
            if cmd[0] == "launchctl" and cmd[1] != "print":
                changed.append(cmd[1])
            elif cmd[0] == "crontab" and cmd[1] != "-l":
                changed.append("crontab")
        return changed


def mac(ctx_factory, run, **kw):
    return ctx_factory(run=run, platform="darwin", **kw)


def cron_job(ctx_factory, time="07:30"):
    """The crontab of a Mac from before launchd: other people's lines around ours."""
    return OTHERS + line(ctx_factory(), time) + "\n# mine\n"


def command_of(ctx):
    return launchd.agent(ctx.repo_root, which=ctx.which, env=ctx.env, home=ctx.home)[
        "ProgramArguments"
    ][2]


def agent_of(ctx):
    path = launchd.agent_path(ctx.home)
    return path.read_bytes() if path.exists() else None


def failed(change, ctx, params):
    with pytest.raises(SetupError) as exc:
        change.apply(ctx, params)
    assert exc.value.code == "EMB-62"
    return exc.value


def test_the_move_is_registered_as_preview_first():
    assert isinstance(changes.REGISTRY["schedule-move"], ScheduleMove)
    assert changes.REGISTRY["schedule-move"].level is Level.PREVIEW_FIRST
    assert not hasattr(ScheduleMove, "setting")


def test_mac_install_preview_without_a_schedule(ctx_factory):
    run = MacRun(OTHERS)
    ctx = mac(ctx_factory, run)
    preview = ScheduleInstall().preview(ctx, {"time": "06:00"})
    assert preview.title == "Update embeddington every night at 06:00"
    assert preview.before == [NONE_ON_A_MAC]
    assert preview.after == [
        "macOS updates embeddington every night at 06:00, or when the Mac wakes.",
        f"It runs: {command_of(ctx)}",
    ]
    assert preview.steps == [f"Write {PLIST}.", "Load it, so that it runs from tonight."]
    assert preview.backup is None
    assert "embeddington settings set updates.enabled off" in preview.undo
    assert run.verbs() == [] and agent_of(ctx) is None


@pytest.mark.parametrize(
    "when, said",
    [
        ({"Hour": 7, "Minute": 30}, "macOS updates embeddington every night at 07:30."),
        ({"Hour": 7}, "macOS updates embeddington on its own schedule."),
    ],
)
def test_mac_install_preview_names_the_agent_that_is_there(ctx_factory, when, said):
    ctx = mac(ctx_factory, MacRun(""))
    write_agent(ctx.home, StartCalendarInterval=when)
    preview = ScheduleInstall().preview(ctx, {"time": "06:00"})
    assert preview.before == [said]
    assert preview.steps


def test_mac_install_with_the_agent_already_at_the_time_has_no_steps(ctx_factory):
    ctx = mac(ctx_factory, MacRun(""))
    write_agent(ctx.home)
    preview = ScheduleInstall().preview(ctx, {"time": "06:00"})
    assert preview.before == ["macOS updates embeddington every night at 06:00."]
    assert preview.steps == []
    assert preview.undo == "Nothing to undo: no change is needed."


@pytest.mark.parametrize(
    "change, params",
    [(ScheduleInstall(), {"time": "07:30"}), (ScheduleMove(), {})],
    ids=["install", "move"],
)
def test_mac_previews_name_the_cron_line_and_its_removal(ctx_factory, change, params):
    ctx = mac(ctx_factory, MacRun(cron_job(ctx_factory)))
    preview = change.preview(ctx, params)
    assert preview.before == ["Your crontab has an embeddington line that runs at 07:30."]
    assert preview.after[0] == (
        "macOS updates embeddington every night at 07:30, or when the Mac wakes."
    )
    assert preview.steps == [
        f"Write {PLIST}.",
        "Load it, so that it runs from tonight.",
        "Remove the embeddington line from your crontab.",
        appliers._NO_BACKUP,
    ]


PRIVATE = (
    "This clone is in a folder macOS keeps private (Documents, Desktop, Downloads, iCloud "
    "Drive), so macOS may not let the update read it. Move the folder first."
)


@pytest.mark.parametrize(
    "change, params",
    [(ScheduleInstall(), {"time": "07:30"}), (ScheduleMove(), {})],
    ids=["install", "move"],
)
def test_mac_previews_warn_last_about_a_folder_macos_keeps_private(ctx_factory, change, params):
    ctx = mac(ctx_factory, MacRun(cron_job(ctx_factory)))
    assert PRIVATE not in change.preview(ctx, params).after
    inside = dataclasses.replace(ctx, repo_root=ctx.home / "Documents" / "embeddington")
    after = change.preview(inside, params).after
    assert after[-1] == PRIVATE and len(after) == 3


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
def test_a_documents_folder_off_a_mac_changes_no_preview(ctx_factory, platform):
    run = CrontabRun("")
    ctx = ctx_factory(run=without_windows(run) if platform == "wsl2" else run, platform=platform)
    inside = dataclasses.replace(ctx, repo_root=ctx.home / "Documents" / "embeddington")
    [after] = ScheduleInstall().preview(inside, {"time": "07:30"}).after
    assert after == line(inside, "07:30")


def test_mac_install_is_done_only_with_the_agent_at_the_time_and_no_cron_line(ctx_factory):
    change, run = ScheduleInstall(), MacRun("")
    ctx = mac(ctx_factory, run)
    assert not change.is_done(ctx, {"time": "06:00"})
    write_agent(ctx.home)
    assert change.is_done(ctx, {"time": "06:00"})
    assert not change.is_done(ctx, {"time": "07:00"})
    run.tab = cron_job(ctx_factory, "06:00")
    assert not change.is_done(ctx, {"time": "06:00"})


def test_mac_move_keeps_the_lines_time_and_loads_the_agent_first(ctx_factory):
    run = MacRun(cron_job(ctx_factory))
    ctx = mac(ctx_factory, run)
    change = ScheduleMove()
    assert change.preview(ctx, {}).title == "Let macOS run the nightly update"
    assert change.preview(ctx, {}).undo == (
        "Run `embeddington settings set updates.enabled off`, then approve, to stop the nightly "
        "update."
    )
    assert not change.is_done(ctx, {})
    assert change.apply(ctx, {}) == "Nightly updates are on, at 07:30."
    assert launchd.installed_time(ctx.home) == "07:30"
    assert run.verbs() == ["enable", "bootout", "bootstrap", "crontab"]
    assert run.tab == OTHERS + "# mine\n"
    assert change.is_done(ctx, {})


def test_mac_move_of_a_line_without_a_plain_time_uses_six(ctx_factory):
    run = MacRun("*/5 * * * * cd /x && .venv/bin/embeddington-setup --yes\n")
    ctx = mac(ctx_factory, run)
    preview = ScheduleMove().preview(ctx, {})
    assert preview.before == [
        "Your crontab has an embeddington line that runs on its own schedule."
    ]
    ScheduleMove().apply(ctx, {})
    assert launchd.installed_time(ctx.home) == "06:00"


@pytest.mark.parametrize("platform, code", [("linux", "EMB-72"), ("wsl2", "EMB-62")])
def test_the_move_is_refused_where_there_is_only_cron(ctx_factory, platform, code):
    run = CrontabRun("")
    ctx = ctx_factory(run=without_windows(run) if platform == "wsl2" else run, platform=platform)
    for step in (ScheduleMove().preview, ScheduleMove().is_done, ScheduleMove().apply):
        with pytest.raises(SetupError) as exc:
            step(ctx, {})
        assert exc.value.code == code
    assert run.writes == []


def test_the_move_takes_no_params(ctx_factory):
    with pytest.raises(SetupError) as exc:
        ScheduleMove().preview(mac(ctx_factory, MacRun("")), {"time": "06:00"})
    assert exc.value.code == "EMB-72"


# Rule 1
def test_mac_a_move_with_an_unreadable_crontab_changes_nothing(ctx_factory):
    run = MacRun(cron_job(ctx_factory), fail_read=True)
    ctx = mac(ctx_factory, run)
    error = failed(ScheduleMove(), ctx, {})
    assert "so it was left alone" in error.friendly
    assert run.verbs() == [] and agent_of(ctx) is None


# Rule 2
def test_mac_with_a_cron_line_and_no_desktop_login_changes_nothing(ctx_factory):
    before = cron_job(ctx_factory)
    run = MacRun(before, login=False)
    ctx = mac(ctx_factory, run)
    error = failed(ScheduleMove(), ctx, {})
    assert error.friendly == (
        "macOS's scheduler can only take over while someone is logged in on this Mac's desktop, "
        "so nothing was changed and your crontab line is still there."
    )
    assert error.fix == LOG_IN
    assert error.fix_command == TURN_ON
    assert run.tab == before and run.verbs() == [] and agent_of(ctx) is None


def test_mac_without_a_cron_line_or_a_login_starts_at_the_next_one(ctx_factory):
    run = MacRun(OTHERS, login=False)
    ctx = mac(ctx_factory, run)
    message = ScheduleInstall().apply(ctx, {"time": "06:00"})
    assert message == f"Nightly updates are on, at 06:00. {NEXT_LOGIN}"
    assert agent_of(ctx) and run.tab == OTHERS


# Rule 3
def test_mac_a_failed_load_leaves_the_cron_line(ctx_factory):
    before = cron_job(ctx_factory)
    run = MacRun(before, bootstrap=5)
    ctx = mac(ctx_factory, run)
    error = failed(ScheduleMove(), ctx, {})
    assert "wasn't changed" in error.friendly
    assert run.tab == before and agent_of(ctx) is None


def test_mac_a_crontab_that_cant_be_written_takes_the_new_agent_away(ctx_factory):
    before = cron_job(ctx_factory)
    run = MacRun(before, fail_write=True)
    ctx = mac(ctx_factory, run)
    error = failed(ScheduleMove(), ctx, {})
    assert error.friendly == (
        "Your crontab couldn't be changed, so the nightly schedule wasn't changed and your "
        "crontab line is as it was."
    )
    assert run.tab == before and agent_of(ctx) is None
    assert run.verbs()[-2:] == ["crontab", "bootout"]


def test_mac_a_crontab_that_turns_unreadable_takes_the_new_agent_away_too(ctx_factory):
    before = cron_job(ctx_factory)
    run = MacRun(before)
    ctx = mac(ctx_factory, run)

    def loaded(cmd, **kw):
        result = run(cmd, **kw)
        run.fail_read = run.fail_read or cmd[:2] == ["launchctl", "bootstrap"]
        return result

    failed(ScheduleMove(), mac(ctx_factory, loaded), {})
    assert run.tab == before and agent_of(ctx) is None


def test_mac_an_agent_that_was_there_stays_and_both_are_named(ctx_factory):
    before = cron_job(ctx_factory)
    run = MacRun(before, fail_write=True)
    ctx = mac(ctx_factory, run)
    write_agent(ctx.home)
    error = failed(ScheduleInstall(), ctx, {"time": "09:00"})
    assert error.friendly == (
        "Both are set up now: the launchd agent, at 09:00, and the embeddington line in your "
        "crontab, which couldn't be removed."
    )
    assert error.fix == "Remove the embeddington line yourself with `crontab -e`."
    assert run.tab == before and launchd.installed_time(ctx.home) == "09:00"


def test_mac_a_new_agent_that_cant_be_taken_away_is_named(ctx_factory, monkeypatch):
    def stuck(*_a, **_k):
        raise SetupError("EMB-62", "stopped", "delete it", fix_command="stop it")

    monkeypatch.setattr(launchd, "remove", stuck)
    before = cron_job(ctx_factory)
    run = MacRun(before, fail_write=True)
    ctx = mac(ctx_factory, run)
    error = failed(ScheduleMove(), ctx, {})
    assert "your crontab line is as it was" in error.friendly
    assert str(launchd.agent_path(ctx.home)) in error.friendly
    assert "stopped" not in error.friendly
    assert (error.fix, error.fix_command) == ("delete it", "stop it")
    assert run.tab == before and agent_of(ctx)


# Rule 4 and the remove preview
def test_mac_remove_preview_without_a_schedule(ctx_factory):
    ctx = mac(ctx_factory, MacRun(OTHERS))
    preview = ScheduleRemove().preview(ctx, {})
    assert preview.before == preview.after == [NONE_ON_A_MAC]
    assert preview.steps == []
    assert ScheduleRemove().is_done(ctx, {})


@pytest.mark.parametrize("agent, lined", [(True, False), (False, True), (True, True)])
def test_mac_remove_previews_and_removes_what_is_there(ctx_factory, agent, lined):
    run = MacRun(cron_job(ctx_factory) if lined else OTHERS)
    ctx = mac(ctx_factory, run)
    if agent:
        write_agent(ctx.home)
    preview = ScheduleRemove().preview(ctx, {})
    before, steps = [], []
    if agent:
        before.append("macOS updates embeddington every night at 06:00.")
        steps += ["Unload the launchd agent.", f"Delete {PLIST}."]
    if lined:
        before.append("Your crontab has an embeddington line that runs at 07:30.")
        steps += ["Remove the embeddington line from your crontab.", appliers._NO_BACKUP]
    assert (preview.before, preview.steps) == (before, steps)
    assert preview.after == [NONE_ON_A_MAC]
    assert "embeddington settings set updates.enabled on" in preview.undo
    assert not ScheduleRemove().is_done(ctx, {})
    assert ScheduleRemove().apply(ctx, {}) == "Nightly updates are off."
    assert agent_of(ctx) is None
    assert run.tab == (OTHERS + "# mine\n" if lined else OTHERS)
    assert ScheduleRemove().is_done(ctx, {})


def test_mac_remove_says_the_agent_is_gone_when_the_crontab_cant_be_written(ctx_factory):
    before = cron_job(ctx_factory)
    run = MacRun(before, fail_write=True)
    ctx = mac(ctx_factory, run)
    write_agent(ctx.home)
    error = failed(ScheduleRemove(), ctx, {})
    assert error.friendly.startswith("The launchd agent is gone, but your crontab couldn't be")
    assert "crontab -e" in error.fix
    assert agent_of(ctx) is None and run.tab == before


def test_mac_remove_without_an_agent_keeps_the_crontabs_own_words(ctx_factory):
    run = MacRun(cron_job(ctx_factory), fail_write=True)
    error = failed(ScheduleRemove(), mac(ctx_factory, run), {})
    assert "launchd" not in error.friendly and "weren't turned off" in error.friendly


# updates.time
def test_mac_set_time_rewrites_the_agent_at_once(ctx_factory):
    run = MacRun(OTHERS)
    ctx = mac(ctx_factory, run)
    write_agent(ctx.home)
    assert settings.set_value(ctx, "updates.time", "07:45").route is Route.APPLY
    assert launchd.installed_time(ctx.home) == "07:45"
    assert run.tab == OTHERS and run.writes == []


def test_mac_set_time_rewrites_a_cron_line_beside_the_agent(ctx_factory):
    run = MacRun(cron_job(ctx_factory))
    ctx = mac(ctx_factory, run)
    write_agent(ctx.home)
    settings.set_value(ctx, "updates.time", "07:45")
    assert launchd.installed_time(ctx.home) == cron.installed_time(run) == "07:45"


def test_mac_set_time_with_only_a_cron_line_makes_no_agent(ctx_factory):
    run = MacRun(cron_job(ctx_factory))
    ctx = mac(ctx_factory, run)
    settings.set_value(ctx, "updates.time", "07:45")
    assert cron.installed_time(run) == "07:45" and agent_of(ctx) is None


@pytest.mark.parametrize("agent", [True, False], ids=["agent", "no agent"])
def test_mac_set_time_with_an_unreadable_crontab_needs_an_agent(ctx_factory, agent):
    run = MacRun("", fail_read=True)
    ctx = mac(ctx_factory, run)
    if agent:
        write_agent(ctx.home)
        assert settings.set_value(ctx, "updates.time", "07:45").note == MAY_RUN
        assert launchd.installed_time(ctx.home) == "07:45"
        run.fail_read = False
        assert settings.set_value(ctx, "updates.time", "08:00").note == ""
        return
    with pytest.raises(SetupError) as exc:
        settings.set_value(ctx, "updates.time", "07:45")
    assert "so it was left alone" in exc.value.friendly and VOUCH in exc.value.fix
    assert agent_of(ctx) is None and "updates.time" not in settings.load(ctx)


def test_mac_set_time_that_fails_early_changes_nothing(ctx_factory):
    before = cron_job(ctx_factory)
    run = MacRun(before, bootstrap=[5])
    ctx = mac(ctx_factory, run)
    write_agent(ctx.home)
    old = agent_of(ctx)
    with pytest.raises(SetupError) as exc:
        settings.set_value(ctx, "updates.time", "07:45")
    assert "wasn't changed" in exc.value.friendly
    assert run.tab == before and agent_of(ctx) == old
    assert "updates.time" not in settings.load(ctx)


def test_mac_set_time_says_when_only_the_agent_has_the_new_time(ctx_factory):
    before = cron_job(ctx_factory)
    run = MacRun(before, fail_write=True)
    ctx = mac(ctx_factory, run)
    write_agent(ctx.home)
    with pytest.raises(SetupError) as exc:
        settings.set_value(ctx, "updates.time", "07:45")
    assert exc.value.friendly == (
        "The launchd agent runs at 07:45, but your crontab couldn't be changed, so the "
        "embeddington line there keeps its old time."
    )
    assert "crontab -e" in exc.value.fix
    assert run.tab == before and launchd.installed_time(ctx.home) == "07:45"


def test_the_crontab_goes_after_the_agent_is_loaded(ctx_factory):
    seen = []
    run = MacRun(cron_job(ctx_factory), on_write=lambda: seen.append(run.verbs()[-1]))
    ScheduleInstall().apply(mac(ctx_factory, run), {"time": "06:00"})
    assert seen == ["bootstrap"]


# --- through the approval path: propose, then approve, as a person does -----------------


VOUCH = "`embeddington settings set updates.enabled on` still turns the nightly update on"


def person(ctx_factory, run):
    return mac(ctx_factory, run, interactive=True, input_fn=lambda _p="": "y")


def waiting(ctx):
    return [(p.kind, p.status) for p in pending.list_proposals(ctx)]


def refused(step):
    with pytest.raises(SetupError) as exc:
        step()
    assert exc.value.code == "EMB-62"
    return exc.value


@pytest.mark.parametrize(
    "change, params",
    [(ScheduleInstall(), {"time": "06:00"}), (ScheduleRemove(), {}), (ScheduleMove(), {})],
    ids=["install", "remove", "move"],
)
def test_mac_an_unreadable_crontab_is_never_done(ctx_factory, change, params):
    ctx = mac(ctx_factory, MacRun("", fail_read=True))
    assert change.is_done(ctx, params) is False


def test_mac_an_agent_a_person_vouched_for_is_done_though_the_crontab_stays_unreadable(ctx_factory):
    """Else every unattended update would ask for the same yes again."""
    ctx = person(ctx_factory, MacRun("", fail_read=True))
    proposal = pending.propose(ctx, "schedule-install", {"time": "06:00"}, why="")
    assert pending.approve(ctx, proposal.id).result == "Nightly updates are on, at 06:00."
    assert launchd.installed_time(ctx.home) == "06:00"
    again = pending.propose(ctx, "schedule-install", {"time": "06:00"}, why="")
    assert (again.status, again.result) == ("applied", pending.ALREADY_DONE)


@pytest.mark.parametrize("how", ["no", "unattended"])
def test_mac_only_a_persons_yes_vouches_for_an_unreadable_crontab(ctx_factory, how):
    run = MacRun("", fail_read=True)
    there = how == "no"
    ctx = mac(ctx_factory, run, interactive=there, input_fn=lambda _p="": "n")
    proposal = pending.propose(ctx, "schedule-install", {"time": "06:00"}, why="")
    if there:
        assert pending.approve(ctx, proposal.id).status == "pending"
    else:
        with pytest.raises(pending.NeedsPerson):
            pending.approve(ctx, proposal.id)
    assert waiting(ctx) == [("schedule-install", "pending")]
    assert agent_of(ctx) is None and "bootstrap" not in run.verbs()


def test_mac_a_crontab_that_turned_unreadable_since_the_preview_needs_a_new_yes(ctx_factory):
    run = MacRun("")
    ctx = person(ctx_factory, run)
    proposal = pending.propose(ctx, "schedule-install", {"time": "06:00"}, why="")
    prepared = pending.prepare_approval(ctx, proposal.id)
    run.fail_read = True
    with pytest.raises(SetupError) as exc:
        pending.apply_prepared(ctx, prepared)
    assert exc.value.code == "EMB-72" and agent_of(ctx) is None


@pytest.mark.parametrize("good", range(10))
def test_mac_a_yes_to_a_preview_without_the_risk_vouches_for_nothing(ctx_factory, good):
    """However late `crontab -l` starts to fail, a line they were never asked about counts."""
    run = MacRun(cron_job(ctx_factory))
    left = [None]

    def flaky(cmd, **kw):
        if cmd == ["crontab", "-l"] and left[0] is not None:
            left[0] -= 1
            run.fail_read = left[0] < 0
        return run(cmd, **kw)

    ctx = person(ctx_factory, flaky)
    proposal = pending.propose(ctx, "schedule-install", {"time": "06:00"}, why="")
    prepared = pending.prepare_approval(ctx, proposal.id)
    assert schedule.UNREAD_RISK not in prepared.preview.before
    left[0] = good
    try:
        pending.apply_prepared(ctx, prepared)
    except SetupError:
        assert agent_of(ctx) is None and "embeddington" in run.tab
    else:
        assert agent_of(ctx) and "embeddington" not in run.tab


@pytest.mark.parametrize("login", [True, False], ids=["desktop", "ssh"])
@pytest.mark.parametrize("agent", [True, False], ids=["agent", "no agent"])
def test_mac_the_install_preview_says_what_a_wrong_yes_does(ctx_factory, agent, login):
    ctx = mac(ctx_factory, MacRun("", fail_read=True, login=login))
    before = []
    if agent:
        write_agent(ctx.home)
        before.append("macOS updates embeddington every night at 06:00.")
    if not login:
        before.append("Nobody is logged in on this Mac's desktop.")
    preview = ScheduleInstall().preview(ctx, {"time": "07:30"})
    assert preview.before == [*before, schedule.UNREAD_RISK]
    assert "the update runs twice every night" in schedule.UNREAD_RISK
    assert preview.after[-1] == "Say yes only if you know that no such line is there."
    assert len(preview.steps) == 2


def test_mac_approving_a_move_with_an_unreadable_crontab_leaves_it_waiting(ctx_factory):
    run = MacRun(cron_job(ctx_factory))
    ctx = person(ctx_factory, run)
    proposal = pending.propose(ctx, "schedule-move", {}, why="")
    run.fail_read = True
    assert "so it was left alone" in refused(lambda: pending.approve(ctx, proposal.id)).friendly
    assert waiting(ctx) == [("schedule-move", "pending")]
    assert agent_of(ctx) is None and run.verbs() == []


def test_mac_a_preview_of_a_move_with_an_unreadable_crontab_raises(ctx_factory):
    ctx = mac(ctx_factory, MacRun("", fail_read=True))
    said = refused(lambda: ScheduleMove().preview(ctx, {}))
    assert "so it was left alone" in said.friendly
    assert VOUCH not in said.fix  # their line was seen when the move was offered


@pytest.mark.parametrize("agent", [True, False], ids=["agent", "no agent"])
def test_mac_the_remove_preview_of_an_unreadable_crontab_says_what_is_known(ctx_factory, agent):
    ctx = mac(ctx_factory, MacRun("", fail_read=True))
    before, after, steps = [UNREADABLE], [], []
    if agent:
        write_agent(ctx.home)
        before = ["macOS updates embeddington every night at 06:00.", UNREADABLE]
        after = ["macOS's scheduler no longer runs the update."]
        steps = ["Unload the launchd agent.", f"Delete {PLIST}."]
    preview = ScheduleRemove().preview(ctx, {})
    assert preview.before == before
    assert preview.after == [
        *after,
        "embeddington remembers that you turned nightly updates off.",
        "An embeddington line in your crontab would still run: look with `crontab -e`.",
    ]
    assert preview.steps == [*steps, "Save that nightly updates are off."]
    assert preview.undo == f"Run `{TURN_ON}`, then approve."


@pytest.mark.parametrize("agent", [True, False], ids=["agent", "no agent"])
def test_mac_an_off_is_saved_though_the_crontab_cant_be_read(ctx_factory, agent):
    run = MacRun(cron_job(ctx_factory), fail_read=True)
    ctx = person(ctx_factory, run)
    if agent:
        write_agent(ctx.home)
    outcome = settings.set_value(ctx, "updates.enabled", "off")
    assert outcome.route is Route.CONFIRM and waiting(ctx) == []
    assert settings.load(ctx)["updates.enabled"] == "off"
    assert pending.get(ctx, outcome.proposal_id).result == f"Nightly updates are off. {MAY_RUN}"
    assert agent_of(ctx) is None and run.writes == []
    assert run.verbs() == (["bootout"] if agent else [])


@pytest.mark.parametrize("to", ["on", "off"])
def test_mac_turning_updates_on_or_off_ends_a_waiting_move(ctx_factory, to):
    ctx = person(ctx_factory, MacRun(cron_job(ctx_factory)))
    move = pending.propose(ctx, "schedule-move", {}, why="")
    settings.set_value(ctx, "updates.enabled", to)
    assert waiting(ctx) == [] and pending.get(ctx, move.id).status == "withdrawn"


def test_mac_the_fix_of_a_failed_load_can_be_run(ctx_factory):
    run = MacRun(OTHERS, bootstrap=[5])
    ctx = person(ctx_factory, run)
    error = refused(lambda: settings.set_value(ctx, "updates.enabled", "on"))
    assert error.fix_command == TURN_ON
    settings.set_value(ctx, "updates.enabled", "on")
    assert launchd.installed_time(ctx.home) == "06:00"
    assert settings.load(ctx)["updates.enabled"] == "on"


def test_mac_an_off_that_cant_write_the_crontab_is_not_saved(ctx_factory):
    run = MacRun(cron_job(ctx_factory), fail_write=True)
    ctx = person(ctx_factory, run)
    refused(lambda: settings.set_value(ctx, "updates.enabled", "off"))
    assert settings.load(ctx).get("updates.enabled") is None


def test_mac_a_move_that_ran_is_applied_though_the_crontab_turns_unreadable(ctx_factory):
    run = MacRun(cron_job(ctx_factory))
    run.on_write = lambda: setattr(run, "fail_read", True)
    ctx = person(ctx_factory, run)
    proposal = pending.propose(ctx, "schedule-move", {}, why="")
    assert pending.approve(ctx, proposal.id).status == "applied"


def test_mac_without_a_login_a_cron_line_isnt_even_proposed_for_a_move(ctx_factory):
    run = MacRun(cron_job(ctx_factory), login=False)
    ctx = person(ctx_factory, run)
    for kind, params in [("schedule-move", {}), ("schedule-install", {"time": "06:00"})]:
        error = refused(lambda: pending.propose(ctx, kind, params, why=""))
        assert (error.fix, error.fix_command) == (LOG_IN, TURN_ON)
    refused(lambda: settings.set_value(ctx, "updates.enabled", "on"))
    assert waiting(ctx) == [] and run.verbs() == []


def test_mac_a_waiting_move_waits_for_a_login(ctx_factory):
    run = MacRun(cron_job(ctx_factory))
    ctx = person(ctx_factory, run)
    proposal = pending.propose(ctx, "schedule-move", {}, why="")
    run.login = False
    refused(lambda: pending.approve(ctx, proposal.id))
    assert waiting(ctx) == [("schedule-move", "pending")] and agent_of(ctx) is None
    run.login = True
    assert pending.approve(ctx, proposal.id).status == "applied"
    assert launchd.installed_time(ctx.home) == "07:30"


def test_mac_the_preview_without_a_login_says_when_it_will_load(ctx_factory):
    run = MacRun(OTHERS, login=False)
    ctx = mac(ctx_factory, run)
    preview = ScheduleInstall().preview(ctx, {"time": "06:00"})
    assert preview.before == [NONE_ON_A_MAC, NOBODY]
    assert preview.steps == [
        f"Write {PLIST}.",
        "macOS loads it the next time you log in on this Mac's desktop.",
    ]


def test_mac_a_login_that_comes_after_the_preview_is_noticed(ctx_factory):
    run = MacRun(OTHERS, login=False)
    ctx = person(ctx_factory, run)
    proposal = pending.propose(ctx, "schedule-install", {"time": "06:00"}, why="")
    run.login = True
    assert pending.prepare_approval(ctx, proposal.id).fingerprint != proposal.fingerprint


# launchd's own errors, with a cron line beside
@pytest.mark.parametrize("lined", [True, False])
def test_mac_a_failed_load_says_when_the_line_still_runs(ctx_factory, lined):
    run = MacRun(cron_job(ctx_factory) if lined else OTHERS, bootstrap=5)
    error = failed(ScheduleInstall(), mac(ctx_factory, run), {"time": "06:00"})
    assert error.friendly.endswith(LINE_THERE) is lined
    assert error.friendly.startswith("`launchctl bootstrap` exited 5")
    assert error.evidence.exit_code == 5 and "Terminal window" in error.fix


@pytest.mark.parametrize("lined", [True, False])
def test_mac_a_failed_set_time_says_when_the_line_still_runs(ctx_factory, lined):
    run = MacRun(cron_job(ctx_factory) if lined else OTHERS, bootstrap=5)
    ctx = mac(ctx_factory, run)
    write_agent(ctx.home)
    error = refused(lambda: settings.set_value(ctx, "updates.time", "07:45"))
    assert error.friendly.endswith(LINE_THERE) is lined
    assert error.evidence.exit_code == 5


@pytest.mark.parametrize(
    "lined, broken, said",
    [
        (True, {}, " The embeddington line in your crontab was removed."),
        (False, {}, ""),
        (
            True,
            {"fail_write": True},
            " Your crontab couldn't be changed either: look with `crontab -e`.",
        ),
        (
            False,
            {"fail_read": True},
            " Your crontab couldn't be changed either: look with `crontab -e`.",
        ),
    ],
    ids=["line removed", "no line", "line stays", "unreadable"],
)
def test_mac_an_agent_that_cant_be_removed_still_loses_the_line(
    ctx_factory, monkeypatch, lined, broken, said
):
    def stuck(*_a, **_k):
        raise SetupError("EMB-62", "Stuck.", "delete it")

    monkeypatch.setattr(launchd, "remove", stuck)
    run = MacRun(cron_job(ctx_factory) if lined else OTHERS, **broken)
    error = failed(ScheduleRemove(), mac(ctx_factory, run), {})
    assert (error.friendly, error.fix) == ("Stuck." + said, "delete it")
    if lined and not broken:
        assert run.tab == OTHERS + "# mine\n"
