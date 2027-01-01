"""The terminal app's shell: themes, global keys, the size notice and the first screen.

`EmbeddingtonApp` starts on the install flow or the control center. It registers the five
themes, applies the saved ``ui.theme`` once a thread worker has read it (anything that
isn't one of the five falls back to ``lane-oil``), and binds the keys that work everywhere:
``t`` for themes and ``q`` to quit. Ctrl+P opens Textual's command palette; a built-in
theme picked there lasts for this session only and is never saved.

Below 80×24 a notice covers the current screen, as a layer on it: the screen underneath
stays mounted and keeps working, and comes back as it was when the window grows.

The app ends with `UNINSTALL` when the person chose to uninstall: `installer.command` then runs
``embeddington uninstall`` in the same terminal. The app itself removes nothing.

However the app ends, `Bridge.end_reads` ends the programs it had started only to read. They have
sessions of their own, so nothing else would tell them.

No freezes: engine reads run in ``@work(thread=True)`` workers and post back with
``call_from_thread``; nothing here changes screens from a timer.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import threading
from typing import Any, Literal

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.geometry import Size
from textual.screen import ModalScreen, Screen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from installer.tui.bridge import BridgeError
from installer.tui.control import ControlCenter
from installer.tui.flows import END_SIGNALS
from installer.tui.install import InstallFlow
from installer.tui.themes import DEFAULT_THEME, THEMES

MIN_WIDTH, MIN_HEIGHT = 80, 24
CONTROL_MODE = "control"
UNINSTALL = "uninstall"
"""What the app returns when the command is to ask about an uninstall now."""
# A database that is being asked can take a minute, and by then nothing else is on the screen.
CLOSED = "The app has closed. The questions start once its last readings have ended."
STILL_READING = "The app has closed. It is only waiting for the last answer it asked for."
WAIT_BEFORE_SAYING = 4.0  # seconds: by then every program is gone, killed if it had to be
SIZE_NOTICE = "Make the window at least 80×24 — it's {width}×{height} now."


class SizeNotice(Static):
    """The one centred line shown over the screen while the window is too small."""


class ThemePicker(ModalScreen[str | None]):
    """A list of the five themes; dismisses with the picked name, or None on Escape."""

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, current: str) -> None:
        """Start with ``current`` highlighted.

        Args:
            current: The theme in use (one of the five).
        """
        super().__init__()
        self.current = current

    def compose(self) -> ComposeResult:
        """The title and the list."""
        with Vertical(id="theme-picker"):
            yield Static("Pick a theme", classes="picker-title", markup=False)
            yield OptionList(*(Option(name, id=name) for name in THEMES), id="theme-list")

    def on_mount(self) -> None:
        """Highlight the theme in use and give the list the keyboard."""
        options = self.query_one(OptionList)
        options.highlighted = list(THEMES).index(self.current)
        options.focus()

    def theme_names(self) -> list[str]:
        """The names listed, in order.

        Returns:
            The theme names.
        """
        options = self.query_one(OptionList)
        return [options.get_option_at_index(i).id for i in range(options.option_count)]

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Enter on a theme picks it."""
        event.stop()
        self.dismiss(event.option.id)

    def action_close(self) -> None:
        """Escape closes the list and changes nothing."""
        self.dismiss(None)


