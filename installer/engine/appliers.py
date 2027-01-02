"""The preview-first changes the Pending queue can apply once a person approves them.

Importing this module registers each one in `installer.engine.changes.REGISTRY`.
"""

import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple

from installer import cron, docker_case, docker_ladder, docker_probe, path_shim, schedule
from installer.engine import display, paths
from installer.engine.changes import Preview, register
from installer.engine.levels import Level
from installer.errors import NotAsShown, SetupError
from installer.runner import TimeoutExpired


class PathEntry:
    """Put ``~/.local/bin`` on PATH by appending the marked two-line block to a shell profile.

    It takes no params. The shell comes from ``ctx.env["SHELL"]`` and the profile from
    `path_shim.profile_path`, so approving in your own terminal edits the profile your own
    shell reads. The edit is `path_shim.add_profile_block`: a backup, then a true append.
    """

    kind = "path-entry"
    level = Level.PREVIEW_FIRST

    def _profile(self, ctx, params):
        """The profile to edit, after checking params and the shell (EMB-72 otherwise)."""
        if params:
            raise SetupError(
                "EMB-72",
                f"The path-entry change takes no settings, but got: {', '.join(sorted(params))}.",
                "Propose it on its own: embeddington propose path-entry",
                fix_command="embeddington propose path-entry",
            )
        shell = Path(ctx.env.get("SHELL", "")).name
        try:
            return path_shim.profile_path(shell, ctx.home, ctx.platform)
        except ValueError:
            raise SetupError(
                "EMB-72",
                f"Adding embeddington to your PATH isn't available for your shell "
                f"({shell or 'unknown'}): only bash and zsh profiles are edited.",
                f"Add this line to your shell's startup file yourself: {path_shim.PROFILE_EXPORT}",
            ) from None

    def preview(self, ctx, params):
        """Describe the profile edit as it would happen now.

        The before line names the profile and its line count, never its contents: a
        profile can hold secrets, and previews are stored in Pending.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            The Preview.

        Raises:
            SetupError: EMB-72 for params or a shell other than bash or zsh.
        """
        profile = self._profile(ctx, params)
        title = f"Add embeddington to your PATH in {profile}"
        after = [path_shim.PROFILE_MARKER, path_shim.PROFILE_EXPORT]
        try:
            raw = profile.read_bytes()
        except FileNotFoundError:
            return Preview(
                title=title,
                before=[f"{profile} doesn't exist yet."],
                after=after,
                steps=[f"Create {profile} holding the two lines."],
                backup=None,
                undo=f"Delete those two lines from {profile} (it didn't exist before).",
            )
        except OSError:
            before = f"{profile} exists but can't be read."
        else:
            if path_shim.has_profile_block(profile):
                return Preview(
                    title=title,
                    before=[f"{profile} already has the embeddington PATH lines."],
                    after=after,
                    steps=[],
                    backup=None,
                    undo="Nothing to undo: no change is needed.",
                )
            count = len(raw.splitlines())
            plural = "" if count == 1 else "s"
            before = f"{profile} has {count} line{plural} and no embeddington PATH lines."
        backup = str(path_shim.backup_path(profile, ctx.now()))
        return Preview(
            title=title,
            before=[before],
            after=after,
            steps=[
                f"Back up {profile} to {backup}.",
                f"Append the two lines to the end of {profile}.",
            ],
            backup=backup,
            undo=f"Delete those two lines from {profile}, or restore {backup}.",
        )

    def is_done(self, ctx, params):
        """True when ``~/.local/bin`` is already on PATH or the profile has the block.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            Whether there is nothing left to do.

        Raises:
            SetupError: EMB-72 for params, or for an unsupported shell when the directory
                isn't on PATH.
        """
        if params:
            self._profile(ctx, params)  # raises EMB-72
        if path_shim.dir_on_path(path_shim.shim_dir(ctx.home), ctx.env):
            return True
        return path_shim.has_profile_block(self._profile(ctx, params))

    def apply(self, ctx, params):
        """Back up the profile and append the two lines.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            One line naming the profile and the backup.

        Raises:
            SetupError: EMB-82 when the profile couldn't be edited, naming the backup if
                one was made; EMB-72 for params or an unsupported shell.
        """
        profile = self._profile(ctx, params)
        try:
            backup = path_shim.add_profile_block(profile, now=ctx.now())
        except path_shim.ProfileEditError as exc:
            saved = f" Your original is saved as {exc.backup}." if exc.backup else ""
            raise SetupError(
                "EMB-82",
                f"Couldn't add the PATH lines to {profile}: {exc}.{saved}",
                f"Make sure you can write {profile}, then propose the change again, or add "
                f"this line yourself: {path_shim.PROFILE_EXPORT}",
                fix_command="embeddington propose path-entry",
            ) from exc
        saved = f"; the original is saved as {backup}" if backup else ""
        return f"Added the PATH lines to {profile}{saved}. Open a new terminal to use them."


# cron.strip_cron_lines drops every line naming embeddington, a hand-disabled (#) one too;
# stage-1 uninstall shares it, so the behaviour stays and the preview says so (R63).
_NO_BACKUP = (
    "Only embeddington lines change, and commented-out embeddington lines are removed too. "
    "Every other line in your crontab stays as it is, so there is no backup."
)


def _no_params(kind, params):
    raise SetupError(
        "EMB-72",
        f"The {kind} change takes no settings, but got: {', '.join(sorted(params))}.",
        f"Propose it on its own: embeddington propose {kind}",
        fix_command=f"embeddington propose {kind}",
    )


_NO_SCHEDULE_ON_A_MAC = "embeddington has no nightly update on this Mac."
_UNREADABLE = "Your crontab couldn't be read, so an embeddington line may still be in it."
_REMOVE_LINE = "Remove the embeddington line from your crontab."
_PRIVATE_FOLDER = (
    f"This clone is in {paths.MAC_PRIVATE}, so macOS may not let the update read it. "
    "Move the folder first."
)


def _crontab_runs(run):
    """The sentence about the crontab line a preview found."""
    found = schedule.line_time(run)
    where = f"at {found}" if found else "on its own schedule"
    return f"Your crontab has an embeddington line that runs {where}."


@dataclass(frozen=True)
class _Words:
    """How the previews speak of a system's own scheduler.

    Attributes:
        runs: The sentence for one that runs at a time, and for one without one plain time.
        none: The sentence when nothing is scheduled.
        will: What it does from now on.
        drop: The steps that take it away.
        gone: What is so when it is taken away.
        about: `Preview.about`: the scheduler's name, as `schedule.scheduler` gives it.
    """

    runs: tuple[str, str]
    none: str
    will: str
    drop: tuple[str, ...]
    gone: str
    about: str


_MAC = _Words(
    runs=(
        "macOS updates embeddington every night at {time}.",
        "macOS updates embeddington on its own schedule.",
    ),
    none=_NO_SCHEDULE_ON_A_MAC,
    will="macOS updates embeddington every night at {time}, or when the Mac wakes.",
    drop=("Unload the launchd agent.", f"Delete {schedule.AGENT_PATH}."),
    gone="macOS's scheduler no longer runs the update.",
    about="launchd",
)
_WINDOWS = _Words(
    runs=(
        "Windows updates embeddington every night at {time}.",
        "Windows updates embeddington on its own schedule.",
    ),
    none="embeddington has no nightly update on this WSL2.",
    will=(
        "Windows updates embeddington every night at {time}, on Windows' clock, while you are "
        "logged in to Windows. Windows is told to run a missed update as soon as it can, once you "
        "are logged in again."
    ),
    drop=("Delete the embeddington task in Windows' Task Scheduler.",),
    gone="Windows' Task Scheduler no longer runs the update.",
    about="task-scheduler",
)
# The docs once told people on WSL2 to make one.
_OLD_ADVICE = "A task you made in Windows yourself for this can go."
# What Windows says about a task that doesn't run, by `windows_task.Look`'s states.
_NO_TASK_RUNS = {
    "absent": "Windows has no embeddington task.",
    "off": schedule.TASK_OFF,
    "unknown": ("Windows' Task Scheduler gave no answer, so it may have an embeddington task."),
}
_IF_SILENT = (
    "If Windows still gives no answer then, its task stays, and embeddington says how to delete "
    "it yourself."
)


