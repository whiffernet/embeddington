"""Install screen 1, "what I found": the machine's findings, and nothing changed yet.

The engine's `Bridge.findings` fills a table (What, State, Found), and the line under it
says more about the row the person is on: the whole value, what it means for the install,
and the facts behind it, in plain words. The state is the engine's own word, shown as text;
the tint says only how much it matters (red: it stops the install; yellow: it needs you;
none: a note). The table starts on the first row that matters most, and the arrow keys move
it while **Next** has the keyboard.

The plan is read in a second worker so **Next** is ready when the person is. A failed read
shows an error card in place of what it would have shown. Findings text is untrusted: every
cell is cleaned with `one_line` and handed to Rich as plain `Text`.
"""

from __future__ import annotations

from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Button, DataTable, Footer, Static

from installer.tui.bridge import BridgeError, one_line
from installer.tui.install.answers import Answers
from installer.tui.install.choices import ChoicesScreen
from installer.tui.lifetime import still_here
from installer.tui.widgets import CardView, finding_class

INSTALL_HEADER = "Lane 4 · Let's roll."
TITLE = "What I found on this machine"
NOTE = "Nothing has changed yet. Next shows your choices; it installs nothing."
_COLUMNS = ("What", "State", "Found")
_THEME_VARIABLE = {"ok": "success", "warn": "warning", "bad": "error"}  # a note has no tint
# With the 13 columns of the longest state word, these fit an 80-column window beside the
# table's up-and-down bar. The line under the table has the whole value.
_LIMITS = {"what": 20, "found": 37}
_RUNTIME = "runtime"  # the key of a container runtime's row, or how it starts

# The facts worth saying, by evidence key, with the words that go in front of each, in the
# order they are said. A key that is in neither list comes last, as it is.
_FACT_WORDS = {
    "wanted": "",
    "version": "",
    "server": "version ",
    "answered_in": "answered in ",
    "context": "docker context ",
    "compose": "Docker Compose ",
    "path": "",
    "binary": "docker command ",
    "also_reached_by": "also reached by ",
}
# Facts that only a debug report needs: the value says it already, or it is a file check.
_FACTS_LEFT_OUT = {
    "platform",
    "machine",
    "bytes",
    "detected",
    "detail",
    "total",
    "install_path",
    "cursor",
    "releases",
    "consumer_env",
    "fix",  # said before the facts, as what the finding means
}


def tone(finding: Any) -> str:
    """How much a finding matters here: ``bad``, ``warn``, ``ok`` or ``note``.

    Red is for what stops the install. Having no working container runtime doesn't: the
    next screen asks which one to start or install.

    Args:
        finding: The engine's `Finding`.

    Returns:
        The class, as `finding_class` names them.
    """
    if finding.ok is False and str(finding.key).startswith(_RUNTIME):
        return "warn"
    return finding_class(finding.ok, finding.state)


def _meaning(finding: Any) -> str:
    """What a finding means for the install, when its value doesn't say so ('' when it does)."""
    key = str(finding.key)
    if key.startswith(_RUNTIME):
        if finding.ok is None:
            return "That's fine: another container runtime works."
        return "The next screen helps you start or install one." if finding.ok is False else ""
    if finding.ok is False:
        return "This stops the install until it's fixed."
    if finding.ok is None and key.startswith("claude_"):
        return "That's fine: the install doesn't need it."
    if isinstance(finding.evidence, dict) and "fix" in finding.evidence:
        return one_line(finding.evidence["fix"], limit=200)
    return ""


def detail_text(finding: Any) -> str:
    """Everything worth saying about one finding, in plain words, on one line.

    Args:
        finding: The engine's `Finding` (its evidence can have any shape).

    Returns:
        ``What: found.``, what that means for the install, and the facts behind it.
    """
    value = one_line(finding.value, limit=160).rstrip(".")
    said = [f"{one_line(finding.label, limit=40)}: {value}."]
    meaning = _meaning(finding)
    if meaning:
        said.append(meaning)
    evidence = finding.evidence if isinstance(finding.evidence, dict) else {}
    known = [k for k in _FACT_WORDS if k in evidence]
    others = [k for k in evidence if k not in _FACT_WORDS and k not in _FACTS_LEFT_OUT]
    facts = [
        f"{_FACT_WORDS.get(k, one_line(k, limit=24) + ' ')}{one_line(evidence[k], limit=80)}"
        for k in known + others
    ]
    if facts:
        said.append(" · ".join(facts))
    return " ".join(said)


class WelcomeScreen(Screen[Answers]):
    """What the installer found, with **Next** to review the choices and **Quit**.

    Dismisses with the `Answers` from the choices screen once the person presses Install,
    and never with anything else (Quit exits the app, Escape isn't bound here).
    """

    BINDINGS = [
        Binding("up", "look(-1)", "Look at a row", key_display="↑ ↓"),
        Binding("down", "look(1)", "Look at a row", show=False),
    ]

    def __init__(self, bridge) -> None:
        """Keep the bridge to read from.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
        """
        super().__init__()
        self.bridge = bridge
        self.plan: dict | None = None
        self._found: list = []

    def compose(self) -> ComposeResult:
        """The header, the title, the table or card, the detail line, the note, the buttons."""
        yield Static(INSTALL_HEADER, id="install-header", classes="header", markup=False)
        yield Static(TITLE, id="found-title", markup=False)
        with Vertical(id="found-body"):
            yield Static("Reading this machine…", id="found-loading", markup=False)
        yield Static("", id="found-detail", markup=False)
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
        self._found = list(found)
        for finding in self._found:
            table.add_row(
                Text(one_line(finding.label, limit=_LIMITS["what"])),
                Text(one_line(finding.state, limit=13), style=self._state_style(tone(finding))),
                Text(one_line(finding.value, limit=_LIMITS["found"])),
            )
        tones = [tone(finding) for finding in self._found]
        first = next((tones.index(t) for t in ("bad", "warn") if t in tones), 0)
        table.move_cursor(row=first)
        self._show_detail(first)

    def _state_style(self, how: str) -> str:
        """Bold, tinted by the theme: the word is always there, the tint is a bonus."""
        colour = self.app.theme_variables.get(_THEME_VARIABLE.get(how, ""))
        return f"bold {colour}" if colour else "bold"

    def _show_detail(self, row: int) -> None:
        """Say more about the finding on ``row``."""
        if 0 <= row < len(self._found):
            text = Text(detail_text(self._found[row]))
            self.query_one("#found-detail", Static).update(text)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """The person moved to another row (with the keys or the mouse)."""
        event.stop()
        if still_here(self):
            self._show_detail(event.cursor_row)

    def action_look(self, step: int) -> None:
        """The arrow keys move the table's row, whatever has the keyboard."""
        for table in self.query(DataTable):
            table.move_cursor(row=table.cursor_row + step)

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
