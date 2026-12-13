"""Install screen 1, "what I found": the machine's findings, and nothing changed yet.

The engine's `Bridge.findings` fills a table (What, State, Found, Evidence); the state is
the engine's own word, shown as text and tinted by the theme, never colour alone. The plan
is read in a second worker so **Next** is ready when the person is. A failed read shows an
error card in place of what it would have shown. Findings text is untrusted: every cell is
cleaned with `one_line` and handed to Rich as plain `Text`.
"""

from __future__ import annotations

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Button, DataTable, Footer, Static

from installer.tui.bridge import BridgeError, one_line
from installer.tui.install.answers import Answers
from installer.tui.install.choices import ChoicesScreen
from installer.tui.lifetime import still_here
from installer.tui.widgets import CardView, state_class

NOTE = "Nothing has changed yet. This is only what I found."
INSTALL_HEADER = "Lane 4 · Let's roll."
_COLUMNS = ("What", "State", "Found", "Evidence")
_THEME_VARIABLE = {"ok": "success", "warn": "warning", "bad": "error", "info": "primary"}
_LIMITS = {"what": 32, "found": 48, "evidence": 60}


def evidence_text(evidence: dict) -> str:
    """Render a finding's evidence as ``k: v`` pairs on one line.

    Args:
        evidence: The finding's ``evidence`` dict.

    Returns:
        The pairs joined by commas, cleaned and capped.
    """
    pairs = ", ".join(
        f"{one_line(k, limit=24)}: {one_line(v, limit=40)}" for k, v in evidence.items()
    )
    return one_line(pairs, limit=_LIMITS["evidence"])


class WelcomeScreen(Screen[Answers]):
    """What the installer found, with **Next** to review the choices and **Quit**.

    Dismisses with the `Answers` from the choices screen once the person presses Install,
    and never with anything else (Quit exits the app, Escape isn't bound here).
    """

    def __init__(self, bridge) -> None:
        """Keep the bridge to read from.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
        """
        super().__init__()
        self.bridge = bridge
        self.plan: dict | None = None

    def compose(self) -> ComposeResult:
        """The header, the table or card, the note and the buttons."""
        yield Static(INSTALL_HEADER, id="install-header", classes="header", markup=False)
        with Vertical(id="found-body"):
            yield Static("Reading this machine…", id="found-loading", markup=False)
        yield Static(NOTE, id="found-note", markup=False)
        with Horizontal(id="found-buttons"):
            yield Button("Next", id="next", variant="primary", disabled=True)
            yield Button("Quit", id="quit")
        yield Footer()

    def on_mount(self) -> None:
        """Start reading the findings and the plan."""
        self._read_findings()
        self._read_plan()

    @work(thread=True, group="found-findings")
    def _read_findings(self) -> None:
        """Read the findings off the event loop."""
        try:
            found = self.bridge.findings()
        except BridgeError as err:
            self.app.call_from_thread(self._show_card, err.card)
            return
        self.app.call_from_thread(self._show_table, found)

    @work(thread=True, group="found-plan")
    def _read_plan(self) -> None:
        """Read the install plan off the event loop."""
        try:
            plan = self.bridge.plan()
        except BridgeError as err:
            self.app.call_from_thread(self._plan_failed, err.card)
            return
        self.app.call_from_thread(self._plan_ready, plan)

    def _show_card(self, card: dict) -> None:
        if not still_here(self):
            return  # the screen closed before the read came back
        body = self.query_one("#found-body")
        body.remove_children()
        body.mount(CardView(card, classes="found-card"))

    def _show_table(self, found: list) -> None:
        if not still_here(self):
            return  # the screen closed before the read came back
        body = self.query_one("#found-body")
        body.remove_children()
        table = DataTable(id="found-table", cursor_type="row", zebra_stripes=True)
        body.mount(table)
        table.add_columns(*_COLUMNS)
        for finding in found:
            word = one_line(finding.state, limit=13)
            table.add_row(
                Text(one_line(finding.label, limit=_LIMITS["what"])),
                Text(word, style=self._state_style(word)),
                Text(one_line(finding.value, limit=_LIMITS["found"])),
                Text(evidence_text(finding.evidence)),
            )

    def _state_style(self, word: str) -> str:
        """Bold, tinted by the theme: the word is always there, the tint is a bonus."""
        variable = _THEME_VARIABLE[state_class(word)]
        colour = self.app.theme_variables.get(variable)
        return f"bold {colour}" if colour else "bold"

    def _plan_ready(self, plan: dict) -> None:
        if not still_here(self):
            return  # the screen closed before the read came back
        self.plan = plan
        button = self.query_one("#next", Button)
        button.disabled = False
        button.focus()

    def _plan_failed(self, card: dict) -> None:
        if not still_here(self):
            return  # the screen closed before the read came back
        self.mount(CardView(card, classes="plan-card"), before="#found-note")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Next opens the choices; Quit leaves."""
        event.stop()
        if event.button.id == "quit":
            self.app.exit()
        elif event.button.id == "next" and self.plan is not None:
            self.app.push_screen(ChoicesScreen(self.bridge, self.plan), self._choices_done)

    def _choices_done(self, answers) -> None:
        """Install on the choices screen finishes this screen too, passing the answers on."""
        if answers is not None:
            self.dismiss(answers)