class _Found(NamedTuple):
    """What is scheduled beside or instead of a crontab line, and the line.

    Attributes:
        own: The sentence about the system's own scheduler; None for a Mac without an agent. On
            WSL2 there always is one, and it comes first in a preview.
        line: The sentence about our crontab line, or None.
        state: "there", "absent", or for a task in Windows also "off" and "unknown".
        time: When the system's own scheduler runs the update, or None.
    """

    own: str | None
    line: str | None
    state: str
    time: str | None


def _own(ctx):
    """``(words, task)`` for this system's own scheduler, or ``(None, None)`` with only cron.

    ``task`` is what Windows said (None on a Mac). A preview goes by this one answer: asked again
    after a slow crontab, Windows can have gone.
    """
    if ctx.platform == "darwin":
        return _MAC, None
    if ctx.platform != "wsl2":
        return None, None
    task = schedule.task(ctx.run, env=ctx.env)
    return (None, None) if task.state == "no-windows" else (_WINDOWS, task)


def _found(ctx, words, task):
    """What is scheduled, where there is more than cron; the arguments are `_own`'s."""
    where = ctx.schedule_where
    time = line = None
    if words is _WINDOWS:
        state, time = task.state, task.time
    else:
        state = "there" if schedule.scheduler(ctx.run, **where) == "launchd" else "absent"
        if state == "there":
            time = schedule.installed_time(ctx.run, **where)
    if state == "there":
        own = (words.runs[0] if time else words.runs[1]).format(time=time)
    else:
        own = _NO_TASK_RUNS[state] if words is _WINDOWS else None
    if cron.cron_line_present(ctx.run):
        line = _crontab_runs(ctx.run)
    return _Found(own, line, state, time)


def _by_windows(preview):
    """Whether a preview is about a task in Windows."""
    return preview.about == _WINDOWS.about


def _old_task(ctx):
    """The warning for a WSL2 that can't ask Windows, as a list; empty everywhere else."""
    return [schedule.OLD_TASK] if schedule.windows_not_asked(ctx.run, **ctx.schedule_where) else []


def _unsure(ctx):
    """What couldn't be read, so that what is scheduled isn't known; "" when all is."""
    return schedule.unknown(ctx.run, **ctx.schedule_where)


def _line_unread(ctx):
    """Whether that is so for the crontab, where there is more than cron."""
    return schedule.crontab_unreadable(ctx.run)


def _windows_silent(ctx):
    """Whether Windows gives no answer about its task now."""
    return ctx.platform == "wsl2" and schedule.task(ctx.run, env=ctx.env).state == "unknown"


def _held(ctx, ask):
    """``ask()`` after a change that was made, where no answer in time is no failure."""
    try:
        return ask()
    except TimeoutExpired:
        if ctx.platform != "wsl2":
            raise
        return True


def _own_install_preview(ctx, own, title, time, undo):
    """The preview of turning the system's own schedule on at ``time``, and of dropping a line.

    With a Mac's crontab that can't be read it says what that means, so that a person's yes is
    their word that no line is in it. On WSL2 that stops the change: a crontab there can be read.
    """
    words, task = own
    mac = words is _MAC
    unread = mac and _line_unread(ctx)
    if not unread:
        schedule.check_takeover(ctx.run, platform=ctx.platform)
    found = _found(ctx, words, task)
    how = {"which": ctx.which, "env": ctx.env, "home": ctx.home}
    if mac:
        command = schedule.agent_command(ctx.repo_root, time=time, **how)
    else:
        command = schedule.task_command(ctx.repo_root, **how)
    after = [words.will.format(time=time), f"It runs: {command}"]
    if mac and paths.protected_folder(ctx.repo_root, home=ctx.home, platform=ctx.platform):
        after.append(_PRIVATE_FOLDER)
    before = [said for said in (found.own, found.line) if said]
    if not before and not unread:
        before = [words.none]
    if not found.line and found.state == "there" and found.time == time:
        return Preview(
            title=title,
            before=before,
            after=after,
            steps=[],
            backup=None,
            undo="Nothing to undo: no change is needed.",
            about=words.about,
        )
    if mac:
        steps = [f"Write {schedule.AGENT_PATH}.", "Load it, so that it runs from tonight."]
    else:
        verb = "Replace" if found.state in ("there", "off") else "Create"
        steps = [f"{verb} the embeddington task in Windows' Task Scheduler."]
    # With a line and no login, check_takeover has refused already.
    if mac and not found.line and not schedule.desktop_login(ctx.run):
        before.append("Nobody is logged in on this Mac's desktop.")
        steps[1] = "macOS loads it the next time you log in on this Mac's desktop."
    if unread:
        before.append(schedule.UNREAD_RISK)
        after.append("Say yes only if you know that no such line is there.")
    if found.line:
        steps += [_REMOVE_LINE, _NO_BACKUP]
    return Preview(
        title=title,
        before=before,
        after=after,
        steps=steps,
        backup=None,
        undo=undo,
        about=words.about,
    )


def _turn_on(ctx, time, *, no_line=False, windows=None):
    """Install the schedule at ``time`` and say what a person can expect.

    ``no_line``: they said yes to `schedule.UNREAD_RISK`. ``windows``: what they said yes to, as
    `schedule.install` takes it.
    """
    outcome = schedule.install(
        ctx.run,
        ctx.repo_root,
        time=time,
        which=ctx.which,
        platform=ctx.platform,
        env=ctx.env,
        home=ctx.home,
        no_line=no_line,
        windows=windows,
    )
    message = f"Nightly updates are on, at {time}."
    if outcome == "installed-cron-down":
        message += " No cron daemon was detected, so the job won't run until cron is running."
    elif outcome == "installed-next-login":
        message += f" {schedule.NEXT_LOGIN}"
    return message


class ScheduleInstall:
    """Turn on the nightly update: a launchd agent on a Mac, on WSL2 a task in Windows' Task
    Scheduler, else a line in your crontab.

    Params: ``{"time": "HH:MM"}``, a 24-hour time. Only embeddington's own agent, task and line
    are added, replaced or removed; all others are never touched.
    """

    kind = "schedule-install"
    level = Level.PREVIEW_FIRST
    one_waiting = True  # there is one line, so a proposal for another time replaces this one
    setting = ("updates.enabled", "on")
    ends = ("schedule-move",)  # on or off is the newer choice; the offer to move is moot

    def _time(self, params):
        """The validated ``"HH:MM"`` in params, after checking nothing else was passed."""
        extra = sorted(set(params) - {"time"})
        try:
            if extra or "time" not in params:
                raise ValueError("needs exactly one setting, time")
            return cron.normalize_time(params["time"])
        except ValueError as exc:
            raise SetupError(
                "EMB-72",
                f"The schedule-install change needs a time like 06:00 and nothing else ({exc}).",
                "Propose it with a time: embeddington settings set updates.enabled on",
                fix_command="embeddington settings set updates.enabled on",
            ) from None

    def preview(self, ctx, params):
        """Describe the change as it would happen now.

        Args:
            ctx: The EngineContext.
            params: ``{"time": "HH:MM"}``.

        Returns:
            The Preview. Its before lines name the installed time, never other crontab lines.

        Raises:
            SetupError: EMB-72 for params other than a valid time; EMB-62 on a Mac or WSL2
                whose schedule can't be changed from here.
        """
        time = self._time(params)
        title = f"Update embeddington every night at {time}"
        undo = "Run `embeddington settings set updates.enabled off`, then approve."
        if (own := _own(ctx))[0]:
            return _own_install_preview(ctx, own, title, time, undo)
        line = cron.cron_line(ctx.repo_root, which=ctx.which, time=time, env=ctx.env, home=ctx.home)
        if not cron.cron_line_present(ctx.run):
            before = "There is no embeddington line in your crontab."
            steps = ["Read your crontab.", "Add the embeddington line.", _NO_BACKUP]
        elif cron.installed_time(ctx.run) == time:
            return Preview(
                title=title,
                before=[
                    f"Your crontab already runs embeddington every night at {time}.",
                    *_old_task(ctx),
                ],
                after=[line],
                steps=[],
                backup=None,
                undo="Nothing to undo: no change is needed.",
            )
        else:
            before = _crontab_runs(ctx.run)
            steps = [
                "Read your crontab.",
                "Replace the embeddington line with this one.",
                _NO_BACKUP,
            ]
        return Preview(
            title=title,
            before=[before, *_old_task(ctx)],
            after=[line],
            steps=steps,
            backup=None,
            undo=undo,
        )

    def is_done(self, ctx, params):
        """True when the schedule already runs at that time, and no old crontab line beside it.

        A crontab that can't be read counts as without one: see `schedule.refresh`.

        Args:
            ctx: The EngineContext.
            params: ``{"time": "HH:MM"}``.

        Returns:
            Whether there is nothing left to do.

        Raises:
            SetupError: EMB-72 for bad params.
        """
        time, where = self._time(params), ctx.schedule_where
        return (
            schedule.present(ctx.run, **where)
            and schedule.installed_time(ctx.run, **where) == time
            and not schedule.on_old_cron(ctx.run, **where)
        )

    def took(self, ctx, params):
        """`is_done` for after `apply`, where a Windows that says nothing is no failure.

        Args:
            ctx: The EngineContext.
            params: ``{"time": "HH:MM"}``.

        Returns:
            Whether the schedule is as it should be, or isn't known after a change that Windows
            had confirmed.
        """
        return _held(ctx, lambda: self.is_done(ctx, params) or _windows_silent(ctx))

    def apply(self, ctx, params):
        """Write the schedule.

        Args:
            ctx: The EngineContext.
            params: ``{"time": "HH:MM"}``.

        Returns:
            One line saying the updates are on, with a note when they can't start yet.

        Raises:
            SetupError: EMB-62 when the schedule couldn't be changed; EMB-72 for bad params.
        """
        return _turn_on(ctx, self._time(params))

    def apply_seen(self, ctx, params, preview):
        """`apply` on a person's yes to ``preview``, and nothing else than it showed.

        On WSL2 that is either a task in Windows or a crontab line. Only a yes to
        `schedule.UNREAD_RISK` is their word that no line is in a crontab that can't be read: it
        can also have turned unreadable since the preview.

        Args:
            ctx: The EngineContext.
            params: ``{"time": "HH:MM"}``.
            preview: The Preview they approved.

        Returns:
            As `apply`.

        Raises:
            SetupError: As `apply`.
        """
        asked = schedule.UNREAD_RISK in preview.before
        return _turn_on(ctx, self._time(params), no_line=asked, windows=_by_windows(preview))


