"""The preview-first changes the Pending queue can apply once a person approves them.

Importing this module registers each one in `installer.engine.changes.REGISTRY`.
"""

from pathlib import Path

from installer import path_shim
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


register(PathEntry())
