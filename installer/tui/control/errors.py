"""The control center's Errors tab: the recent error cards, newest first, and one in full.

One engine read (``bridge.cards()``) in a thread worker. The table lists each card's age,
code and summary; the card under the cursor is shown in full below it, in a scrolling
area, so a long card never pushes the **Copy for Claude** button off a small screen. A
failed read shows its own error card in place of the list. Cards are untrusted text: they
are cleaned, shown as plain `Text` and never read as markup. Reads never pile up (a second
request while one is going only marks it to run once more), and a late answer after the tab
is gone changes nothing.

The tab posts `CountsChanged` so the nav label reads ``Errors (N)``.
"""

from __future__ import annotations

import contextlib
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Static

from installer.tui.bridge import BridgeError, clean, one_line
from installer.tui.control import common
from installer.tui.control.common import (
    CountsChanged,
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


class ErrorsTab(Vertical):
    """Errors: the recent error cards and the selected one in full.

    Attributes:
        bridge: The engine bridge (or the demo's double).
        flows: The flow runner (unused here; every tab is built the same way).
        data: The latest answer by source name (``cards``): the list of cards or the
            `BridgeError` the read raised. Missing until the first answer arrives.
    """

    DEFAULT_CSS = """
    ErrorsTab { padding: 0 1; }
    ErrorsTab #errors-buttons { height: 3; }
    ErrorsTab #errors-table { height: auto; max-height: 8; }
    ErrorsTab #errors-detail { height: 1fr; min-height: 3; padding-top: 1; }
    ErrorsTab .note { color: $text-muted; }
    """

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge; nothing is read until `refresh_data`.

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
        self._shown = -1  # the row whose card the detail area shows

    def compose(self) -> ComposeResult:
        """The Copy button, the table, the empty note and the detail area."""
        with Horizontal(id="errors-buttons"):
            yield Button("Copy for Claude", id="errors-copy")
        yield Static(READING, id="errors-note", classes="note", markup=False)
        yield DataTable(id="errors-table", cursor_type="row", zebra_stripes=True)
        yield VerticalScroll(id="errors-detail")

    def on_mount(self) -> None:
        """Set up the table's columns; it stays hidden until there are rows."""
        table = self.query_one("#errors-table", DataTable)
        for label, width in COLUMNS:
            table.add_column(label, width=width)
        table.display = False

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
        self._shown = -1
        detail = self.query_one("#errors-detail")
        detail.remove_children()
        detail.mount(card_view)

    def _draw_list(self) -> None:
        value = self.data.get("cards")
        if isinstance(value, BridgeError):
            self._rows = []
            self._show_card_only(CardView(value.card))
            return
        if not isinstance(value, list):
            raise TypeError("cards is not a list")
        self._rows = [c for c in value if isinstance(c, dict)]
        table = self.query_one("#errors-table", DataTable)
        keep = table.cursor_row if table.row_count else 0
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
        self._shown = -1
        if self._rows:
            row = min(keep, len(self._rows) - 1)
            table.move_cursor(row=row)
            self._show_detail(row)
        else:
            self.query_one("#errors-detail").remove_children()

    def _show_detail(self, row: int) -> None:
        """Show the card at ``row`` in full (once; the cursor moving to it again is free)."""
        if row == self._shown or not 0 <= row < len(self._rows):
            return
        detail = self.query("#errors-detail")
        if not detail:
            return
        self._shown = row
        box = detail.first()
        box.remove_children()
        card = self._rows[row]
        shown = {k: card.get(k) for k in ("code", "summary", "fix", "fix_command", "evidence")}
        extra = []
        flow = one_line(card.get("flow") or "", limit=30)
        if flow:
            extra.append(Static(Text(f"From: {flow}"), classes="note", markup=False))
        box.mount(CardView(shown), *extra)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """The cursor moved: show that card in full."""
        event.stop()
        if self.is_attached:
            self._show_detail(event.cursor_row)

    # ---- copy for Claude ----------------------------------------------------------

    def copy_for_claude(self) -> None:
        """Write the debug bundle off the event loop, then copy its text."""
        self._copy_bundle()

    @work(thread=True, exclusive=True, group="errors-bundle")
    def _copy_bundle(self) -> None:
        try:
            path, text = self.bridge.bundle()
        except BridgeError as err:
            card = err.card
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            card = unexpected_card(exc)
        else:
            with contextlib.suppress(RuntimeError):
                self.app.call_from_thread(self._bundle_ready, path, text)
            return
        with contextlib.suppress(RuntimeError):
            self.app.call_from_thread(self._bundle_failed, card)

    def _bundle_ready(self, path, text: str) -> None:
        if not self.is_attached:
            return
        self.app.copy_to_clipboard(text)
        self.app.notify(
            f"Debug bundle saved to {clean(str(path))} and copied for Claude.", markup=False
        )

    def _bundle_failed(self, card: dict) -> None:
        if not self.is_attached:
            return
        code, summary = clean(card.get("code") or ""), clean(card.get("summary") or "")
        self.app.notify(
            f"The debug bundle couldn't be made: {code} {summary}", severity="error", markup=False
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Copy for Claude."""
        event.stop()
        if event.button.id == "errors-copy":
            self.copy_for_claude()