class ScheduleRemove:
    """Turn off the nightly update: a Mac's agent, the task in Windows, the line in your crontab.

    It takes no params. Other crontab lines, agents and tasks are never touched.
    """

    kind = "schedule-remove"
    level = Level.PREVIEW_FIRST
    setting = ("updates.enabled", "off")
    ends = ("schedule-move",)  # see ScheduleInstall.ends

    def preview(self, ctx, params):
        """Describe the change as it would happen now.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            The Preview.

        Raises:
            SetupError: EMB-72 for params.
        """
        if params:
            _no_params(self.kind, params)
        title = "Stop updating embeddington every night"
        undo = "Run `embeddington settings set updates.enabled on`, then approve."
        words, task = _own(ctx)
        if words:
            return self._own_preview(ctx, words, task, title, undo)
        if not cron.cron_line_present(ctx.run):
            return Preview(
                title=title,
                before=["There is no embeddington line in your crontab.", *_old_task(ctx)],
                after=["There is no embeddington line in your crontab."],
                steps=[],
                backup=None,
                undo="Nothing to undo: no change is needed.",
            )
        return Preview(
            title=title,
            before=[_crontab_runs(ctx.run), *_old_task(ctx)],
            after=["There is no embeddington line in your crontab."],
            steps=["Read your crontab.", "Remove the embeddington line.", _NO_BACKUP],
            backup=None,
            undo=undo,
        )

    def _own_preview(self, ctx, words, task, title, undo):
        found = _found(ctx, words, task)
        own, line = found.own, found.line
        there = found.state != "absent"
        steps = list(words.drop) if there else []
        silent = [_IF_SILENT] if found.state == "unknown" else []
        if _line_unread(ctx):
            gone = silent or ([words.gone] if there else [])
            return Preview(
                title=title,
                before=[own, _UNREADABLE] if own else [_UNREADABLE],
                after=[
                    *gone,
                    "embeddington remembers that you turned nightly updates off.",
                    "An embeddington line in your crontab would still run: look with `crontab -e`.",
                ],
                steps=[*steps, "Save that nightly updates are off."],
                backup=None,
                undo=undo,
                about=words.about,
            )
        if line:
            steps += [_REMOVE_LINE, _NO_BACKUP]
        return Preview(
            title=title,
            before=[said for said in (own, line) if said] or [words.none],
            after=silent or [words.none],
            steps=steps,
            backup=None,
            undo=undo if steps else "Nothing to undo: no change is needed.",
            about=words.about,
        )

    def is_done(self, ctx, params):
        """True when nothing is scheduled.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            Whether there is nothing left to do.

        Raises:
            SetupError: EMB-72 for params.
        """
        if params:
            _no_params(self.kind, params)
        return not _unsure(ctx) and self.took(ctx, params)

    def took(self, ctx, params):
        """`is_done` for after `apply`: what can't be read counts as without a schedule.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            Whether nothing is known to be scheduled.
        """
        return _held(ctx, lambda: not schedule.present(ctx.run, **ctx.schedule_where))

    def apply(self, ctx, params):
        """Remove the schedule.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            One line saying the updates are off, and that a line in the crontab may still run
            when that can't be read.

        Raises:
            SetupError: EMB-62 when the schedule couldn't be changed; EMB-72 for params.
        """
        return self._turn_off(ctx, params)

    def apply_seen(self, ctx, params, preview):
        """`apply` on a person's yes to ``preview``, and nothing else than it showed.

        Args:
            ctx: The EngineContext.
            params: Must be empty.
            preview: The Preview they approved.

        Returns:
            As `apply`.

        Raises:
            SetupError: As `apply`; `NotAsShown` when Windows can or can't be asked now, other
                than when the preview was made.
        """
        return self._turn_off(ctx, params, _by_windows(preview))

    def _turn_off(self, ctx, params, windows=None):
        if params:
            _no_params(self.kind, params)
        outcome = schedule.turn_off(ctx.run, **ctx.schedule_where, windows=windows)
        off = "Nightly updates are off."
        return f"{off} {schedule.LINE_MAY_RUN}" if outcome == "unread" else off


class ScheduleMove:
    """Move the nightly update from your crontab to the system's own scheduler.

    That is launchd on a Mac, and Windows' Task Scheduler on WSL2.

    It takes no params and keeps the time of the crontab line. It has no ``setting``: the
    nightly update is on before and after, and a no leaves it on.
    """

    kind = "schedule-move"
    level = Level.PREVIEW_FIRST

    def _check(self, ctx, params):
        """`_own` of a system that a line can move to."""
        if params:
            _no_params(self.kind, params)
        own = _own(ctx)
        if ctx.platform == "wsl2":
            if own[0] is None:
                raise SetupError(
                    "EMB-62",
                    "No Windows program can be started from here, so the nightly update can't move "
                    "to Windows' Task Scheduler. Nothing was changed.",
                    "Nothing to do here: your crontab goes on running it.",
                )
        elif ctx.platform != "darwin":
            raise SetupError(
                "EMB-72",
                "The schedule-move change is only for a Mac: elsewhere cron runs the nightly "
                "update.",
                "Nothing to do here.",
            )
        return own

    def _time(self, ctx):
        return schedule.line_time(ctx.run) or cron.DEFAULT_TIME

    def preview(self, ctx, params):
        """Describe the move as it would happen now.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            The Preview.

        Raises:
            SetupError: EMB-72 for params, or outside a Mac and WSL2; EMB-62 when the crontab
                can't be read, a Mac's has the line while nobody is logged in on the desktop, or
                no Windows program can be started.
        """
        own = self._check(ctx, params)
        mac = ctx.platform == "darwin"
        title = f"Let {'macOS' if mac else 'Windows'} run the nightly update"
        if not schedule.check_takeover(ctx.run, platform=ctx.platform):
            nothing = ["There is no embeddington line in your crontab."]
            return Preview(
                title=title,
                before=nothing,
                after=nothing,
                steps=[],
                backup=None,
                undo="Nothing to undo: no change is needed.",
                about=own[0].about,
            )
        undo = (
            "Run `embeddington settings set updates.enabled off`, then approve, to stop the "
            "nightly update."
        )
        preview = _own_install_preview(ctx, own, title, self._time(ctx), undo)
        return preview if mac else replace(preview, after=[*preview.after, _OLD_ADVICE])

    def is_done(self, ctx, params):
        """True when no embeddington line is in the crontab, whatever Windows says.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            Whether there is nothing left to move.

        Raises:
            SetupError: EMB-72 for params, or outside a Mac and WSL2; EMB-62 when no Windows
                program can be started.
        """
        self._check(ctx, params)
        return not _line_unread(ctx) and self.took(ctx, params)

    def took(self, ctx, params):
        """`is_done` for after `apply`: a crontab that can't be read counts as without a line.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            Whether the line is gone.
        """
        return _held(ctx, lambda: not schedule.on_old_cron(ctx.run, **ctx.schedule_where))

    def apply(self, ctx, params):
        """Set up the agent or the task, then take the line out of the crontab.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            One line saying the updates are on.

        Raises:
            SetupError: EMB-62 when the schedule couldn't be changed; EMB-72 for params, or
                outside a Mac and WSL2.
        """
        self._check(ctx, params)
        return _turn_on(ctx, self._time(ctx))

    def apply_seen(self, ctx, params, preview):
        """`apply` on a person's yes to ``preview``, and nothing else than it showed.

        Args:
            ctx: The EngineContext.
            params: Must be empty.
            preview: The Preview they approved.

        Returns:
            As `apply`.

        Raises:
            SetupError: As `apply`.
        """
        if params:
            _no_params(self.kind, params)
        if ctx.platform == "wsl2" and not preview.steps:  # nobody was shown a new task
            return "There is no embeddington line in your crontab, so nothing was moved."
        return _turn_on(ctx, self._time(ctx), windows=_by_windows(preview))


