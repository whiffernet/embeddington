"""The control center's Errors tab: the recent error cards, newest first, and one in full.

One engine read (``bridge.cards()``) in a thread worker. The table lists each card's age,
code and summary; the card under the cursor is shown in full below it, in a scrolling
area, so a long card never pushes the **Copy for Claude** button off a small screen. Beside
a card that a repair can fix (`installer.errors.repair_helps`) there is a **Repair** button;
its run shows in a panel at the top of the same area. A failed read shows its own error card in
place of the list. Cards are untrusted text: they are cleaned, shown as plain `Text` and never
read as markup. Reads never pile up (a second request while one is going only marks it to run
once more), and a late answer after the tab is gone changes nothing.

The tab posts `CountsChanged` so the nav label reads ``Errors (N)``.
"""

from __future__ import annotations

import contextlib
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, DataTable, Static

from installer.tui.bridge import BridgeError, one_line, repair_helps
from installer.tui.control import common
from installer.tui.control.common import (
    BundleCopyMixin,
    CountsChanged,
    FlowRunMixin,
    broken_panel,
    relative_time,
    unexpected_card,
)
from installer.tui.widgets import CardView

EMPTY_TEXT = "Nothing's broken, man. The Dude abides."
READING = "Reading…"
COLUMNS = (("When", 14), ("Code", 8), ("What happened", 56))
SUMMARY_LIMIT = 100
CODE_LIMIT = 10


def _same_card(before: list[dict], row: int, after: list[dict]) -> int:
    """Where the card at ``row`` of ``before`` is in ``after``; the first row when it's gone.

    Of equal cards it is the one with as many of them below it as before: new ones come in on
    top.
    """
    if not 0 <= row < len(before):
        return 0
    card = before[row]
    same = [i for i, other in enumerate(after) if other == card]
    below = before[row + 1 :].count(card)
    return same[max(0, len(same) - 1 - below)] if same else 0


