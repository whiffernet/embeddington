"""The control center's Pending tab: the changes waiting for a person.

One engine read (``bridge.pending()``) in a thread worker, with a **Show resolved** switch
that also lists applied, rejected, failed and withdrawn changes, each with its status word.
The table lists each change's title, who proposed it, when and why; the one under the
cursor is shown in full below, in a scrolling area, so a long list or a long reason never
pushes the buttons off a small screen.

**Review** (or Enter on a row) opens the `ReviewModal`, which is the only way a change is
approved: this tab never approves anything itself. **Reject** drops the waiting change
through ``bridge.reject``. After a review closes, or a reject ends, the list and every
tab's counts are read again (the nav label reads ``Pending (N)`` while N changes wait).

A failed read shows its own error card in place of the list. Proposal text (titles, who,
why, results) is untrusted: it is cleaned, shown as plain `Text` and never read as markup.
Every worker result first checks the tab is still attached.
"""

from __future__ import annotations

import contextlib
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Static, Switch

from installer.tui.bridge import BridgeError, one_line
from installer.tui.control import common
from installer.tui.control.common import (
    CountsChanged,
    FlowFinished,
    broken_panel,
    relative_time,
    unexpected_card,
)
from installer.tui.review import ReviewModal
from installer.tui.widgets import CardView

EMPTY_TEXT = "Nothing waiting for you."
READING = "Reading…"
WAITING = "pending"  # the engine's status word for a change nobody has decided yet
# Column widths: they fit 80 columns; the detail area under the table has the full text.
WIDTHS = {"title": 22, "who": 12, "when": 14, "why": 18}
RESOLVED_WIDTHS = {"title": 18, "who": 10, "when": 14, "why": 8, "status": 9}


def proposal_title(proposal: Any) -> str:
    """The proposal's own title (its preview's), else its kind; always one clean line.

    Args:
        proposal: A `Proposal` (any shape: it comes from files).

    Returns:
        The title, cleaned.
    """
    preview = getattr(proposal, "preview", None)
    title = preview.get("title") if isinstance(preview, dict) else None
    return one_line(title or getattr(proposal, "kind", "") or "a change", limit=200)


