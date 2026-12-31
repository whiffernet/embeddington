"""Install screen 4, the receipt: what the install did, and what is waiting for you.

`DoneScreen` shows the run's receipt lines verbatim (each through `one_line`), the
changes left waiting for a person with a **Review** button each, the line saying how to
open the app again, and **Open the control center**, which dismisses the screen with
``"control"`` (the install flow then switches to the control center).

`WaitingItems` is the list of waiting changes, shared with the scoreboard's "your turn"
rows. **Review** opens `ReviewModal`; pressing Approve there is the person's approval.
After the modal closes the list re-reads each change's status from the engine, so a
change approved in another terminal shows as applied too.
"""

from __future__ import annotations

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import Screen
from textual.widgets import Button, Footer, Static

from installer.tui.bridge import BridgeError, one_line
from installer.tui.lifetime import still_here
from installer.tui.review import SAID_LIMIT, ReviewModal
from installer.tui.widgets import state_class, warning_views

DONE_HEADER = "She's a real graph, man."
OPEN_AGAIN = "Open this again any time: embeddington"
WAITING_HEADING = "Waiting for you"
NOTHING_WAITING = "Nothing waiting for you."
RECEIPT_LIMIT = 500
TITLE_LIMIT = 120
_RESOLVED = ("applied", "rejected")


def waiting_items(doc: dict | None) -> list[dict]:
    """The ``pending`` entries of a result document that can be reviewed.

    Args:
        doc: An ``install-result`` document (or None).

    Returns:
        ``[{"id", "title"}]`` for each entry with a text id; anything else is left out.
    """
    raw = (doc or {}).get("pending")
    if not isinstance(raw, list):
        return []
    items = []
    for entry in raw:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"]:
            items.append({"id": entry["id"], "title": entry.get("title") or entry["id"]})
    return items


def receipt_lines(doc: dict | None) -> list[str]:
    """The receipt's lines of a result document, for a screen with **Review** buttons.

    The engine's line about a waiting change names the terminal command that approves it.
    Next to a button for the same change that only sends people away, so it is left out.

    Args:
        doc: The ``--json`` document, or None.

    Returns:
        The other lines through `one_line`; empty when there are none.
    """
    raw = doc.get("receipt") if isinstance(doc, dict) else None
    if not isinstance(raw, list):
        return []
    commands = tuple(f" approve {item['id']}" for item in waiting_items(doc))
    kept = (text for text in raw if not str(text).endswith(commands))
    lines = (one_line(text, limit=RECEIPT_LIMIT) for text in kept)
    return [text for text in lines if text]


def lines_beside_cards(doc: dict, cards: list[dict]) -> list[str]:
    """The receipt's lines without the ones that ``cards``, shown next to them, say already.

    Args:
        doc: An ``install-result`` document.
        cards: The cards shown with it.

    Returns:
        The other lines.
    """
    told = ["Also failed in this run:"] if cards else []
    for card in cards:
        code, summary = card.get("code"), card.get("summary")
        told += [f"The run stopped: {code} {summary}", f"{code}: {summary}"]
        told.append(f"To fix it: {card.get('fix')}")
    said = {one_line(text, limit=RECEIPT_LIMIT) for text in told}
    return [text for text in receipt_lines(doc) if text not in said]