_QUIT_DESKTOP = "Quit Claude Desktop first, also its icon next to the clock."
_OPEN_DESKTOP = "Open Claude Desktop again. If it was still open, quit it completely first."


class DesktopConfig:
    """Add embeddington's own entry (``embeddington-local``) to Claude Desktop's config file.

    It takes no params, and is for a Mac and for Claude Desktop on Windows around a WSL2, which
    can have two files. Only that one key is added or replaced; every other entry keeps its
    value, and other entries are named by key and never shown, because their settings can hold
    passwords. The file is backed up first. Desktop is never restarted: the person quits and
    reopens it.
    """

    kind = "desktop-config"
    level = Level.PREVIEW_FIRST

    def _plan(self, ctx, params):
        """(config path, MergePlan) for a Mac, or EMB-72 when it doesn't fit."""
        from installer import desktop

        if params:
            _no_params(self.kind, params)
        info = desktop.detect_desktop(platform=ctx.platform, home=ctx.home)
        if not (info.supported and info.installed):
            # A Mac without Claude Desktop needn't hear about Windows.
            mac = ctx.platform == "darwin"
            where = "" if mac else ", and on Windows from inside WSL2"
            there = "" if mac else ", or in WSL2 on a PC with it"
            raise SetupError(
                "EMB-72",
                "Claude Desktop isn't on this machine: wiring it in is only offered for "
                f"Claude Desktop on a Mac{where}.",
                f"Nothing to do here. On a Mac with Claude Desktop{there}, run: "
                "embeddington propose desktop-config",
            )
        entry = desktop.desktop_entry(ctx.repo_root, home=ctx.home)
        plan = desktop._plan_for(info.config_path, entry, ctx.repo_root)
        if not plan.ok:
            raise SetupError(
                "EMB-72",
                f"Claude Desktop's config {info.config_path} {plan.reason}, so it was not touched.",
                f"Fix or move {info.config_path}, then propose the change again.",
                fix_command="embeddington propose desktop-config",
            )
        return info.config_path, plan

    @staticmethod
    def _names(plan_text):
        """The mcpServers key names in a config's text, in file order. Never values."""
        from installer import desktop

        try:
            servers = desktop._load(plan_text).get("mcpServers", {})
        except (ValueError, AttributeError):
            return []
        return list(servers) if isinstance(servers, dict) else []

    def preview(self, ctx, params):
        """Describe the config edit as it would happen now.

        Before and after list the ``mcpServers`` key names only; no entry's settings of
        another server ever appear.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            The Preview.

        Raises:
            SetupError: EMB-72 for params, where there is no Claude Desktop or Windows doesn't
                answer, or a config that can't be merged.
        """
        from installer import desktop

        if ctx.platform == "wsl2":
            return self._windows_preview(ctx, *self._in_windows(ctx, params))
        path, plan = self._plan(ctx, params)
        title = "Add embeddington to Claude Desktop"
        before_names = self._names(plan.before)
        after_names = self._names(plan.after) if plan.after != plan.before else before_names
        listed = ", ".join(before_names) or "none"
        entry = desktop.desktop_entry(ctx.repo_root, home=ctx.home)
        if plan.after == plan.before:
            return Preview(
                title=title,
                before=[f"mcpServers in {path} already has {desktop.DESKTOP_KEY} ({listed})."],
                after=[f"mcpServers: {listed}"],
                steps=[],
                backup=None,
                undo="Nothing to undo: no change is needed.",
            )
        runs = f"{entry['command']} {' '.join(entry['args'])}"
        backup = str(desktop._backup_path(path, ctx.now()))
        undo = f"Restore the backup: copy {backup} back over {path}."
        if plan.replaces is not None:
            return Preview(
                title="Point Claude Desktop at this embeddington",
                before=[
                    f"mcpServers in {path}: {listed}.",
                    f"{desktop.DESKTOP_KEY} is set to run the embeddington in {plan.replaces}.",
                ],
                after=[
                    f"mcpServers: {', '.join(after_names)}",
                    f"{desktop.DESKTOP_KEY} runs this embeddington: {runs}",
                ],
                steps=[
                    f"Back up {path.name} to {backup}.",
                    f"Point the {desktop.DESKTOP_KEY} entry at this embeddington; every other "
                    "entry keeps its value.",
                ],
                backup=backup,
                undo=undo,
            )
        after = [
            f"mcpServers: {', '.join(after_names)}",
            f"{desktop.DESKTOP_KEY} runs: {runs}",
        ]
        before = [f"mcpServers in {path}: {listed}. Their settings stay as they are."]
        # Whether the file exists, not whether it is blank: an existing blank file is
        # backed up by the apply (desktop.apply_config_merge), so the preview says so.
        if not path.exists():
            return Preview(
                title=title,
                before=[f"{path} doesn't exist yet."],
                after=after,
                steps=[f"Create {path} with the {desktop.DESKTOP_KEY} entry."],
                backup=None,
                undo=f"Delete {path} (it didn't exist before).",
            )
        return Preview(
            title=title,
            before=before,
            after=after,
            steps=[
                f"Back up {path.name} to {backup}.",
                f"Add the {desktop.DESKTOP_KEY} entry; every other entry keeps its value.",
            ],
            backup=backup,
            undo=undo,
        )

    def is_done(self, ctx, params):
        """True when Desktop's config already has an ``embeddington-local`` entry of ours.

        One that runs another folder's server isn't, so that it can be pointed here. In Windows
        the entry has to be right in every file. A folder that isn't looked into doesn't count
        there, because nothing can be done about it: `left_out` names it.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            Whether there is nothing left to do.

        Raises:
            SetupError: As `preview`.
        """
        from installer import desktop

        if ctx.platform == "wsl2":
            files, _unseen = self._in_windows(ctx, params)
            return all(file.entry.right for file in files)
        path, _plan = self._plan(ctx, params)
        return desktop.config_has_our_entry(path, ctx.repo_root)

    def left_out(self, ctx, params):
        """Claude Desktop's folders in Windows that weren't looked into, and what to do there.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            Whole sentences, none when everything was looked at.
        """
        if ctx.platform != "wsl2":
            return []
        seen, configs = self._windows_configs(ctx)
        unseen = [f"{config.entry.says}." for config in configs if not config.plan]
        if unseen and seen.facts:
            unseen.append(f"If Claude Desktop keeps its settings there, {self._by_hand(ctx, seen)}")
        return unseen

    def took(self, ctx, params):
        """`is_done` for after `apply`, where a Windows that says nothing is no failure.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            Whether the entry is there, or can't be read after a change that was made.

        Raises:
            SetupError: On a Mac, as `preview`.
        """
        if ctx.platform != "wsl2":
            return self.is_done(ctx, params)
        from installer import windows_claude

        entries = (file.entry for file in self._windows_configs(ctx)[1])
        return all(entry.right or entry.whose == windows_claude.UNREADABLE for entry in entries)

    def apply(self, ctx, params):
        """Back up the config and add our entry, or point it here. Desktop is not restarted.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            One line naming the backup and telling the person to reopen Desktop.

        Raises:
            SetupError: EMB-82 when the write failed, naming the backup if one exists;
                EMB-72 as for `preview`.
        """
        from installer import desktop

        if ctx.platform == "wsl2":
            return self._windows_apply(ctx, params)
        path, plan = self._plan(ctx, params)
        backup = desktop._backup_path(path, ctx.now()) if path.exists() else None
        failed, done = f"add embeddington to {path}", f"Added {desktop.DESKTOP_KEY} to {path}"
        if plan.replaces is not None:
            failed = f"point {path} at this embeddington"
            done = f"{desktop.DESKTOP_KEY} in {path} now runs this embeddington"
        try:
            made = desktop.apply_config_merge(path, plan, now=ctx.now())
        except (OSError, ValueError) as exc:
            saved = f" Your original is saved as {backup}." if backup and backup.exists() else ""
            raise SetupError(
                "EMB-82",
                f"Couldn't {failed}: {exc.__class__.__name__}.{saved}",
                f"Make sure you can write {path}, then propose the change again.",
                fix_command="embeddington propose desktop-config",
            ) from exc
        saved = f"; the original is saved as {made}" if made else ""
        return f"{done}{saved}. Quit and reopen Claude Desktop to load it."

    def apply_seen(self, ctx, params, preview):
        """`apply` on a person's yes to ``preview``.

        Args:
            ctx: The EngineContext.
            params: Must be empty.
            preview: The Preview they approved.

        Returns:
            As `apply`.

        Raises:
            SetupError: As `apply`; `NotAsShown` when a file in Windows isn't as the preview
                says any more.
        """
        if ctx.platform == "wsl2":
            return self._windows_apply(ctx, params, preview)
        return self.apply(ctx, params)

    def _windows_configs(self, ctx):
        """What a look at Windows came to, and Claude Desktop's configs there."""
        from installer import windows_claude, windows_side

        seen = windows_side.look(ctx.run, platform=ctx.platform, env=ctx.env, sleep=ctx.sleep)
        where = {"env": ctx.env, "home": ctx.home}
        return seen, windows_claude.desktop_configs(ctx.run, seen, ctx.repo_root, **where)

    def _by_hand(self, ctx, seen):
        """How a person adds the entry to a file in Windows, as the end of a sentence."""
        from installer import desktop, windows_claude

        where = {"env": ctx.env, "home": ctx.home}
        entry = windows_claude.desktop_entry(ctx.repo_root, seen.place, **where)
        return (
            "add this to mcpServers in its claude_desktop_config.json yourself: "
            f'"{desktop.DESKTOP_KEY}": {json.dumps(entry)}'
        )

    def _in_windows(self, ctx, params):
        """(files that can be changed, what wasn't looked into) in Windows, or EMB-72."""
        from installer import windows_claude

        if params:
            _no_params(self.kind, params)
        seen, configs = self._windows_configs(ctx)
        files = [config for config in configs if config.plan]
        unseen = [config.entry.says for config in configs if not config.plan]
        again = f"embeddington propose {self.kind}"
        broken = next((file for file in files if not file.plan.ok), None)
        if broken:
            fix = f"Fix or move {broken.path}, then propose the change again."
            if not broken.reached:  # it may be healthy
                readable = "its drive has to be mounted here"
                if not windows_claude.is_hidden(broken.path):
                    readable = (
                        "quit Claude Desktop and whatever else has the file open, and check that "
                        "you are allowed to read it"
                    )
                fix = (
                    "Leave the file where it is, and make sure that Linux can read it: "
                    f"{readable}. Then propose the change again. Or open Claude Desktop's "
                    f"settings in Windows and {self._by_hand(ctx, seen)}"
                )
            raise SetupError(
                "EMB-72",
                f"Claude Desktop's config {broken.entry.says}, so nothing was changed.",
                fix,
                fix_command=again,
            )
        if files:
            return files, unseen
        if not unseen:
            raise SetupError(
                "EMB-72",
                "Claude Desktop isn't installed in Windows.",
                f"Install it there and open it once, then run: {again}",
            )
        fix = f"Once that works, run: {again}"
        if seen.facts:
            fix = f"If Claude Desktop is installed, {self._by_hand(ctx, seen)}"
        raise SetupError("EMB-72", f"I couldn't look for Claude Desktop: {'; '.join(unseen)}.", fix)

    def _windows_preview(self, ctx, files, unseen):
        """The Preview for Claude Desktop's files in Windows."""
        from installer import desktop

        key, todo = desktop.DESKTOP_KEY, [file for file in files if not file.entry.right]
        before, after, steps, backups, undo, old = [], [], [], [], [], []
        for file in files:
            path, plan, entry = file.path, file.plan, file.entry
            names = ", ".join(self._names(plan.before)) or "none"
            old.append(desktop._load(plan.before).get("mcpServers", {}).get(key))
            if entry.right:
                before.append(f"mcpServers in {path} already has {key} ({names}).")
                after.append(f"mcpServers in {path}: {names}")
                continue
            after.append(f"mcpServers in {path}: {', '.join(self._names(plan.after))}")
            # As on a Mac: a blank file is one that is backed up.
            if not path.exists():
                before.append(f"{path} doesn't exist yet.")
                steps.append(f"Create {path} with the {key} entry.")
                undo.append(f"Delete {path} (it didn't exist before).")
                continue
            before.append(f"mcpServers in {path}: {names}.")
            verb = self._verb(entry)
            if verb == "Replace":
                before.append(f"{key} there isn't this embeddington's. It runs: {entry.says}.")
            elif verb == "Update":
                before.append(f"{key} there is out of date. It runs: {entry.says}.")
            backup = str(desktop._backup_path(path, ctx.now()))
            backups.append(backup)
            steps += [
                f"Back up {path} to {backup}.",
                f"{verb} the {key} entry in {path}; every other entry keeps its value.",
            ]
            undo.append(f"Restore the backup: copy {backup} back over {path}.")
        before += [f"{says}." for says in unseen]
        title = "Add embeddington to Claude Desktop on Windows"
        if any(file.plan.replaces is not None for file in todo):
            title = "Point Claude Desktop on Windows at this embeddington"
        if todo:
            entry = json.loads(todo[0].plan.after)["mcpServers"][key]
            after.append(f"{key} runs: {' '.join([entry['command'], *entry['args']])}")
            steps = [_QUIT_DESKTOP, *steps, _OPEN_DESKTOP]
        return Preview(
            title=title,
            before=before,
            after=after,
            steps=steps,
            backup=" and ".join(backups) or None,
            undo=" ".join(undo) or "Nothing to undo: no change is needed.",
            depends=hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest(),
        )

    @staticmethod
    def _verb(entry):
        """What is done to an `Entry` that isn't right."""
        from installer import windows_claude

        verbs = {windows_claude.OTHER: "Replace", windows_claude.OURS: "Update"}
        return verbs.get(entry.whose, "Add")

    def _windows_apply(self, ctx, params, approved=None):
        """Write every file in Windows that isn't right, and only what ``approved`` showed."""
        from installer import desktop, windows_claude

        files, unseen = self._in_windows(ctx, params)
        # These very plans are written, so what came since can't be replaced unseen.
        now = self._windows_preview(ctx, files, unseen)
        if approved and (now.before, now.depends) != (approved.before, approved.depends):
            raise NotAsShown(
                "Claude Desktop's config changed while you were looking at it. Nothing was changed."
            )
        changes = [
            (
                file.path,
                file.plan,
                f"{self._verb(file.entry).lower()} the {desktop.DESKTOP_KEY} entry in",
            )
            for file in files
            if not file.entry.right
        ]
        again = f"embeddington propose {self.kind}"
        made = windows_claude.write_desktop(changes, now=ctx.now(), again=again)
        said = [
            f"{desktop.DESKTOP_KEY} in {path} now runs this embeddington"
            + (f"; the original is saved as {backup}." if backup else ".")
            for (path, *_), backup in zip(changes, made, strict=True)
        ]
        return " ".join([*said, *(f"{says}." for says in unseen), _OPEN_DESKTOP])


