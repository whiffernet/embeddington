"""The window before an uninstall: what there is, and how it goes on from here.

It lists what ``embeddington uninstall`` lists (`Bridge.uninstall_list`) and removes nothing.
**Close the app and go on** ends the app, and the command asks every question in the terminal.
The window says at once that it is reading. The way on opens when the list is there, or when it
couldn't be read: the command looks again anyway.

All text from the engine is untrusted: cleaned, shown as plain `Text`, never read as markup.
"""

from __future__ import annotations

import contextlib
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, Static

from installer.tui.bridge import BridgeError, one_line
from installer.tui.control.common import WHOLE, _Question, broken_panel, unexpected_card
from installer.tui.lifetime import still_here
from installer.tui.widgets import CardView, StateWord

TITLE = "Uninstall embeddington?"
READING = "Looking at what is on this computer…"
NOTHING_YET = "Nothing is removed yet."
NEXT = (
    f"{NOTHING_YET} The app closes, and the terminal asks before it removes anything. Enter keeps "
    "it; your data and the folder go only when you type delete."
)
NEXT_UNREAD = (
    f"{NOTHING_YET} The app closes, and the terminal looks again and asks before it removes "
    "anything. Enter keeps it; your data and the folder go only when you type delete."
)
TEXT_LIMIT = 300
TONES = {"data": "bad", "safe": "ok", "info": "note"}


class UninstallScreen(_Question):
    """Show what embeddington has here; True for closing the app and going on."""

    DEFAULT_CSS = """
    UninstallScreen { align: center middle; }
    #uninstall-ask {
        width: 95%;
        max-width: 100;
        height: 90%;
        max-height: 32;
        border: round $error;
        background: $surface;
        padding: 0 1;
    }
    #uninstall-ask .ask-title { text-style: bold; padding-bottom: 1; }
    #uninstall-list { height: 1fr; }
    #uninstall-list .uninstall-row { height: auto; }
    #uninstall-list .uninstall-row StateWord { margin-right: 1; }
    #uninstall-list .item { width: 1fr; height: auto; }
    #uninstall-list .w-warn { color: $warning; padding-bottom: 1; }
    #uninstall-next { height: auto; padding-top: 1; }
    #uninstall-buttons { height: auto; padding-top: 1; }
    #uninstall-buttons Button { margin-right: 2; }
    """

    # The selection stays on the buttons, so the list moves without having it.
    BINDINGS = [
        Binding("up", "move_list('up')", show=False),
        Binding("down", "move_list('down')", show=False),
        Binding("pageup", "move_list('page_up')", show=False),
        Binding("pagedown", "move_list('page_down')", show=False),
    ]

    def __init__(self, bridge) -> None:
        """Keep the bridge; the list is read once the window is up.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
        """
        super().__init__()
        self.bridge = bridge

    def compose(self) -> ComposeResult:
        """The list, what happens next, and the two ways out."""
        with Vertical(id="uninstall-ask"):
            yield Static(TITLE, classes="ask-title", markup=False)
            with VerticalScroll(id="uninstall-list"):
                yield Static(READING, markup=False)
            yield Static(NOTHING_YET, id="uninstall-next", markup=False)
            with Horizontal(id="uninstall-buttons"):
                yield Button("Close the app and go on", id="yes", variant="error", disabled=True)
                yield Button("Keep embeddington", id="no", variant="primary")

    def on_mount(self) -> None:
        """Read the list."""
        self._read()

    @work(thread=True, group="uninstall-read")
    def _read(self) -> None:
        try:
            value: Any = self.bridge.uninstall_list()
        except BridgeError as err:
            value = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            value = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):  # the app is closing
            self.app.call_from_thread(self._arrived, value)

    def _arrived(self, value: Any) -> None:
        """Show the list, or the card that says why there is none; either way it can go on."""
        if not still_here(self):
            return
        text = NEXT_UNREAD
        if isinstance(value, BridgeError):
            shown: list[Widget] = [CardView(value.card)]
        else:
            try:
                shown, text = self._rows(value), NEXT
            except Exception as exc:  # noqa: BLE001 - odd data shows a card, never a traceback
                shown = [broken_panel(exc)]
        listing = self.query_one("#uninstall-list")
        listing.remove_children()
        listing.mount(*shown)
        self.query_one("#uninstall-next", Static).update(text)
        self.query_one("#yes", Button).disabled = False

    @staticmethod
    def _rows(found: dict) -> list[Widget]:
        """What couldn't be read, then a row for each item, as the command prints them."""
        rows: list[Widget] = [
            Static(Text(one_line(said, limit=WHOLE)), classes="w-warn", markup=False)
            for said in found["unseen"]
        ]
        for item in found["items"]:
            text = one_line(f"{item['label']} ({item['detail']})", limit=TEXT_LIMIT)
            rows.append(
                Horizontal(
                    StateWord(item["word"], tone=TONES[item["kind"]]),
                    Static(Text(text), classes="item", markup=False),
                    classes="uninstall-row",
                )
            )
        return rows

    def action_move_list(self, how: str) -> None:
        """Move the list while the selection stays where it is.

        Args:
            how: ``up``, ``down``, ``page_up`` or ``page_down``.
        """
        getattr(self.query_one("#uninstall-list"), f"scroll_{how}")(animate=False)