class WaitingItems(Vertical):
    """Changes waiting for a person: one row each, with **Review** first and a status word.

    Attributes:
        bridge: The engine bridge the review modal uses.
        items: ``{"id", "title", "status", "said"}`` per change; ``status`` starts ``pending``,
            and ``said`` is what the change said when it was applied here, or why it failed.
    """

    DEFAULT_CSS = """
    WaitingItems { height: auto; }
    WaitingItems .waiting-row { height: auto; }
    WaitingItems .waiting-row Button { margin-right: 2; }
    WaitingItems .waiting-title { width: 1fr; height: auto; padding-top: 1; }
    WaitingItems .waiting-word { width: 10; height: 1; padding-top: 1; text-style: bold; }
    WaitingItems .waiting-word.ok { color: $success; }
    WaitingItems .waiting-word.info { color: $primary; }
    WaitingItems .waiting-word.warn { color: $warning; }
    WaitingItems .waiting-word.bad { color: $error; }
    """

    class Changed(Message):
        """Posted when a change's status changed.

        Attributes:
            waiting_items: The list that changed.
        """

        def __init__(self, waiting_items: WaitingItems) -> None:
            """Carry the list.

            Args:
                waiting_items: The list that changed.
            """
            super().__init__()
            self.waiting_items = waiting_items

    def __init__(
        self, bridge, items: list[dict], *, prefix: str = "", take_focus: bool = False, **kwargs
    ) -> None:
        """Keep the changes to list.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            items: ``{"id", "title"}`` per change (see `waiting_items`).
            prefix: Words before each title, such as ``"Your turn: "``.
            take_focus: Move the focus to the first **Review** when the rows are there.
            **kwargs: Passed to `Vertical`.
        """
        super().__init__(**kwargs)
        self.bridge = bridge
        self.prefix = prefix
        self.take_focus = take_focus
        self.items = [{**item, "status": "pending", "said": ""} for item in items]

    @property
    def all_applied(self) -> bool:
        """Whether every change has been applied (true for an empty list)."""
        return all(item["status"] == "applied" for item in self.items)

    def compose(self) -> ComposeResult:
        """One row per change."""
        for i, item in enumerate(self.items):
            title = one_line(item["title"], limit=TITLE_LIMIT)
            with Horizontal(classes="waiting-row"):
                # First, not at the far edge: on a wide terminal nobody looks over there.
                yield Button("Review", id=f"review-{i}", variant="primary")
                yield Static(f"{self.prefix}{title}", classes="waiting-title", markup=False)
                yield Static("", id=f"word-{i}", classes="waiting-word", markup=False)

    def on_mount(self) -> None:
        """Take the focus from here: whoever mounts this can't know when the rows are built."""
        if self.take_focus and self.items:
            self.query_one("#review-0", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Review opens the review modal for that change."""
        button = event.button.id or ""
        if not button.startswith("review-"):
            return
        event.stop()
        index = int(button.removeprefix("review-"))
        pid = self.items[index]["id"]
        modal = ReviewModal(self.bridge, pid)
        self.app.push_screen(modal, lambda result: self._reviewed(index, result, modal.said))

    def _reviewed(self, index: int, result: str | None, said: str) -> None:
        if not still_here(self):
            return
        self.items[index]["said"] = said
        if result in _RESOLVED:
            self._set_status(index, result)
        self._read_statuses()  # whatever the modal said, ask the engine what is true now

    @work(thread=True, exclusive=True, group="waiting-statuses")
    def _read_statuses(self) -> None:
        """Read every proposal's status off the event loop."""
        try:
            proposals = self.bridge.pending(True)
        except BridgeError:
            return  # the modal's own answer stands
        statuses = {p.id: p.status for p in proposals}
        results = {p.id: one_line(p.result or "", limit=SAID_LIMIT) for p in proposals}
        self.app.call_from_thread(self._apply_statuses, statuses, results)

    def _apply_statuses(self, statuses: dict[str, str], results: dict[str, str]) -> None:
        if not still_here(self):
            return  # the screen closed before the read came back
        for index, item in enumerate(self.items):
            status = statuses.get(item["id"])
            if status is not None and status != item["status"]:
                if status == "failed":  # the review closed without a word of it
                    item["said"] = results.get(item["id"], "")
                self._set_status(index, status)

    def _set_status(self, index: int, status: str) -> None:
        item = self.items[index]
        item["status"] = status
        word = self.query_one(f"#word-{index}", Static)
        shown = "" if status == "pending" else one_line(status, limit=10)
        word.update(shown)
        word.set_classes(f"waiting-word {state_class(status)}")
        button = self.query_one(f"#review-{index}", Button)
        button.display = status == "pending"
        self.post_message(self.Changed(self))


class DoneScreen(Screen[str]):
    """The receipt: what the install did, what waits for you, and the way on.

    Dismisses with ``"control"`` when the person opens the control center.

    Attributes:
        doc: The run's ``install-result`` document.
    """

    DEFAULT_CSS = """
    #done-body { height: 1fr; padding: 0 1; }
    #done-body .receipt-line { height: auto; }
    #done-body .section-head { color: $secondary; text-style: bold; padding-top: 1; }
    #done-body #open-again { padding-top: 1; color: $text-muted; }
    #done-buttons { height: auto; padding: 0 1; }
    """

    def __init__(self, doc: dict | None, *, bridge=None) -> None:
        """Keep the result document.

        Args:
            doc: The ``install-result`` document (anything missing reads as empty).
            bridge: The bridge for the review modal; defaults to the app's.
        """
        super().__init__()
        self.doc = doc if isinstance(doc, dict) else {}
        self._bridge = bridge

    @property
    def bridge(self):
        """The bridge the review modal uses."""
        return self._bridge if self._bridge is not None else self.app.bridge

    def compose(self) -> ComposeResult:
        """The header, the receipt, what is waiting, and the button."""
        yield Static(DONE_HEADER, id="done-header", classes="header", markup=False)
        with VerticalScroll(id="done-body"):
            warnings = warning_views(self.doc)
            for text in lines_beside_cards(self.doc, [view.card for view in warnings]):
                yield Static(text, classes="receipt-line", markup=False)
            yield from warnings
            yield Static(WAITING_HEADING, classes="section-head", markup=False)
            items = waiting_items(self.doc)
            if items:
                yield WaitingItems(self.bridge, items, id="done-waiting")
            else:
                yield Static(NOTHING_WAITING, id="nothing-waiting", markup=False)
            yield Static(OPEN_AGAIN, id="open-again", markup=False)
        with Horizontal(id="done-buttons"):
            yield Button("Open the control center", id="control-center", variant="primary")
        yield Footer()

    def on_mount(self) -> None:
        """Start on the way on."""
        self.query_one("#control-center", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Open the control center."""
        if event.button.id == "control-center":
            event.stop()
            self.dismiss("control")