_CAP_PATTERN = r"\d+[MG]"


class MemoryCap:
    """Change the graph database's memory limit in ``consumer/.env`` and recreate the container.

    Params: ``{"value": "4G"}``. Only the ``ARANGO_MEMORY_CAP`` line is changed; no other
    ``.env`` value is read into a preview.
    """

    kind = "memory-cap"
    level = Level.PREVIEW_FIRST

    def _value(self, params):
        """The validated cap in params, after checking nothing else was passed."""
        import re

        value = params.get("value")
        if set(params) != {"value"} or not re.fullmatch(_CAP_PATTERN, str(value)):
            raise SetupError(
                "EMB-72",
                "The memory-cap change needs a size like 4G and nothing else.",
                "Propose it with a size: embeddington settings set stack.arango_memory_cap 4G",
                fix_command="embeddington settings set stack.arango_memory_cap 4G",
            )
        return str(value)

    @staticmethod
    def _env(ctx):
        return Path(ctx.repo_root) / "consumer" / ".env"

    def preview(self, ctx, params):
        """Describe the change: the current cap, the new one, and the recreate step.

        Args:
            ctx: The EngineContext.
            params: ``{"value": "4G"}``.

        Returns:
            The Preview. It names no other ``.env`` value.

        Raises:
            SetupError: EMB-72 for params other than a valid size.
        """
        from consumer import env_file

        value = self._value(params)
        old = env_file.read_key(self._env(ctx), "ARANGO_MEMORY_CAP")
        title = f"Set the graph database memory limit to {value}"
        if old == value:
            return Preview(
                title=title,
                before=[f"ARANGO_MEMORY_CAP is {value}."],
                after=[f"ARANGO_MEMORY_CAP is {value}."],
                steps=[],
                backup=None,
                undo="Nothing to undo: no change is needed.",
            )
        if old:
            before = f"ARANGO_MEMORY_CAP is {old}."
            undo = (
                f"Set ARANGO_MEMORY_CAP back to {old} in consumer/.env "
                f"(embeddington settings set stack.arango_memory_cap {old}), then approve."
            )
        else:
            before = "ARANGO_MEMORY_CAP isn't set."
            undo = (
                "Remove the ARANGO_MEMORY_CAP line from consumer/.env, then run "
                "docker compose up -d in consumer/."
            )
        return Preview(
            title=title,
            before=[before],
            after=[f"ARANGO_MEMORY_CAP is {value}."],
            steps=[
                f"Set ARANGO_MEMORY_CAP={value} in consumer/.env (no backup: only that one "
                "line changes, and the undo names the old value).",
                "Run docker compose up -d in consumer/ to recreate the arango container.",
            ],
            backup=None,
            undo=undo,
        )

    def is_done(self, ctx, params):
        """True when ``ARANGO_MEMORY_CAP`` already holds the requested value.

        Args:
            ctx: The EngineContext.
            params: ``{"value": "4G"}``.

        Returns:
            Whether there is nothing left to do.

        Raises:
            SetupError: EMB-72 for bad params.
        """
        from consumer import env_file

        value = self._value(params)
        return env_file.read_key(self._env(ctx), "ARANGO_MEMORY_CAP") == value

    def apply(self, ctx, params):
        """Set the key, then recreate the containers with ``docker compose up -d``.

        Args:
            ctx: The EngineContext.
            params: ``{"value": "4G"}``.

        Returns:
            One line naming the old and new values.

        Raises:
            SetupError: EMB-82 when the key couldn't be written; EMB-31 (re-raised with a
                note that the key is already changed, and its old value) when compose fails.
        """
        from consumer import env_file
        from installer import stack

        value = self._value(params)
        env = self._env(ctx)
        old = env_file.read_key(env, "ARANGO_MEMORY_CAP")
        try:
            env_file.set_key(env, "ARANGO_MEMORY_CAP", value)
        except (OSError, UnicodeDecodeError) as exc:
            raise SetupError(
                "EMB-82",
                f"Couldn't write ARANGO_MEMORY_CAP in {env}: {exc.__class__.__name__}. "
                "Nothing was changed.",
                f"Make sure you can write {env}, then propose the change again.",
                fix_command=f"embeddington settings set stack.arango_memory_cap {value}",
            ) from exc
        was = f"it was {old}" if old else "it wasn't set before"
        try:
            new_key = stack.compose_up(ctx.run, env.parent)
        except SetupError as exc:
            raise SetupError(
                exc.code,
                f"{exc.friendly} ARANGO_MEMORY_CAP in consumer/.env is already changed to "
                f"{value} ({was}).",
                f"{exc.fix} To undo the change, put ARANGO_MEMORY_CAP back to "
                f"{old or 'its old (unset) state'} in consumer/.env.",
                fix_command=exc.fix_command,
                evidence=exc.evidence,
            ) from exc
        return _with_key_note(
            f"Set ARANGO_MEMORY_CAP to {value} ({was}) and recreated the containers.",
            new_key,
            env.parent,
        )