class EmbeddingtonApp(App[str]):
    """The embeddington terminal app.

    Attributes:
        bridge: The engine bridge (or the demo's `FakeBridge`).
        flows: The child-process flow runner (or the demo's `FakeFlowRunner`).
        start: ``"install"`` or ``"control"``: the screen the app opens on.
    """

    CSS_PATH = "app.tcss"
    TITLE = "embeddington"
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("t", "pick_theme", "Themes"),
    ]

    def __init__(
        self,
        bridge,
        flows,
        *,
        start: Literal["install", "control"] = "control",
        parting: str = CLOSED,
    ):
        """Build the app; nothing is read until it mounts.

        Args:
            bridge: The engine bridge.
            flows: The flow runner.
            start: The screen to open on.
            parting: What the terminal says when the app has ended with `UNINSTALL`.
        """
        super().__init__()
        self.bridge = bridge
        self.flows = flows
        self.start = start
        self.parting = parting
        self._says_wait: threading.Timer | None = None
        self._theme_picked_here = False
        self._ending: asyncio.Future | None = None
        self._handlers_before: dict[signal.Signals, Any] = {}
        for theme in THEMES.values():
            self.register_theme(theme)
        self.theme = DEFAULT_THEME

    def get_default_screen(self) -> Screen:
        """The screen the app opens on, at the bottom of the stack.

        Returns:
            The control center or the install flow.
        """
        if self.start == "install":
            return InstallFlow(self.bridge, self.flows)
        return ControlCenter(self.bridge, self.flows)

    def on_mount(self) -> None:
        """Follow screen changes for the size notice, and read the saved theme."""
        self._watch_for_the_end()
        self.screen_change_signal.subscribe(self, self._on_screen_change)
        self._sync_size_notice()
        self._load_saved_theme()

    def _watch_for_the_end(self) -> None:
        """Stop a run that is going when the terminal is closed, or the app is killed.

        A run has a session of its own, so neither reaches it, and it would go on with nobody
        to see it. A signal that is ignored stays ignored.
        """
        loop = asyncio.get_running_loop()
        for sig in END_SIGNALS:
            if signal.getsignal(sig) is not signal.SIG_IGN:
                with contextlib.suppress(RuntimeError, ValueError):  # not in the main thread
                    loop.add_signal_handler(sig, self._end, sig)

    def _end(self, sig: int) -> None:
        """Stop the run, if there is one, then leave without asking: nobody can answer."""
        self.bridge.end_reads()  # not only at the exit: a run that is going may take a while
        if self._ending is None:
            self._ending = asyncio.ensure_future(self._stop_and_leave(sig))

    async def _stop_and_leave(self, sig: int) -> None:
        try:
            await self.flows.stop()
        finally:
            self.exit(return_code=128 + sig)

    async def action_quit(self) -> None:
        """Quit, unless a flow is running: then its screen asks before stopping it.

        A screen that runs a child flow has ``flow_running`` and ``ask_to_stop``; while it
        runs, ``q``, Ctrl+Q and the palette's Quit ask that screen's question instead of
        exiting, so the child is always stopped through ``flows.stop()``. A review modal that
        is applying or rejecting a change (``working``) is never left behind by quitting: the
        apply would carry on, unwatched, after the terminal is restored.
        """
        if any(getattr(screen, "working", False) for screen in self.screen_stack):
            self.notify("A change is being applied. Quit once it finishes.", markup=False)
            return
        for screen in reversed(self.screen_stack):
            if getattr(screen, "flow_running", False):
                screen.ask_to_stop()
                return
        self.exit()

    def run(self, **how: Any) -> str | None:
        """Run the app; when its end takes a while, say in the terminal what it waits for.

        A program that reads ends with the app, but a database that is being asked, a download
        or a setting that is being saved can't be interrupted. By then the terminal is empty.

        Args:
            how: As for `textual.app.App.run`.

        Returns:
            What the app ended with.
        """
        self._says_wait = threading.Timer(WAIT_BEFORE_SAYING, self._say_what_it_waits_for)
        self._says_wait.daemon = True
        try:
            return super().run(**how)
        finally:
            self._says_wait.cancel()
            self._says_wait = None

    def _say_what_it_waits_for(self) -> None:
        print(STILL_READING, flush=True)

    async def run_async(self, **how: Any) -> str | None:
        """Run the app; when it ended with `UNINSTALL`, say in the terminal what comes now.

        Textual has given the terminal back by the end of this. `run` returns later: the event
        loop first waits for the threads of the readings that still go on. Textual's handlers for
        SIGTSTP and SIGCONT must not outlast the app: the second starts its screen again, on `fg`
        and also when the window is closed, and then the process never ends. `exit` puts the old
        ones back; an end without it does so here.

        Args:
            how: As for `textual.app.App.run_async`.

        Returns:
            What the app ended with.
        """
        self._handlers_before = {s: signal.getsignal(s) for s in (signal.SIGTSTP, signal.SIGCONT)}
        try:
            ended = await super().run_async(**how)
        finally:
            self.bridge.end_reads()
            self._put_handlers_back()
            self._handlers_before = {}
        if ended == UNINSTALL and not self.return_code:
            print(self.parting, flush=True)
        elif self._says_wait is not None:
            self._says_wait.start()
        return ended

    def exit(self, *args: Any, **how: Any) -> None:
        """End the app: its readings at once, and the handlers from before it back in place.

        Textual gives the terminal back a moment before `run_async` ends, and a window can be
        closed in that moment too.

        Args:
            args: As for `textual.app.App.exit`.
            how: The same.
        """
        self.bridge.end_reads()
        self._put_handlers_back()
        super().exit(*args, **how)

    def _put_handlers_back(self) -> None:
        for s, handler in self._handlers_before.items():
            if signal.getsignal(s) is not handler:
                signal.signal(s, handler)

    def close_for_uninstall(self) -> None:
        """End the app with `UNINSTALL`: the command asks its questions in the terminal."""
        self.exit(UNINSTALL)

    def show_control_center(self) -> None:
        """Make the control center the app's only screen, after the install's receipt.

        Textual can't replace the first screen of a stack with ``switch_screen`` (it has
        no result callback to drop), so the control center opens as the base of a mode of
        its own; the install flow's stack is left behind, idle, and never shown again.
        """
        if self.current_mode == CONTROL_MODE:
            return
        self.add_mode(CONTROL_MODE, lambda: ControlCenter(self.bridge, self.flows))
        self.switch_mode(CONTROL_MODE)

    # ---- themes -------------------------------------------------------------------

    @work(thread=True, group="theme-load")
    def _load_saved_theme(self) -> None:
        """Read ``ui.theme`` from the settings, off the event loop."""
        try:
            views = self.bridge.settings()
        except BridgeError:
            return  # the default theme stays; the Settings readers show the card
        saved = next((v.value for v in views if v.key == "ui.theme"), None)
        self.call_from_thread(self._apply_saved_theme, saved)

    def _apply_saved_theme(self, saved: str | None) -> None:
        if self._theme_picked_here:
            return  # the person already chose one while the settings were read
        self.theme = saved if saved in THEMES else DEFAULT_THEME

    def action_pick_theme(self) -> None:
        """Open the list of the five themes; the one picked is applied and saved."""
        if isinstance(self.screen, ThemePicker):
            return
        current = self.theme if self.theme in THEMES else DEFAULT_THEME
        self.push_screen(ThemePicker(current), self._on_theme_picked)

    def _on_theme_picked(self, name: str | None) -> None:
        if name not in THEMES:
            return
        self._theme_picked_here = True
        self.theme = name
        self._save_theme(name)

    @work(thread=True, group="theme-save")
    def _save_theme(self, name: str) -> None:
        """Save ``ui.theme`` through the engine, off the event loop."""
        try:
            self.bridge.set_setting("ui.theme", name)
        except BridgeError as err:
            summary = str(err.card.get("summary", ""))
            self.call_from_thread(
                self.notify,
                f"The theme is on for now, but it couldn't be saved: {summary}",
                severity="warning",
                markup=False,
            )

    # ---- the size notice ----------------------------------------------------------

    def on_resize(self, event) -> None:
        """Show, update or remove the size notice for the new size."""
        self._sync_size_notice(event.size)

    def _on_screen_change(self, _screen: Screen) -> None:
        # The new screen may still be mounting: put the notice on it once it has drawn.
        self.call_after_refresh(self._sync_size_notice)

    def _sync_size_notice(self, size: Size | None = None) -> None:
        if not self.screen_stack:
            return
        size = self.size if size is None else size
        screen = self.screen
        found = screen.query(SizeNotice)
        if size.width >= MIN_WIDTH and size.height >= MIN_HEIGHT:
            found.remove()
            return
        text = SIZE_NOTICE.format(width=size.width, height=size.height)
        if found:
            found.first().update(text)
        else:
            screen.mount(SizeNotice(text, markup=False))
