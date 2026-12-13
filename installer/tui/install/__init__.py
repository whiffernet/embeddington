"""The install flow's screens.

For now `InstallFlow` is a placeholder the app starts on; the install screens (what I
found, your choices, the scoreboard, the receipt) build on it.
"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import Footer, Static

INSTALL_HEADER = "Lane 4 · Let's roll."


class InstallFlow(Screen):
    """Placeholder for the install flow: its header, nothing else yet."""

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge and the flow runner for the screens to come.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The `installer.tui.flows.FlowRunner` (or a demo double).
        """
        super().__init__()
        self.bridge = bridge
        self.flows = flows

    def compose(self) -> ComposeResult:
        """The header line and the key bar."""
        yield Static(INSTALL_HEADER, id="install-header", classes="header", markup=False)
        yield Footer()