def _with_key_note(said, new_key, folder):
    """``said``, and when starting the containers in ``folder`` made Qdrant a key, that too."""
    from installer import stack

    if not new_key:
        return said
    stack.key_note_told(folder)
    return f"{said} {stack.KEY_NOTE}"


class NetworkAccess:
    """Choose who can connect to the stores: only this computer, or others on the network too.

    Params: ``{"value": "on"}`` lets other computers connect, ``{"value": "off"}`` doesn't. It
    sets one line in ``consumer/.env`` and recreates the containers; the data stays as it is.
    """

    kind = "network-access"
    level = Level.PREVIEW_FIRST
    one_waiting = True

    _CLOSED = "Only this computer can connect to embeddington's databases."
    _OPEN = "Other computers on your network can connect to embeddington's databases too."
    _RISK = (
        "Qdrant and ArangoDB ask for their key and password; the search model (port 8100) has "
        "no login. What goes over the network is not encrypted, the key and the password "
        "included, so do this only on a network you trust."
    )
    _HAND_OVER = (
        "The other computer needs two lines of consumer/.env: QDRANT__SERVICE__API_KEY (there "
        "it is called QDRANT_API_KEY) and ARANGO_ROOT_PASSWORD (there, ARANGO_PASSWORD)."
    )

    def _value(self, params):
        """``"on"`` or ``"off"`` from params, after checking nothing else was passed."""
        from installer import network_access

        value = params.get("value")
        if set(params) != {"value"} or value not in network_access.ADDRESSES:
            raise SetupError(
                "EMB-72",
                "The network-access change needs on or off and nothing else.",
                f"Propose it with one of them: {network_access.SET_COMMAND} on",
                fix_command=f"{network_access.SET_COMMAND} on",
            )
        return value

    def setting(self, params):
        """The setting an approved change saves: ``(key, value)``."""
        from installer import network_access

        return network_access.SETTING, self._value(params)

    @staticmethod
    def _now(ctx):
        """``(what .env says, whether the running containers are open or None)``."""
        from installer import network_access

        consumer = Path(ctx.repo_root) / "consumer"
        said = network_access.setting(consumer / ".env") or "off"
        return said, network_access.open_to_network(ctx.run, consumer)

    def preview(self, ctx, params):
        """Describe who can connect now, who could afterwards, and what that exposes.

        Args:
            ctx: The EngineContext.
            params: ``{"value": "on"}`` or ``{"value": "off"}``.

        Returns:
            The Preview; with nothing to do its ``steps`` is empty.

        Raises:
            SetupError: EMB-72 for other params.
        """
        from installer import network_access

        value = self._value(params)
        said, is_open = self._now(ctx)
        open_now = is_open if is_open is not None else said == "on"
        title = (
            "Let other computers connect to embeddington's databases"
            if value == "on"
            else "Let only this computer connect to embeddington's databases"
        )
        after = [self._OPEN, self._RISK, self._HAND_OVER] if value == "on" else [self._CLOSED]
        before = [self._OPEN if open_now else self._CLOSED]
        if is_open is None:
            before.append("That is the setting: the containers aren't running or didn't say.")
        if self.is_done(ctx, params):
            return Preview(title, before, after, [], None, "Nothing to undo: no change is needed.")
        address = network_access.ADDRESSES[value]
        other = "off" if value == "on" else "on"
        return Preview(
            title=title,
            before=before,
            after=after,
            steps=[
                f"Set {network_access.BIND_KEY}={address} in consumer/.env (no backup: only "
                "that one line changes).",
                "Run docker compose up -d in consumer/ to recreate the containers. The data "
                "stays; the databases are away for a few seconds.",
            ],
            backup=None,
            undo=f"Run {network_access.SET_COMMAND} {other}, then approve.",
        )

    def is_done(self, ctx, params):
        """True when ``.env`` says so and the running containers don't disagree.

        "off" also needs them to show it: containers that aren't running may come back with
        the open ports they were made with.

        Args:
            ctx: The EngineContext.
            params: ``{"value": "on"}`` or ``{"value": "off"}``.

        Returns:
            Whether there is nothing left to do.

        Raises:
            SetupError: EMB-72 for other params.
        """
        value = self._value(params)
        said, is_open = self._now(ctx)
        return said == value and (is_open is False if value == "off" else is_open is not False)

    def apply(self, ctx, params):
        """Set the line, then recreate the containers with ``docker compose up -d``.

        Args:
            ctx: The EngineContext.
            params: ``{"value": "on"}`` or ``{"value": "off"}``.

        Returns:
            One line saying who can connect now.

        Raises:
            SetupError: EMB-82 when the line couldn't be written; compose's own error,
                saying the line is already changed and what it was, when compose fails.
        """
        from consumer import env_file
        from installer import network_access, stack

        value = self._value(params)
        address = network_access.ADDRESSES[value]
        env = Path(ctx.repo_root) / "consumer" / ".env"
        key = network_access.BIND_KEY
        old = env_file.read_key(env, key)
        try:
            env_file.set_key(env, key, address)
        except (OSError, UnicodeDecodeError) as exc:
            raise SetupError(
                "EMB-82",
                f"Couldn't write {key} in {env}: {exc.__class__.__name__}. Nothing was changed.",
                f"Make sure you can write {env}, then propose the change again.",
                fix_command=f"{network_access.SET_COMMAND} {value}",
            ) from exc
        try:
            new_key = stack.compose_up(ctx.run, env.parent)
        except SetupError as exc:
            back = f"put {key} back to {old}" if old else f"remove the {key} line"
            raise SetupError(
                exc.code,
                f"{exc.friendly} {key} in consumer/.env is already changed to {address}.",
                f"{exc.fix} To undo the change, {back} in consumer/.env.",
                fix_command=exc.fix_command,
                evidence=exc.evidence,
            ) from exc
        if value == "on":
            said = "Other computers can connect now, on ports 6333, 6334, 8529 and 8100."
        else:
            said = "Only this computer can connect now."
        return _with_key_note(said, new_key, env.parent)


