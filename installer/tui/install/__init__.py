"""The install flow: what I found, review your choices, then the install itself.

`InstallFlow` is the base screen of the install. It opens `WelcomeScreen` (what I found);
Next leads to `ChoicesScreen`, and its **Install** button hands the answers back up here.
What `InstallFlow` does with them:

    * ``flow.answers`` holds the last `Answers` (``{question id: value}`` plus ``given``,
      the ids the person changed), or None before Install is pressed.
    * It posts `InstallFlow.Confirmed(answers)` to itself and calls ``start_install`` (a
      no-op until Task 10 fills it in with the scoreboard).
"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.message import Message
from textual.screen import Screen
from textual.widgets import Footer, Static

from installer.tui.install.answers import Answers
from installer.tui.install.choices import ChoicesScreen
from installer.tui.install.welcome import INSTALL_HEADER, WelcomeScreen

__all__ = ["INSTALL_HEADER", "Answers", "ChoicesScreen", "InstallFlow", "WelcomeScreen"]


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

    def compose(self) -> ComposeResult:
        """The header line and the key bar."""
        yield Static(INSTALL_HEADER, id="install-header", classes="header", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        """Open on what I found."""
        self.app.push_screen(WelcomeScreen(self.bridge), self._confirmed)

    def _confirmed(self, answers: Answers | None) -> None:
        if answers is None:
            return
        self.answers = answers
        self.post_message(self.Confirmed(answers))
        self.start_install(answers)

    def start_install(self, answers: Answers) -> None:
        """Begin the install with the confirmed answers (Task 10 builds this).

        Args:
            answers: The confirmed answers.
        """
