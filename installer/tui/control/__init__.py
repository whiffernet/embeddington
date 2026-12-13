"""The control center: the app's home once embeddington is installed.

For now `ControlCenter` is a placeholder the app starts on; its tabs build on it.
"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import Footer, Static


class ControlCenter(Screen):
    """Placeholder for the control center: a title, nothing else yet."""

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge and the flow runner for the tabs to come.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The `installer.tui.flows.FlowRunner` (or a demo double).
        """
        super().__init__()
        self.bridge = bridge
        self.flows = flows

    def compose(self) -> ComposeResult:
        """The title line and the key bar."""
        yield Static("embeddington", id="control-title", classes="header", markup=False)
        yield Footer()