class CompanyCertificate:
    """Let the search model's container trust the certificate this network signs HTTPS with.

    Params: none, to look among the certificates an administrator added to this computer,
    or ``{"file": "/path/to/it.pem"}``. The certificate is saved for the embed image and
    the container is rebuilt; nothing else on the computer changes.

    The certificate usually names the person's company, so only ``before`` holds its name:
    titles and results go in the activity log, and the debug bundle leaves ``before`` out.
    """

    kind = "company-certificate"
    level = Level.PREVIEW_FIRST

    def __init__(self):
        # (ctx, file, Authority) of the last preview. `pending.apply_prepared` previews and
        # applies with one context of its own, after checking that the preview is the one
        # the person saw, so `apply` saves that very certificate and looks nothing up again.
        self._shown = None

    @staticmethod
    def _file(params):
        """The file given, or None (EMB-72 for any other param)."""
        if not params:
            return None
        if set(params) != {"file"} or not str(params["file"]).strip():
            raise SetupError(
                "EMB-72",
                "The company-certificate change takes a file and nothing else, or nothing at all.",
                "Propose it on its own: embeddington propose company-certificate",
                fix_command="embeddington propose company-certificate",
            )
        return str(params["file"])

    def preview(self, ctx, params):
        """Describe the change, naming the certificate that would be trusted.

        Args:
            ctx: The EngineContext.
            params: ``{}`` or ``{"file": path}``.

        Returns:
            The Preview.

        Raises:
            SetupError: EMB-72 for other params; EMB-37 when no certificate fits.
        """
        from installer import company_ca

        file = self._file(params)
        found = company_ca.find(ctx.run, ctx.platform, file)
        self._shown = (ctx, file, found)
        who = f"{found.name} ({found.organization})" if found.organization else found.name
        return Preview(
            title="Trust this network's certificate in the search model's container",
            before=[
                f"This network signs secure traffic with: {who}, valid until {found.expires}.",
                f"Its SHA-256 fingerprint: {found.sha256}",
                "The search model's container doesn't trust it, so the model can't download.",
            ],
            after=[
                "That one container trusts it, as well as the public certificates.",
                "Whoever holds that certificate can read and change what the container "
                "downloads. Say yes only if you know it as your company's or your security "
                "software's.",
            ],
            steps=[
                "Save the certificate as consumer/embed/ca/company.pem.",
                "Run docker compose up -d --build in consumer/ to put it in the container.",
            ],
            backup=None,
            undo="Delete consumer/embed/ca/company.pem, then run docker compose up -d "
            "--build in consumer/.",
        )

    def is_done(self, ctx, params):
        """True when a certificate is saved and the network hasn't moved to another one.

        Args:
            ctx: The EngineContext.
            params: ``{}`` or ``{"file": path}``.

        Returns:
            Whether there is nothing left to do.

        Raises:
            SetupError: EMB-72 for other params.
        """
        from installer import company_ca

        self._file(params)
        pem = company_ca.saved(ctx.repo_root)
        return pem is not None and company_ca.still_fits(pem)

    def apply(self, ctx, params):
        """Save the certificate the preview showed, then rebuild the container with it.

        Args:
            ctx: The EngineContext the preview was built with.
            params: ``{}`` or ``{"file": path}``.

        Returns:
            One line saying what changed. It doesn't name the certificate.

        Raises:
            SetupError: EMB-72 for other params, or when no preview was built with this
                context; EMB-82 when it couldn't be saved; compose's own error, saying the
                certificate is already saved.
        """
        from installer import company_ca, stack

        file, (shown, self._shown) = self._file(params), (self._shown, None)
        if shown is None or shown[0] is not ctx or shown[1] != file:
            raise SetupError(
                "EMB-72",
                "The certificate wasn't reviewed just before this, so nothing was saved.",
                "Review the change again: embeddington pending lists it.",
                fix_command="embeddington pending",
            )
        found = shown[2]
        try:
            company_ca.save(ctx.repo_root, found)
        except OSError as exc:
            raise SetupError(
                "EMB-82",
                f"Couldn't save the certificate in {ctx.repo_root}/consumer/embed/ca: "
                f"{type(exc).__name__}. Nothing was changed.",
                "Make sure you can write there, then propose the change again.",
                fix_command="embeddington propose company-certificate",
            ) from exc
        try:
            new_key = stack.compose_up(ctx.run, Path(ctx.repo_root) / "consumer")
        except SetupError as exc:
            raise SetupError(
                exc.code,
                f"{exc.friendly} The certificate is already saved as "
                "consumer/embed/ca/company.pem.",
                exc.fix,
                fix_command=exc.fix_command,
                evidence=exc.evidence,
            ) from exc
        return _with_key_note(
            "The search model's container now trusts this network's certificate.",
            new_key,
            Path(ctx.repo_root) / "consumer",
        )


_COLIMA_FIX = (
    f"Run {docker_ladder.COLIMA_INSTALL}; add Homebrew's cliPluginsExtraDirs caveat to "
    f"~/.docker/config.json; run {docker_ladder.COLIMA_START}; then re-run the installer."
)
_RUNTIMES = ("orbstack", "colima", "docker-engine")
_HOW_TO_START = {
    "orbstack": "Open it once so it can finish its setup",
    "colima": f"Start it with `{docker_ladder.COLIMA_START}`",
    "docker-engine": f"Start it with {docker_ladder.START_ENGINE}",
}
_RUNTIME_WAIT_ATTEMPTS = 6
_RUNTIME_WAIT_SECONDS = 5


def _read_os_release():
    """The text of /etc/os-release, or "" when it can't be read."""
    try:
        return Path("/etc/os-release").read_text()
    except OSError:
        return ""


def _usable_runtime(found):
    """The runtime that answers, the best one if there are several, or None."""
    return next(
        (rt for rt in docker_probe.rank_runtimes(found) if rt.supported and rt.answering), None
    )


def _what_is_missing(runtime, found):
    """What an installed runtime needs before it answers, as ``(what is wrong, what to do)``."""
    if runtime == "docker-engine" and any(rt.refuses_user for rt in found):
        return docker_case.REFUSES, f"{docker_case.group_fix()} Then start the install again."
    case = docker_probe.case_in(found)
    if case is not None and case.way == docker_case.SELECT and not case.setting.default:
        return docker_case.advice(case, "start the install again")
    return "It doesn't answer yet.", f"{_HOW_TO_START[runtime]}, then start the install again."


