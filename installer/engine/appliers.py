"""The preview-first changes the Pending queue can apply once a person approves them.

Importing this module registers each one in `installer.engine.changes.REGISTRY`.
"""

from pathlib import Path

from installer import cron, path_shim
from installer.engine.changes import Preview, register
from installer.engine.levels import Level
from installer.errors import SetupError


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
            if path_shim.PROFILE_MARKER.encode() in raw:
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


_NO_BACKUP = (
    "Only the embeddington line is added, replaced or removed. Every other line in your "
    "crontab stays as it is, so there is no backup."
)


def _no_params(kind, params):
    raise SetupError(
        "EMB-72",
        f"The {kind} change takes no settings, but got: {', '.join(sorted(params))}.",
        f"Propose it on its own: embeddington propose {kind}",
        fix_command=f"embeddington propose {kind}",
    )


class ScheduleInstall:
    """Turn on the nightly update by putting the embeddington line in your crontab.

    Params: ``{"time": "HH:MM"}``, a 24-hour time. Only the embeddington line is added or
    replaced (an older one is swapped for the new one); other lines are never touched.
    """

    kind = "schedule-install"
    level = Level.PREVIEW_FIRST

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
        """Describe the crontab edit as it would happen now.

        Args:
            ctx: The EngineContext.
            params: ``{"time": "HH:MM"}``.

        Returns:
            The Preview. Its before line names the installed time, never other crontab lines.

        Raises:
            SetupError: EMB-72 for params other than a valid time.
        """
        time = self._time(params)
        line = cron.cron_line(ctx.repo_root, which=ctx.which, time=time)
        title = f"Update embeddington every night at {time}"
        undo = "Run `embeddington settings set updates.enabled off`, then approve."
        if not cron.cron_line_present(ctx.run):
            before = "There is no embeddington line in your crontab."
            steps = ["Read your crontab.", "Add the embeddington line.", _NO_BACKUP]
        elif cron.installed_time(ctx.run) == time:
            return Preview(
                title=title,
                before=[f"Your crontab already runs embeddington every night at {time}."],
                after=[line],
                steps=[],
                backup=None,
                undo="Nothing to undo: no change is needed.",
            )
        else:
            found = cron.installed_time(ctx.run)
            where = f"at {found}" if found else "on its own schedule"
            before = f"Your crontab has an embeddington line that runs {where}."
            steps = [
                "Read your crontab.",
                "Replace the embeddington line with this one.",
                _NO_BACKUP,
            ]
        return Preview(
            title=title, before=[before], after=[line], steps=steps, backup=None, undo=undo
        )

    def is_done(self, ctx, params):
        """True when the crontab already runs the embeddington line at that time.

        Args:
            ctx: The EngineContext.
            params: ``{"time": "HH:MM"}``.

        Returns:
            Whether there is nothing left to do.

        Raises:
            SetupError: EMB-72 for bad params.
        """
        time = self._time(params)
        return cron.cron_line_present(ctx.run) and cron.installed_time(ctx.run) == time

    def apply(self, ctx, params):
        """Write the line into the crontab.

        Args:
            ctx: The EngineContext.
            params: ``{"time": "HH:MM"}``.

        Returns:
            One line saying the updates are on, with a note when no cron daemon was seen.

        Raises:
            SetupError: EMB-62 when the crontab couldn't be written; EMB-72 for bad params.
        """
        time = self._time(params)
        outcome = cron.install_cron_line(ctx.run, ctx.repo_root, time=time, which=ctx.which)
        message = f"Nightly updates are on, at {time}."
        if outcome == "installed-cron-down":
            message += " No cron daemon was detected, so the job won't run until cron is running."
        return message


class ScheduleRemove:
    """Turn off the nightly update by taking the embeddington line out of your crontab.

    It takes no params. Other crontab lines are never touched.
    """

    kind = "schedule-remove"
    level = Level.PREVIEW_FIRST

    def preview(self, ctx, params):
        """Describe the crontab edit as it would happen now.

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
        if not cron.cron_line_present(ctx.run):
            return Preview(
                title=title,
                before=["There is no embeddington line in your crontab."],
                after=["There is no embeddington line in your crontab."],
                steps=[],
                backup=None,
                undo="Nothing to undo: no change is needed.",
            )
        found = cron.installed_time(ctx.run)
        where = f"at {found}" if found else "on its own schedule"
        return Preview(
            title=title,
            before=[f"Your crontab has an embeddington line that runs {where}."],
            after=["There is no embeddington line in your crontab."],
            steps=["Read your crontab.", "Remove the embeddington line.", _NO_BACKUP],
            backup=None,
            undo=undo,
        )

    def is_done(self, ctx, params):
        """True when the crontab has no embeddington line.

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
        return not cron.cron_line_present(ctx.run)

    def apply(self, ctx, params):
        """Remove the line from the crontab.

        Args:
            ctx: The EngineContext.
            params: Must be empty.

        Returns:
            One line saying the updates are off.

        Raises:
            SetupError: EMB-62 when the crontab couldn't be written; EMB-72 for params.
        """
        if params:
            _no_params(self.kind, params)
        cron.remove_cron_lines(ctx.run)
        return "Nightly updates are off."


register(PathEntry())
register(ScheduleInstall())
register(ScheduleRemove())