class ErrorsTab(BundleCopyMixin, FlowRunMixin, Vertical):
    """Errors: the recent error cards and the selected one in full.

    Attributes:
        bridge: The engine bridge (or the demo's double).
        flows: The flow runner a repair runs through.
        data: The latest answer by source name (``cards``): the list of cards or the
            `BridgeError` the read raised. Missing until the first answer arrives.
    """

    DEFAULT_CSS = """
    ErrorsTab { padding: 0 1; }
    ErrorsTab #errors-buttons { height: 3; }
    ErrorsTab #errors-table { height: auto; max-height: 8; }
    ErrorsTab #errors-detail { height: 1fr; min-height: 3; padding-top: 1; }
    ErrorsTab #errors-card { height: auto; }
    ErrorsTab .note { color: $text-muted; }
    ErrorsTab .line { height: auto; }
    ErrorsTab .w-ok { color: $success; }
    ErrorsTab .w-warn { color: $warning; }
    ErrorsTab #run-panel {
        display: none;
        height: auto;
        border: round $primary;
        padding: 0 1;
        margin-bottom: 1;
    }
    ErrorsTab #run-panel.shown { display: block; }
    ErrorsTab #run-result { height: auto; }
    """

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge and the flow runner; nothing is read until `refresh_data`.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The flow runner (or a demo double).
        """
        super().__init__(id="errors")
        self.bridge = bridge
        self.flows = flows
        self.data: dict[str, Any] = {}
        self._inflight: set[str] = set()
        self._again: set[str] = set()
        self._rows: list[dict] = []
        self._shown: dict | None = None  # the card the detail area shows
        self.init_run()

    def compose(self) -> ComposeResult:
        """The Copy button, the table, the empty note, and the area of the run and the card."""
        with Horizontal(id="errors-buttons"):
            yield Button("Copy for Claude", id="errors-copy")
        yield Static(READING, id="errors-note", classes="note", markup=False)
        yield DataTable(id="errors-table", cursor_type="row", zebra_stripes=True)
        with VerticalScroll(id="errors-detail"):
            with Vertical(id="run-panel"):
                yield Static("", id="run-title", markup=False)
                yield Static("", id="run-steps", markup=False)
                yield Vertical(id="run-result")
            yield Vertical(id="errors-card")
            yield Button("Repair", id="repair")

    def on_mount(self) -> None:
        """Set up the table's columns; it stays hidden until there are rows."""
        table = self.query_one("#errors-table", DataTable)
        for label, width in COLUMNS:
            table.add_column(label, width=width)
        table.display = False
        self.query_one("#repair").display = False

    # ---- reading ------------------------------------------------------------------

    def refresh_data(self) -> None:
        """Read the cards again (a read still in flight runs once more when it ends)."""
        if "cards" in self._inflight:
            self._again.add("cards")
            return
        self._inflight.add("cards")
        self._read()

    @work(thread=True, group="errors-read")
    def _read(self) -> None:
        """Make the engine read off the event loop and hand the answer back."""
        try:
            value: Any = self.bridge.cards()
        except BridgeError as err:
            value = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            value = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):  # the app is closing
            self.app.call_from_thread(self._arrived, value)

    def _arrived(self, value: Any) -> None:
        """Take the answer (on the event loop), redraw, and tell the nav the count."""
        if not self.is_attached:
            return
        self._inflight.discard("cards")
        self.data["cards"] = value
        self._draw()
        failed = isinstance(value, BridgeError) or not isinstance(value, list)
        self.post_message(CountsChanged(errors=None if failed else len(self._rows)))
        if "cards" in self._again:
            self._again.discard("cards")
            self.refresh_data()

    # ---- drawing ------------------------------------------------------------------

    def _draw(self) -> None:
        # A read can land while the app closes and its widgets are already gone.
        if not self.query("#errors-table"):
            return
        try:
            self._draw_list()
        except Exception as exc:  # noqa: BLE001 - odd data shows a card, never a traceback
            self._rows = []
            self._show_card_only(broken_panel(exc))

    def _show_card_only(self, card_view: CardView) -> None:
        self.query_one("#errors-note", Static).update("")
        table = self.query_one("#errors-table", DataTable)
        table.clear()
        table.display = False
        self._fill_detail(None, card_view)

    def _fill_detail(self, card: dict | None, *widgets: Widget) -> None:
        """Put ``widgets`` in the detail area, with **Repair** when that can fix ``card``."""
        self._shown = card
        box = self.query_one("#errors-card")
        box.remove_children()
        box.mount(*widgets)
        source = card or {}  # from a file: a code or a flow in it needn't be text
        fixable = repair_helps(
            str(source.get("code")), str(source.get("flow")), source.get("repair")
        )
        self.query_one("#repair").display = fixable

    def _draw_list(self) -> None:
        value = self.data.get("cards")
        if isinstance(value, BridgeError):
            self._rows = []
            self._show_card_only(CardView(value.card))
            return
        if not isinstance(value, list):
            raise TypeError("cards is not a list")
        table = self.query_one("#errors-table", DataTable)
        rows = [c for c in value if isinstance(c, dict)]
        row = _same_card(self._rows, table.cursor_row, rows)
        self._rows = rows
        table.clear()
        table.display = bool(self._rows)
        self.query_one("#errors-note", Static).update(Text("" if self._rows else EMPTY_TEXT))
        for card in self._rows:
            ago = relative_time(card.get("at"), now=common.now())
            cells = (
                ago or one_line(card.get("at") or "", limit=14) or "—",
                one_line(card.get("code") or "", limit=CODE_LIMIT),
                one_line(card.get("summary") or "", limit=SUMMARY_LIMIT),
            )
            table.add_row(*(Text(cell) for cell in cells))
        if self._rows:
            table.move_cursor(row=row)
            self._show_detail(row)
        else:
            self._fill_detail(None)

    def _show_detail(self, row: int) -> bool:
        """Show the card at ``row`` in full, unless it is the one shown; True when it changed."""
        if not 0 <= row < len(self._rows) or self._rows[row] == self._shown:
            return False
        if not self.query("#errors-card"):
            return False
        card = self._rows[row]
        shown = {k: card.get(k) for k in ("code", "summary", "fix", "fix_command", "evidence")}
        widgets: list[Widget] = [CardView(shown)]
        flow = one_line(card.get("flow") or "", limit=30)
        if flow:
            widgets.append(Static(Text(f"From: {flow}"), classes="note", markup=False))
        self._fill_detail(card, *widgets)
        return True

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """The cursor moved: show that card in full, from the top of the detail area."""
        event.stop()
        # The table's own cursor: filling it again sends a message for its first row too.
        if self.is_attached and self._show_detail(event.data_table.cursor_row):
            self._scroll_to("#errors-card")

    def _scroll_to(self, selector: str) -> None:
        """Bring a part of the detail area to its top, once the area is laid out again."""

        def scroll() -> None:
            for part in self.query(selector):
                # `scroll_visible` would move the screen around the area too.
                area = self.query_one("#errors-detail")
                area.scroll_relative(y=part.region.y - area.region.y, animate=False)

        self.call_after_refresh(scroll)

    # ---- the repair ---------------------------------------------------------------

    def flow_started(self) -> None:
        """The panel opens above the card, which may be scrolled down to its button."""
        self._scroll_to("#run-panel")

    def flow_ended(self) -> None:
        """How it ended stands under the steps, out of sight on a small screen."""
        self._scroll_to("#run-result")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Copy for Claude, and a repair for the card shown."""
        event.stop()
        if event.button.id == "errors-copy":
            self.copy_for_claude()
        elif event.button.id == "repair":
            self.ask_to_repair()
