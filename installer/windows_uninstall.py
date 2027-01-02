"""What an uninstall in WSL2 does about our entries in Claude on Windows.

`installer.uninstall` lists them, asks about them and keeps the receipt. This has the rest: what
there is to list, taking an entry out, and what a person has to do by hand. An entry goes only when
it is `windows_claude.OURS` at that moment.
"""

from rich.markup import escape

from installer import ui, windows_claude, windows_side
from installer.engine import display
from installer.errors import SetupError
from installer.windows_claude import ABSENT, CODE, DESKTOP, NAME, OTHER, OURS, UNREADABLE

CODE_KEY, DESKTOP_KEY = "windows-claude-code", "windows-claude-desktop"
_PROMPT = "In Windows, open Command Prompt and run:"
_BY_HAND = "made by hand or by an older version"
_STAYS = "it stays; how to remove it is at the end"
_FILE = "claude_desktop_config.json"
DESKTOP_QUESTION = f"Take {NAME} out of {DESKTOP}?"


class OnWindows:
    """Both Claudes on Windows, from the list to the last lines of one uninstall.

    Making one looks at Windows and changes nothing. Outside WSL2 there is nothing in it.

    Attributes:
        unseen: A sentence for each thing that couldn't be looked at, with why, and what to do.
    """

    def __init__(self, run, repo_root, *, platform, env, home):
        """Look at Windows.

        Args:
            run: runner.run-compatible callable.
            repo_root: The clone root.
            platform: What `context.this_platform` says.
            env: The environment, for the system's name and the state folder.
            home: The Linux home directory.
        """
        self._run, self._root = run, repo_root
        self._where = {"env": env, "home": home}
        self._wsl2 = platform == "wsl2"
        self._seen = windows_side.look(run, platform=platform, env=env)
        place = self._seen.place
        self._system = place.distro if place else env.get("WSL_DISTRO_NAME")
        self._code, self._files = self._read()
        self._shown = {file.theirs for file in self._files if file.entry.whose == OURS}
        # What the last lines are about: whether Claude Code's entry is left, and in which files.
        self._code_left = self._code.whose == OURS and not self._can_change_code
        self._files_left, self._failed = [], set()
        self.unseen = self._unseen()

    def _read(self):
        """Claude Code's entry, and Claude Desktop's files."""
        what = self._run, self._seen, self._root
        return (
            windows_claude.code_entry(*what, **self._where),
            windows_claude.desktop_configs(*what, **self._where),
        )

    @property
    def _can_change_code(self):
        """Whether there is a Claude Code that Linux can run."""
        return bool(self._seen.facts and self._seen.facts.claude)

    def _unseen(self):
        """The sentences for `unseen`."""
        ours = f"{self._system or 'this Linux system'} and {self._root}"
        may = f"Claude on Windows may still have {NAME}: "
        look = (
            f"To look, open Command Prompt in Windows and run `claude mcp get {NAME}`. If it names "
            f"{ours}, remove it with `{self._line()}`."
        )
        in_file = f'an "{NAME}" entry that names {ours}, delete that entry.'
        there = f"If Claude Desktop's {_FILE} there has {in_file}"
        if self._seen.facts is None:
            return [f"{may}{self._code.says}. {look} {there}"] if self._wsl2 else []
        unread = [file for file in self._files if file.entry.whose == UNREADABLE and file.plan]
        code_unread = self._code.whose == UNREADABLE
        if (unread or code_unread) and windows_side.silence(**windows_side.LOOK):
            said = [f"{may}{windows_claude._UNSEEN['unknown'].says}. {look} {there}"]
        else:
            said = [f"{may}{self._code.says}. {look}"] if code_unread else []
            said += [
                f"{may}{file.theirs} {file.plan.reason}. If it has {in_file}" for file in unread
            ]
        return said + [f"{may}{file.entry.says}. {there}" for file in self._files if not file.plan]

    def rows(self):
        """What the list has of it.

        Returns:
            ``(key, label, detail, kind)`` for each `uninstall.ManifestItem`, Claude Code first.
            "info" is what the uninstall can't or won't remove: it isn't asked about.
        """
        rows = []
        if self._code.whose == OURS:
            kind, detail = "safe", self._code.says
            if not self._can_change_code:
                kind = "info"
                detail = "I can't change this Claude Code myself; what to do is at the end"
            rows.append((CODE_KEY, f"{NAME} in {CODE}", detail, kind))
        elif self._made_by_hand(self._code):
            rows.append((f"{CODE_KEY}-by-hand", f"{NAME} in {CODE}, {_BY_HAND}", _STAYS, "info"))
        ours = [str(file.path) for file in self._files if file.entry.whose == OURS]
        if ours:
            rows.append((DESKTOP_KEY, f"{NAME} in {DESKTOP}", ", ".join(ours), "safe"))
        if any(self._made_by_hand(file.entry) for file in self._files):
            label = f"{NAME} in {DESKTOP}, {_BY_HAND}"
            rows.append((f"{DESKTOP_KEY}-by-hand", label, _STAYS, "info"))
        return rows

    @staticmethod
    def _made_by_hand(entry):
        return entry.whose == OTHER and entry.here

    def asks_about_code(self):
        """Whether Claude Code has an entry of ours that we can take out."""
        return self._code.whose == OURS and self._can_change_code

    def code_question(self):
        """The question about Claude Code's entry, as markup for `ui.confirm`."""
        return escape(display.clean(f"Remove the {NAME} entry ({self._code.says}) from {CODE}?"))

    def show_desktop(self, console):
        """Say what a yes to `DESKTOP_QUESTION` changes.

        Args:
            console: rich Console.
        """
        files = [str(file.path) for file in self._files if file.theirs in self._shown]
        which = "this file" if len(files) == 1 else "these files"
        display.say(
            console,
            f"{DESKTOP}: only the {NAME} entry goes from {which}. A copy is saved beside it first.",
        )
        for path in files:
            display.say(console, f"    {path}")

    def take_code(self, console):
        """Take our entry out of Claude Code, after a yes or in an unattended run.

        Args:
            console: rich Console.

        Returns:
            True when it is gone, False when it may be left, and None when it is somebody else's
            by now and stays.
        """
        what = self._run, self._seen, self._root
        gone = windows_claude.remove_code(*what, **self._where)
        self._code = windows_claude.code_entry(*what, **self._where)
        if not gone:
            self._code_left = True
            self._failed.add(CODE)
            display.say(console, f"I couldn't take {NAME} out of {CODE}. What to do is at the end.")
            return False
        windows_claude.told(**self._where)
        if self._code.whose == OTHER:
            self._left_alone(console, CODE)
            return None
        return True

    def take_desktop(self, console, *, now):
        """Take our entry out of the files that `show_desktop` named. Only after a person's yes.

        Args:
            console: rich Console.
            now: Aware datetime for the backups' names.

        Returns:
            As `take_code`.
        """
        what = self._run, self._seen, self._root
        saved = []
        try:
            saved = windows_claude.remove_desktop(*what, now=now, shown=self._shown, **self._where)
        except SetupError as err:
            ui.show_error(console, err)
        for backup in saved:
            display.say(console, f"Claude Desktop's settings as they were are saved as {backup}.")
        self._files = windows_claude.desktop_configs(*what, **self._where)
        shown = [file for file in self._files if file.theirs in self._shown]
        self._files_left = [file for file in shown if file.entry.whose in (OURS, UNREADABLE)]
        changed = any(file.entry.whose == OTHER for file in shown)
        if changed:
            self._left_alone(console, DESKTOP)
        if self._files_left:
            self._failed.add(DESKTOP)
            display.say(
                console, f"I couldn't take {NAME} out of {DESKTOP}. What to do is at the end."
            )
            return False
        if saved:
            display.say(
                console,
                "If Claude Desktop is open, quit it completely, also its icon next to the clock, "
                "and open it again.",
            )
        return None if changed and not saved else True

    def keep_desktop(self):
        """Leave Claude Desktop to the person: nobody is there to say yes."""
        self._files_left = [file for file in self._files if file.entry.whose == OURS]

    @staticmethod
    def _left_alone(console, name):
        display.say(
            console, f"The {NAME} entry of {name} has changed meanwhile, so I left it alone."
        )

    def forget_the_lost_one(self):
        """Take away the note of an entry that a repair lost, when there is none of ours.

        Otherwise an install that comes later would start with a red mark.
        """
        if self._wsl2 and self._code.whose in (ABSENT, OTHER):
            windows_claude.told(**self._where)

    def _line(self):
        [line] = windows_claude.by_hand(self._root, self._seen.place, remove_only=True)
        return line

    def last_lines(self):
        """What a person has to do in Windows themselves.

        Returns:
            Lines to print as they are, each in one piece. Empty when there is nothing to do.
        """
        lines = []
        if self._code_left:
            lines += [self._still(CODE), _PROMPT, f"  {self._line()}"]
            if not self._seen.facts.claude and not self._seen.facts.claude_script:
                lines.append("If Claude Code isn't on this PC any more, nothing uses the entry.")
            lines.append("")
        elif self._made_by_hand(self._code):
            lines += [self._foreign(CODE), _PROMPT, f"  {self._line()}", ""]
        for heading, files in (
            (self._still(DESKTOP), self._files_left),
            (
                self._foreign(DESKTOP),
                [file for file in self._files if self._made_by_hand(file.entry)],
            ),
        ):
            if files:
                lines += [heading, *self._steps(files), ""]
        return lines

    def _still(self, name):
        may = "may still have" if name in self._failed else "still has"
        why = ""
        if name == DESKTOP and name not in self._failed:
            why = " An uninstall with --yes doesn't change its settings, so remove it there:"
        return f"{name} {may} embeddington.{why}"

    @staticmethod
    def _foreign(name):
        return f"{name} has an entry for this folder, {_BY_HAND}. It stays. To remove it:"

    @staticmethod
    def _steps(files):
        steps = [
            "In Windows, quit Claude Desktop completely, also its icon next to the clock.",
            *(
                f'In {file.theirs}, delete the "{NAME}" entry inside "mcpServers" and leave the '
                "rest of the file as it is."
                for file in files
            ),
            "Open Claude Desktop again.",
        ]
        return [f"  {number}. {step}" for number, step in enumerate(steps, 1)]

    def system_lines(self):
        """How a person removes the Linux system itself, for what the uninstall doesn't touch.

        Returns:
            Lines to print as they are. Empty outside WSL2.
        """
        if not self._wsl2:
            return []
        name = windows_claude._quoted(self._system) if self._system else "<system>"
        which = "" if self._system else " `wsl --list` shows the name to put for <system>."
        return [
            "  • WSL2 and Linux. To remove this Linux system too, open Command Prompt in Windows "
            f"and run the line below. It deletes everything in it, also your own files.{which}",
            f"      wsl --unregister {name}",
        ]
