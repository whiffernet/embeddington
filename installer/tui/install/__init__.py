"""The install flow: what I found, review your choices, then the install itself.

`InstallFlow` is the base screen of the install. It opens `WelcomeScreen` (what I found);
Next leads to `ChoicesScreen`, and its **Install** button hands the answers back up here.
What `InstallFlow` does with them:

    * ``flow.answers`` holds the last `Answers` (``{question id: value}`` plus ``given``,
      the ids the person changed), or None before Install is pressed.
    * It posts `InstallFlow.Confirmed(answers)` to itself and calls ``start_install``,
      which opens the scoreboard (`RunScreen`) and, in a worker, reads the offered
      releases for the size the lane's label shows.

How the scoreboard ends decides what comes next: ``"stopped"`` (the person stopped the
install) and ``"back"`` (Escape after it ended) reopen the choices with the person's
answers; ``"control"`` (from the receipt) switches to the control center.
"""

from __future__ import annotations

import contextlib

from textual import work
from textual.app import ComposeResult
from textual.message import Message
from textual.screen import Screen
from textual.widgets import Footer, Static

from installer.tui.bridge import BridgeError
from installer.tui.install.answers import Answers
from installer.tui.install.choices import ChoicesScreen
from installer.tui.install.done import DoneScreen
from installer.tui.install.run import RunScreen, background_text, download_size
from installer.tui.install.welcome import INSTALL_HEADER, WelcomeScreen
from installer.tui.lifetime import still_here

__all__ = [
    "INSTALL_HEADER",
    "Answers",
    "ChoicesScreen",
    "DoneScreen",
    "InstallFlow",
    "RunScreen",
    "WelcomeScreen",
]


class InstallFlow(Screen):
    """The install's base screen; the person's screens are pushed on top of it.

    Attributes:
        answers: The `Answers` the person confirmed, or None.
    """

    class Confirmed(Message):
        """Posted when the person pressed Install on the choices screen.

        Attributes:
            answers: The confirmed `Answers`.
        """

        def __init__(self, answers: Answers) -> None:
            """Carry the answers.

            Args:
                answers: The confirmed answers.
            """
            super().__init__()
            self.answers = answers

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge and the flow runner for the screens.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The `installer.tui.flows.FlowRunner` (or a demo double).
        """
        super().__init__()
        self.bridge = bridge
        self.flows = flows
        self.answers: Answers | None = None
        self.plan: dict | None = None
        self._welcome: WelcomeScreen | None = None

    def compose(self) -> ComposeResult:
        """The header line and the key bar."""
        yield Static(INSTALL_HEADER, id="install-header", classes="header", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        """Open on what I found, and say so when a run is going in the background."""
        self._open_welcome()
        self._look_for_background_run()

    @work(thread=True, group="install-background-run")
    def _look_for_background_run(self) -> None:
        """Tell the person before they answer anything: no install starts beside that run."""
        with contextlib.suppress(BridgeError, RuntimeError):  # RuntimeError: the app is closing
            going = self.bridge.background_run()
            if going is not None:
                text = background_text(going)
                self.app.call_from_thread(self.app.notify, text, markup=False, timeout=30)

    def _open_welcome(self) -> None:
        self._welcome = WelcomeScreen(self.bridge)
        self.app.push_screen(self._welcome, self._confirmed)

    def _confirmed(self, answers: Answers | None) -> None:
        if answers is None:
            return
        if self._welcome is not None and self._welcome.plan is not None:
            self.plan = self._welcome.plan  # kept to reopen the choices after a stop
        self.answers = answers
        self.post_message(self.Confirmed(answers))
        self.start_install(answers)

    def start_install(self, answers: Answers) -> None:
        """Open the scoreboard and start the install with the confirmed answers.

        Args:
            answers: The confirmed answers.
        """
        run = RunScreen(self.flows, answers, None, bridge=self.bridge)
        self.app.push_screen(run, self._run_ended)
        self._read_download_size(run, answers.get("releases"))

    @work(thread=True, group="install-download-size")
    def _read_download_size(self, run: RunScreen, releases: str | None) -> None:
        """Read the offered releases off the event loop, for the lane's size."""
        try:
            offered = self.bridge.offered_releases()
        except BridgeError:
            return  # the lane's label leaves the size out
        size = download_size(offered, releases)
        self.app.call_from_thread(self._set_download_size, run, size)

    def _set_download_size(self, run: RunScreen, size: int | None) -> None:
        if still_here(run):
            run.download_bytes = size

    def _run_ended(self, outcome: str | None) -> None:
        if outcome == "control":
            self.app.show_control_center()
        elif outcome in ("stopped", "back"):
            self._open_choices()

    def _open_choices(self) -> None:
        """Reopen the choices with the person's answers, or what I found without a plan."""
        if self.plan is None:
            self._open_welcome()
            return
        choices = ChoicesScreen(self.bridge, self.plan)
        for qid, value in (self.answers or {}).items():
            if qid in choices.answers:
                choices.answers[qid] = value
        choices.given = set(getattr(self.answers, "given", ()))
        self.app.push_screen(choices, self._choices_done)

    def _choices_done(self, answers: Answers | None) -> None:
        if answers is None:
            self._open_welcome()  # Escape on the choices goes back to what I found
        else:
            self._confirmed(answers)