class RuntimeInstall:
    """Install a container runtime with the same commands the installer's ladder uses.

    One setting, ``runtime``: ``orbstack`` (macOS, through Homebrew) or ``docker-engine``
    (Linux and WSL2, through the distro's package manager). ``colima`` is recognised but
    guide-only: Homebrew's docker-compose does not become the ``docker compose`` plugin
    without a line in ``~/.docker/config.json``, and this installer never edits that file,
    so asking for it explains the manual steps instead. The commands need a terminal (sudo
    may ask for your password), so only a person approving in one can apply it.
    """

    kind = "runtime-install"
    level = Level.PREVIEW_FIRST

    def _runtime(self, params):
        """The validated runtime name (EMB-72 for anything else)."""
        extra = sorted(set(params) - {"runtime"})
        if extra or params.get("runtime") not in _RUNTIMES:
            raise SetupError(
                "EMB-72",
                "The runtime-install change needs exactly one setting, runtime, "
                f"which is one of: {', '.join(_RUNTIMES)}.",
                "Propose it with a runtime: embeddington propose runtime-install runtime=orbstack",
                fix_command="embeddington propose runtime-install runtime=orbstack",
            )
        return params["runtime"]

    def _command(self, ctx, params):
        """(runtime, argv, undo argv) for this machine, or EMB-72 when it can't be done."""
        runtime = self._runtime(params)
        if runtime == "colima":
            raise SetupError(
                "EMB-72",
                "Colima is a short manual install, so I won't run it for you.",
                _COLIMA_FIX,
            )
        if runtime == "orbstack":
            if ctx.platform != "darwin":
                raise SetupError(
                    "EMB-72",
                    "OrbStack is a macOS app, so it can't be installed on this machine.",
                    "On Linux, propose the docker-engine runtime instead.",
                    fix_command="embeddington propose runtime-install runtime=docker-engine",
                )
            if ctx.which("brew") is None:
                raise SetupError(
                    "EMB-72",
                    "There is no Homebrew here to install OrbStack with.",
                    "Install Homebrew (https://brew.sh), or install OrbStack yourself, "
                    "then re-run the installer.",
                )
            return runtime, ["brew", "install", "--cask", "orbstack"], [
                "brew", "uninstall", "--cask", "orbstack",
            ]  # fmt: skip
        if ctx.platform == "darwin":
            raise SetupError(
                "EMB-72",
                "Docker Engine is for Linux, so it can't be installed on a Mac.",
                "On macOS, propose the orbstack runtime instead.",
                fix_command="embeddington propose runtime-install runtime=orbstack",
            )
        argv = docker_ladder._linux_install_cmd(_read_os_release())
        if argv is None:
            raise SetupError(
                "EMB-72",
                "I don't recognize this Linux distribution, so I won't guess at package managers.",
                "Install Docker Engine per https://docs.docker.com/engine/install/ and re-run.",
            )
        return runtime, argv, ["remove" if word == "install" else word for word in argv]

    def preview(self, ctx, params):
        """Describe the install as it would happen now.

        Args:
            ctx: The EngineContext.
            params: ``{"runtime": "orbstack" | "docker-engine"}``.

        Returns:
            The Preview. Its steps are the exact commands that will run.

        Raises:
            SetupError: EMB-72 for colima (guide only), an unknown runtime, a runtime that
                doesn't fit this platform, no Homebrew, or an unrecognised distribution; and
                for one that is installed already and doesn't answer, saying what it needs.
        """
        found = docker_probe.find_runtimes(ctx)
        usable = _usable_runtime(found)
        name = docker_case.runtime_name(self._runtime(params))
        if usable is None and docker_probe.installed(found, params["runtime"]):
            # Installing it once more can't help, and would only come back to this.
            wrong, fix = _what_is_missing(params["runtime"], found)
            raise SetupError("EMB-72", f"{name} is installed already. {wrong}", fix)
        runtime, argv, undo = self._command(ctx, params)
        if usable is not None:
            running = docker_case.runtime_name(usable.name)
            before = [f"A container runtime already answers: {running}."]
        else:
            before = ["No supported container runtime answers on this machine."]
        steps = [" ".join(argv)]
        after = [f"{name} is installed."]
        if runtime == "orbstack":
            after.append("OrbStack needs to be opened once to finish its setup.")
        else:
            after.append(
                "Only the docker group may use it: your user may have to join it and log in again."
            )
        if ctx.platform == "wsl2":
            before.append(
                "Docker Desktop on Windows with WSL integration works too, if you'd rather use "
                "that."
            )
        return Preview(
            title=f"Install {name}",
            before=before,
            after=after,
            steps=steps,
            backup=None,
            undo=" ".join(undo)
            if runtime == "orbstack"
            else f"Remove it with your package manager: {' '.join(undo)}",
        )

    def is_done(self, ctx, params):
        """True when a supported container runtime already answers.

        Args:
            ctx: The EngineContext.
            params: ``{"runtime": ...}``.

        Returns:
            Whether there is nothing left to install.

        Raises:
            SetupError: EMB-72 for bad params.
        """
        self._runtime(params)
        return _usable_runtime(docker_probe.find_runtimes(ctx)) is not None

    def took(self, ctx, params):
        """True: `apply` raises unless the package manager did it, and OrbStack's app is there.

        A new runtime seldom answers at once (OrbStack has to be opened, Docker Engine wants
        this user in its group), so `is_done` would call a good install a failure.

        Args:
            ctx: The EngineContext.
            params: ``{"runtime": ...}``.

        Returns:
            True.
        """
        return True

    def apply(self, ctx, params):
        """Run the install command with its output streamed to the terminal.

        Args:
            ctx: The EngineContext.
            params: ``{"runtime": "orbstack" | "docker-engine"}``.

        Returns:
            One line saying what was installed, and what to do before it answers.

        Raises:
            SetupError: EMB-22 when the OrbStack install fails or leaves no app, EMB-23 when the
                Docker Engine install fails; EMB-72 for params or a machine it doesn't fit.
        """
        runtime, argv, _undo = self._command(ctx, params)
        result = ctx.run(argv, stream=True)
        if result.rc != 0:
            code, name = ("EMB-22", "OrbStack") if runtime == "orbstack" else ("EMB-23", "Docker")
            raise SetupError(
                code,
                f"The {name} install failed (the package manager's error is above).",
                "Fix that error or install a runtime yourself, then propose the change again.",
                fix_command=f"embeddington propose runtime-install runtime={runtime}",
            )
        if runtime == "orbstack":
            missing = docker_ladder.orbstack_missing(
                which=ctx.which, exists=ctx.exists, home=ctx.home, env=ctx.env
            )
            if missing is not None:
                raise missing
        name = docker_case.runtime_name(runtime)
        found = self._wait(ctx, runtime)
        usable = _usable_runtime(found)
        if usable is None:
            return f"Installed {name}. {' '.join(_what_is_missing(runtime, found))}"
        who = "it" if usable.name == runtime else docker_case.runtime_name(usable.name)
        return f"Installed {name}, and {who} answers. Now start the install again."

    def _wait(self, ctx, runtime):
        """Give a new runtime a moment to answer; the runtimes as they are found at the end."""

        def settled(found):
            # A refusal is an answer too: no wait puts this user in the docker group.
            return _usable_runtime(found) is not None or any(rt.refuses_user for rt in found)

        found = docker_probe.find_runtimes(ctx)
        if runtime == "orbstack" and not settled(found):
            display.say(
                ctx.console,
                "Open OrbStack now, so it can finish its setup. I'll wait "
                f"{_RUNTIME_WAIT_ATTEMPTS * _RUNTIME_WAIT_SECONDS} seconds for it to answer.",
            )
        # Each round probes again, so it can itself take up to 6 x 5 s on top of the sleep.
        for _ in range(_RUNTIME_WAIT_ATTEMPTS):
            if settled(found):
                break
            ctx.sleep(_RUNTIME_WAIT_SECONDS)
            found = docker_probe.find_runtimes(ctx)
        return found


register(PathEntry())
register(ScheduleInstall())
register(ScheduleRemove())
register(ScheduleMove())
register(DesktopConfig())
register(MemoryCap())
register(NetworkAccess())
register(CompanyCertificate())
register(RuntimeInstall())