class PendingTab(Vertical):
    """Pending: the changes waiting for review, and (on request) the decided ones.

    Attributes:
        bridge: The engine bridge (or the demo's double).
        flows: The flow runner (unused here; every tab is built the same way).
        data: The latest answer by source name (``pending``): the proposals or the
            `BridgeError` the read raised. Missing until the first answer arrives.
    """

    DEFAULT_CSS = """
    PendingTab { padding: 0 1; }
    PendingTab #pending-buttons { height: 3; }
    PendingTab #pending-buttons Button { margin-right: 1; }
    PendingTab #resolved-label { padding: 1 1 0 2; }
    PendingTab #pending-table { height: auto; max-height: 8; }
    PendingTab #pending-detail { height: 1fr; min-height: 3; padding-top: 1; }
    PendingTab #pending-action-card { height: auto; max-height: 8; }
    PendingTab .note { color: $text-muted; }
    PendingTab .line { height: auto; }
    """

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge; nothing is read until `refresh_data`.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The flow runner (or a demo double).
        """
        super().__init__(id="pending")
        self.bridge = bridge
        self.flows = flows
        self.data: dict[str, Any] = {}
        self._inflight: set[str] = set()
        self._again: set[str] = set()
        self._rows: list[Any] = []
        self._resolved = False  # what the last answer was read with
        self._reviewing = False
        self._busy = False  # a reject is running
        self._shown: str | None = None  # the proposal whose detail is drawn

    def compose(self) -> ComposeResult:
        """The buttons and switch, the table, the note and the detail area."""
        with Horizontal(id="pending-buttons"):
            yield Button("Review", id="review", variant="primary", disabled=True)
            yield Button("Reject", id="reject", variant="error", disabled=True)
            yield Static("Show resolved", id="resolved-label", markup=False)
            yield Switch(False, id="show-resolved", animate=False)
        yield Vertical(id="pending-action-card")
        yield Static(READING, id="pending-note", classes="note", markup=False)
        yield DataTable(id="pending-table", cursor_type="row", zebra_stripes=True)
        yield VerticalScroll(id="pending-detail")

    def on_mount(self) -> None:
        """The table stays hidden until there are rows."""
        self.query_one("#pending-table", DataTable).display = False

    # ---- reading ------------------------------------------------------------------

    def refresh_data(self) -> None:
        """Read the list again (a read still in flight runs once more when it ends)."""
        if "pending" in self._inflight:
            self._again.add("pending")
            return
        self._inflight.add("pending")
        self._read(self.query_one("#show-resolved", Switch).value)

    @work(thread=True, group="pending-read")
    def _read(self, include_resolved: bool) -> None:
        """Make the engine read off the event loop and hand the answer back."""
        try:
            value: Any = self.bridge.pending(include_resolved)
        except BridgeError as err:
            value = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            value = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):  # the app is closing
            self.app.call_from_thread(self._arrived, value, include_resolved)

    def _arrived(self, value: Any, include_resolved: bool) -> None:
        """Take the answer (on the event loop), redraw, and tell the nav how many wait."""
        if not self.is_attached:
            return
        self._inflight.discard("pending")
        self.data["pending"] = value
        self._resolved = include_resolved
        self._draw()
        failed = isinstance(value, BridgeError) or not isinstance(value, list)
        waiting = 0 if failed else sum(getattr(p, "status", None) == WAITING for p in value)
        self.post_message(CountsChanged(pending=None if failed else waiting))
        if "pending" not in self._again and include_resolved != self._switch_value():
            self._again.add("pending")  # the switch moved while this read was going
        if "pending" in self._again:
            self._again.discard("pending")
            self.refresh_data()

    def _switch_value(self) -> bool:
        switches = self.query("#show-resolved")
        return bool(switches.first(Switch).value) if switches else self._resolved

    # ---- drawing ------------------------------------------------------------------

    def _draw(self) -> None:
        # A read can land while the app closes and its widgets are already gone.
        if not self.query("#pending-table"):
            return
        try:
            self._draw_list()
        except Exception as exc:  # noqa: BLE001 - odd data shows a card, never a traceback
            self._rows = []
            self._show_card_only(broken_panel(exc))
        self._buttons()

    def _show_card_only(self, card_view: CardView) -> None:
        self.query_one("#pending-note", Static).update("")
        table = self.query_one("#pending-table", DataTable)
        table.clear()
        table.display = False
        self._shown = None
        detail = self.query_one("#pending-detail")
        detail.remove_children()
        detail.mount(card_view)

    def _draw_list(self) -> None:
        value = self.data.get("pending")
        if isinstance(value, BridgeError):
            self._rows = []
            self._show_card_only(CardView(value.card))
            return
        if not isinstance(value, list):
            raise TypeError("pending is not a list")
        self._rows = list(value)
        table = self.query_one("#pending-table", DataTable)
        keep = self._shown
        widths = RESOLVED_WIDTHS if self._resolved else WIDTHS
        table.clear(columns=True)  # the Status column is there only while resolved ones show
        for label, key in (
            ("Change", "title"),
            ("Proposed by", "who"),
            ("When", "when"),
            ("Why", "why"),
            ("Status", "status"),
        ):
            if key in widths:
                table.add_column(label, width=widths[key])
        table.display = bool(self._rows)
        self.query_one("#pending-note", Static).update(Text("" if self._rows else EMPTY_TEXT))
        for index, proposal in enumerate(self._rows):
            ago = relative_time(getattr(proposal, "proposed_at", None), now=common.now())
            cells = {
                "title": proposal_title(proposal),
                "who": getattr(proposal, "proposed_by", "") or "someone",
                "when": ago or "—",
                "why": getattr(proposal, "why", "") or "",
                "status": getattr(proposal, "status", "") or "",
            }
            table.add_row(
                *(Text(one_line(cells[key], limit=width)) for key, width in widths.items()),
                key=str(index),
            )
        self._shown = None
        detail = self.query_one("#pending-detail")
        detail.remove_children()
        if not self._rows:
            return
        row = next((i for i, p in enumerate(self._rows) if getattr(p, "id", None) == keep), 0)
        table.move_cursor(row=row)
        self._show_detail(row)

    def _show_detail(self, row: int) -> None:
        """Show the change at ``row`` in full: title, who, when, why, status and result."""
        if not 0 <= row < len(self._rows):
            return
        proposal = self._rows[row]
        pid = getattr(proposal, "id", None)
        detail = self.query("#pending-detail")
        if not detail or pid is None or pid == self._shown:
            return
        self._shown = pid
        lines = [
            proposal_title(proposal),
            f"Proposed by {one_line(getattr(proposal, 'proposed_by', '') or 'someone', limit=60)}",
        ]
        when = relative_time(getattr(proposal, "proposed_at", None), now=common.now())
        if when:
            lines[-1] += f", {when}"
        why = one_line(getattr(proposal, "why", "") or "", limit=300)
        if why:
            lines.append(f"Why: {why}")
        status = one_line(getattr(proposal, "status", "") or "", limit=20)
        if status and status != WAITING:
            result = one_line(getattr(proposal, "result", "") or "", limit=200)
            lines.append(f"Status: {status}" + (f" ({result})" if result else ""))
        box = detail.first()
        box.remove_children()
        box.mount(Static(Text("\n".join(lines)), classes="line", markup=False))

    def _buttons(self) -> None:
        """Review and Reject work on a waiting change, and not while a reject runs."""
        waiting = self._selected_waiting() is not None and not self._busy
        for button in self.query("#review, #reject"):
            button.disabled = not waiting

    def _selected_waiting(self) -> Any | None:
        tables = self.query("#pending-table")
        if not tables or not self._rows:
            return None
        row = tables.first(DataTable).cursor_row
        proposal = self._rows[row] if 0 <= row < len(self._rows) else None
        if proposal is not None and getattr(proposal, "status", None) == WAITING:
            return proposal
        return None

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """The cursor moved: show that change in full and set the buttons."""
        event.stop()
        if self.is_attached:
            self._show_detail(event.cursor_row)
            self._buttons()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Enter on a row reviews it."""
        event.stop()
        self._review()

    def on_switch_changed(self, event: Switch.Changed) -> None:
        """Show resolved was flipped: read the list again with it."""
        event.stop()
        if event.switch.id == "show-resolved":
            self.refresh_data()

    # ---- review and reject --------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Review opens the modal; Reject drops the waiting change."""
        event.stop()
        if event.button.id == "review":
            self._review()
        elif event.button.id == "reject":
            self._reject()

    def _review(self) -> None:
        """Open the review modal for the selected waiting change (on Not now, R10)."""
        proposal = self._selected_waiting()
        if proposal is None or self._reviewing or self._busy or not self.is_attached:
            return
        self._reviewing = True
        self.query_one("#pending-action-card").remove_children()
        self.app.push_screen(ReviewModal(self.bridge, proposal.id), self._review_closed)

    def _review_closed(self, result: str | None) -> None:
        """The review closed: read again, and tell the other tabs when something was decided."""
        self._reviewing = False
        if not self.is_attached:
            return
        self.refresh_data()
        if result is not None:
            self.post_message(FlowFinished("review"))

    def _reject(self) -> None:
        proposal = self._selected_waiting()
        if proposal is None or self._busy or self._reviewing or not self.is_attached:
            return
        self._busy = True
        self.query_one("#pending-action-card").remove_children()
        self._buttons()
        self._do_reject(proposal.id)

    @work(thread=True, group="pending-reject")
    def _do_reject(self, proposal_id: str) -> None:
        """Make the engine write off the event loop and hand the outcome back."""
        try:
            self.bridge.reject(proposal_id)
            outcome: BridgeError | None = None
        except BridgeError as err:
            outcome = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            outcome = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):
            self.app.call_from_thread(self._rejected, outcome)

    def _rejected(self, outcome: BridgeError | None) -> None:
        """The engine answered: show a card, or read again and tell the other tabs."""
        self._busy = False
        if not self.is_attached:
            return
        if outcome is not None:
            slot = self.query("#pending-action-card")
            if slot:
                slot.first().mount(CardView(outcome.card))
        else:
            self.post_message(FlowFinished("review"))
        self.refresh_data()
        self._buttons()
