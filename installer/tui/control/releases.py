"""The control center's Releases tab: what the install holds, what it could add, and the actions.

Four engine reads, each in a thread worker of its own (a read that fails shows its error card
in place of what it feeds and never blanks the rest):

- ``bridge.status()["releases"]``: ``held`` (the held names) and ``default``;
- ``bridge.metrics()["graph"]``: each held release's ``points`` and ``entities``;
- ``bridge.offered_releases()``: what the index offers, with each release's ``download`` and
  ``disk`` estimate (an `Offered`); its failure is the feed's own card, never an empty list;
- ``bridge.release_state()``: the kind of ``install`` the engine says this is, and each held
  release's ``mode`` (``pinned`` or ``follow-current``) and ``last_update``.

The **Held** table lists name, the words ``default`` and ``pinned``, points, entities, the
index's disk estimate (``~``) and when it last updated. The **Offered, not held** table lists
the rest, with their sizes. Every action runs the CLI twin through the flow runner, one run at
a time, and holds no release logic of its own:

- **Add…** (the selected offered row): ``releases add NAME --yes --json``;
- **Drop…** (the selected held row): first ``releases drop NAME --dry-run --json``; its answer
  opens a confirm modal with the engine's own preview lines, and **Continue to review** runs
  ``releases drop NAME --yes --json``;
- **Set default**: ``releases default NAME --yes --json``;
- **Pin** / **Unpin** (one button, its label follows the row): ``releases pin NAME [--off]
  --yes --json``;
- **Migrate** (shown only when ``release_state()["install"]`` is ``single-release``):
  ``releases migrate --yes --json``.

The ``--json`` documents (``installer/engine/release_verbs.py``) are ``kind: "release-change"``;
the tab reads ``proposal_id`` (the pending id of a queued change, exit 3), ``route`` (for a dry
run), ``result`` (the engine's own line), ``warnings`` and ``preview`` (its ``title``, ``after``
and ``before``); a failure is ``error`` (one card:
``code``, ``summary``, ``fix``), which `flow_card` turns into the card shown. A result with exit 3
and a ``proposal_id`` opens `ReviewModal` for it; this tab never approves or rejects anything:
the person does that in the review. Any other non-zero exit shows the engine's card.

Every worker result and callback first checks the tab is still attached, and a late answer
for a panel that is gone is dropped quietly. Names, sizes and every line from the engine are
untrusted: cleaned, shown as plain `Text`, never read as markup.
"""

from __future__ import annotations

import contextlib
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, DataTable, Static

from installer.tui.bridge import BridgeError, Offered, clean, human_size, one_line, status_words
from installer.tui.control import common
from installer.tui.control.common import (
    FlowRunMixin,
    broken_panel,
    count,
    flow_card,
    read_after_review,
    relative_time,
    unexpected_card,
)
from installer.tui.review import ReviewModal
from installer.tui.widgets import CardView

READING = "Reading…"
SOURCES = ("status", "metrics", "offered", "state")
# source -> the bridge method that reads it
METHODS = {
    "status": "status",
    "metrics": "metrics",
    "offered": "offered_releases",
    "state": "release_state",
}
NO_HELD = "No release is held yet."
SINGLE_NOTE = (
    "This install holds the single-release corpus. To choose releases, move it to "
    "per-release feeds first: use Migrate."
)
NOTHING_TO_ADD = "Every release the index offers is already held."
DATA_GONE = "The data of {names} is gone from your stores. Repair, on Home, downloads it again."
FOLLOWS_CURRENT = "Searches follow the current release."
REVIEW_NOTE = "Review the change in the window that opened."
CONFIRM_LABEL = "Continue to review"
CANCEL_LABEL = "Cancel"
HELD_COLUMNS = (
    ("Release", 10),
    ("Marks", 16),
    ("Points", 8),
    ("Entities", 8),
    ("Disk", 8),
    ("Last update", 12),
)
OFFERED_COLUMNS = (("Release", 12), ("Status", 28), ("Download", 10), ("On disk", 10))
UNKNOWN = "—"
SINGLE_RELEASE = "single-release"
HELD_UNKNOWN = "Which releases are held isn't known, so none are offered to add."


def drop_question(name: str) -> str:
    """The confirm modal's heading for a drop.

    Args:
        name: The release (cleaned here).

    Returns:
        ``Drop NAME?``. What the drop removes is the engine's own preview, shown under it.
    """
    return f"Drop {one_line(name, limit=40)}?"


class DropConfirm(ModalScreen[bool]):
    """Show what a drop would remove and ask before it is queued; True is Continue.

    It starts on Cancel: a stray Enter never queues a drop. The drop itself still waits in
    Pending, where the person approves it in the review.
    """

    # As the window's own first selection, not from `on_mount`: that comes a moment later, and
    # until then Textual has the first control selected, which is the list of what goes.
    AUTO_FOCUS = "#cancel"

    BINDINGS = [Binding("escape", "cancel", CANCEL_LABEL)]

    DEFAULT_CSS = """
    DropConfirm { align: center middle; }
    #drop-confirm {
        width: 70;
        max-width: 95%;
        height: auto;
        max-height: 90%;
        border: round $warning;
        background: $surface;
        padding: 0 1;
    }
    #drop-lines { height: auto; max-height: 10; padding-top: 1; }
    #drop-buttons { height: auto; padding-top: 1; }
    #drop-buttons Button { margin-right: 2; }
    """

    def __init__(self, question: str, lines: list[str]) -> None:
        """Keep what the modal says.

        Args:
            question: The heading (`drop_question`).
            lines: The engine's own dry-run preview lines (its ``after``, then its ``before``),
                one line each and verbatim: no number here is computed by the app.
        """
        super().__init__()
        self._question = question
        self._lines = lines

    def compose(self) -> ComposeResult:
        """The question, the engine's lines and the two buttons."""
        with Vertical(id="drop-confirm"):
            yield Static(Text(self._question), id="drop-question", markup=False)
            with VerticalScroll(id="drop-lines"):
                for text in self._lines:
                    yield Static(Text(f"• {text}"), classes="line", markup=False)
            with Horizontal(id="drop-buttons"):
                yield Button(CONFIRM_LABEL, id="continue", variant="warning")
                yield Button(CANCEL_LABEL, id="cancel", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Continue to review, or cancel."""
        event.stop()
        self.dismiss(event.button.id == "continue")

    def action_cancel(self) -> None:
        """Escape cancels."""
        self.dismiss(False)


def _document(value: Any, name: str) -> dict | BridgeError | None:
    """``value`` when it is a document or the read's error; None before it arrives."""
    if value is None or isinstance(value, BridgeError):
        return value
    if not isinstance(value, dict):
        raise TypeError(f"{name} is not a document")
    return value


class ReleasesTab(FlowRunMixin, VerticalScroll):
    """Releases: held and offered releases, and Add, Drop, Set default, Pin and Migrate.

    Attributes:
        bridge: The engine bridge (or the demo's double).
        flows: The flow runner (or the demo's double).
        data: Each read's latest answer by source name (``status``, ``metrics``,
            ``offered``, ``state``): the engine's value or the `BridgeError` it raised. A
            source is missing until its first answer arrives.
    """

    DEFAULT_CSS = """
    ReleasesTab { padding: 0 1; }
    ReleasesTab Vertical, ReleasesTab Horizontal { height: auto; }
    ReleasesTab .panel { height: auto; border: round $primary; padding: 0 1; margin-bottom: 1; }
    ReleasesTab .line { height: auto; }
    ReleasesTab .w-ok { color: $success; }
    ReleasesTab .w-warn { color: $warning; }
    ReleasesTab .w-bad { color: $error; }
    ReleasesTab .note { color: $text-muted; height: auto; }
    ReleasesTab DataTable { height: auto; max-height: 8; }
    ReleasesTab #release-buttons { height: auto; margin-bottom: 1; }
    ReleasesTab #release-buttons Button { margin-right: 1; }
    ReleasesTab #run-panel { display: none; }
    ReleasesTab #run-panel.shown { display: block; }
    """

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge and the flow runner; nothing is read until `refresh_data`.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The `installer.tui.flows.FlowRunner` (or a demo double).
        """
        super().__init__(id="releases")
        self.bridge = bridge
        self.flows = flows
        self.data: dict[str, Any] = {}
        self._inflight: set[str] = set()
        self._again: set[str] = set()
        self._held: list[str] = []  # the held names, in table order
        self._offered: list[Offered] = []  # the rows of the offered-not-held table
        self._action: tuple[str, str | None] | None = None  # what the run in flight is
        self._review_id: str | None = None  # the change the run queued
        self._confirm: tuple[str, dict] | None = None  # a drop's name and its dry-run document
        self._reviewing = False
        self._skip_offered = False  # the next refresh leaves the index read alone
        self._asking = False
        self._asked: str | None = None  # the release the open drop question is about
        self.init_run()

    # ---- layout -------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        """The held panel, the offered panel, the buttons and the run panel."""
        held = Vertical(
            Static(READING, id="held-note", classes="note", markup=False),
            DataTable(id="held-table", cursor_type="row", zebra_stripes=True),
            Vertical(id="held-extra"),
            id="panel-held",
            classes="panel",
        )
        held.border_title = "Held"
        yield held
        offered = Vertical(
            Static(READING, id="offered-note", classes="note", markup=False),
            DataTable(id="offered-table", cursor_type="row", zebra_stripes=True),
            Vertical(id="offered-extra"),
            id="panel-offered",
            classes="panel",
        )
        offered.border_title = "Offered, not held"
        yield offered
        with Horizontal(id="release-buttons"):
            yield Button("Add…", id="add", variant="primary", disabled=True)
            yield Button("Drop…", id="drop", variant="error", disabled=True)
            yield Button("Set default", id="default", disabled=True)
            yield Button("Pin", id="pin", disabled=True)
            migrate = Button("Migrate", id="migrate")
            migrate.display = False
            yield migrate
        run = Vertical(id="run-panel", classes="panel")
        run.border_title = "Releases"
        with run:
            yield Static("", id="run-title", markup=False)
            yield Static("", id="run-steps", markup=False)
            yield Vertical(id="run-result")

    def on_mount(self) -> None:
        """Set the tables' columns; they stay hidden until there are rows."""
        for table_id, columns in (("held-table", HELD_COLUMNS), ("offered-table", OFFERED_COLUMNS)):
            table = self.query_one(f"#{table_id}", DataTable)
            for label, width in columns:
                table.add_column(label, width=width)
            table.display = False

    # ---- reading ------------------------------------------------------------------

    def refresh_data(self) -> None:
        """Read everything again (a read still in flight runs once more when it ends)."""
        skip, self._skip_offered = self._skip_offered, False
        for source in SOURCES:
            if source == "offered" and skip:
                continue  # a pin, a default or a dry run changes nothing the index offers
            self._request(source)

    def _request(self, source: str) -> None:
        if source in self._inflight:
            self._again.add(source)
            return
        self._inflight.add(source)
        self._read(source)

    @work(thread=True, group="releases-read")
    def _read(self, source: str) -> None:
        """Make one engine read off the event loop and hand the answer back."""
        try:
            value = getattr(self.bridge, METHODS[source])()
        except BridgeError as err:
            value = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            value = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):  # the app is closing
            self.app.call_from_thread(self._arrived, source, value)

    def _arrived(self, source: str, value: Any) -> None:
        """Take one answer (on the event loop) and redraw."""
        if not self.is_attached:
            return
        self._inflight.discard(source)
        self.data[source] = value
        self._draw()
        if source in self._again:
            self._again.discard(source)
            self._request(source)

    # ---- what the answers say -----------------------------------------------------

    def _releases(self) -> dict | BridgeError | None:
        """``status["releases"]``: the section, its read's error, or None when absent."""
        status = _document(self.data.get("status"), "status")
        if status is None or isinstance(status, BridgeError):
            return status
        section = status.get("releases")
        return section if isinstance(section, dict) else None

    def _counts(self) -> dict[Any, dict]:
        """Each graph row of the metrics by its release name (None for a single-release one)."""
        metrics = _document(self.data.get("metrics"), "metrics")
        graph = metrics.get("graph") if isinstance(metrics, dict) else None
        rows = [row for row in (graph if isinstance(graph, list) else []) if isinstance(row, dict)]
        return {row.get("release"): row for row in rows}

    def _install(self) -> str | None:
        """The install kind the engine reports (``releases``, ``single-release``, ``none``).

        None until the release-state read answers, and when it failed.
        """
        state = _document(self.data.get("state"), "state")
        kind = state.get("install") if isinstance(state, dict) else None
        return kind if isinstance(kind, str) else None

    def _is_single(self) -> bool:
        """Whether the engine says this is a single-release install (what Migrate is for)."""
        return self._install() == SINGLE_RELEASE

    def _state_known(self) -> bool:
        """Whether the release-state read answered (modes and last updates can be trusted)."""
        return isinstance(_document(self.data.get("state"), "state"), dict)

    def _held_names(self) -> list[str] | None:
        """The held names, or None when the status doesn't say."""
        section = self._releases()
        held = section.get("held") if isinstance(section, dict) else None
        if not isinstance(held, list):
            return None
        return [name for name in held if isinstance(name, str)]

    def _record(self, name: str) -> dict:
        """What the release record says about one held release (empty when it says nothing)."""
        state = _document(self.data.get("state"), "state")
        held = state.get("held") if isinstance(state, dict) else None
        found = held.get(name) if isinstance(held, dict) else None
        return found if isinstance(found, dict) else {}

    def _default(self) -> str | None:
        section = self._releases()
        value = section.get("default") if isinstance(section, dict) else None
        return value if isinstance(value, str) else None

    def _is_pinned(self, name: str) -> bool:
        return self._record(name).get("mode") == "pinned"

    def _offer_for(self, name: str) -> Offered | None:
        offered = self.data.get("offered")
        if not isinstance(offered, list):
            return None
        return next((o for o in offered if getattr(o, "name", None) == name), None)

    # ---- drawing ------------------------------------------------------------------

    def _draw(self) -> None:
        # A read can land after the panels are gone (the app closing): nothing to draw on.
        if not self.query("#panel-held") or not self.query("#panel-offered"):
            return
        try:
            self._draw_held()
            self._draw_offered()
        except Exception as exc:  # noqa: BLE001 - odd data shows a card, never a traceback
            self._held, self._offered = [], []
            self._show_card_only("held", broken_panel(exc))
            self._show_card_only("offered", broken_panel(exc))
        self._buttons()

    def _show_card_only(self, which: str, card_view: Widget) -> None:
        self.query_one(f"#{which}-note", Static).update("")
        table = self.query_one(f"#{which}-table", DataTable)
        table.clear()
        table.display = False
        extra = self.query_one(f"#{which}-extra")
        extra.remove_children()
        extra.mount(card_view)

    def _draw_held(self) -> None:
        releases = self._releases()
        if "status" not in self.data:
            return
        if isinstance(releases, BridgeError):
            self._held = []
            self._show_card_only("held", CardView(releases.card))
            return
        table = self.query_one("#held-table", DataTable)
        keep = self._selected_name(table, self._held)
        names = self._held_names() or []
        counts = self._counts()
        default = self._default()
        table.clear()
        self._held = list(names)
        for name in names:
            row = counts.get(name, {})
            marks = []
            if default == name:
                marks.append("default")
            if self._is_pinned(name):
                marks.append("pinned")
            offer = self._offer_for(name)
            disk = f"~{human_size(offer.disk_estimate_bytes)}" if offer is not None else UNKNOWN
            last = self._record(name).get("last_update")
            ago = (
                relative_time(last.get("at"), now=common.now()) if isinstance(last, dict) else None
            )
            cells = (
                one_line(name, limit=HELD_COLUMNS[0][1]),
                ", ".join(marks) or UNKNOWN,
                self._number(row.get("points")),
                self._number(row.get("entities")),
                disk,
                ago or UNKNOWN,
            )
            table.add_row(*(Text(cell) for cell in cells), key=name)
        table.display = bool(names)
        if keep in names:
            table.move_cursor(row=names.index(keep))
        extra = self.query_one("#held-extra")
        extra.remove_children()
        notes = self._held_notes(names, default)
        if notes:
            extra.mount(*notes)
        self.query_one("#held-note", Static).update(Text("" if names else self._empty_note()))

    @staticmethod
    def _number(value: Any) -> str:
        found = count(value)
        return f"{found:,}" if found is not None else UNKNOWN

    def _empty_note(self) -> str:
        """Why no release is listed: say only what the answers say."""
        if self._is_single():
            return SINGLE_NOTE
        section = self._releases()
        if isinstance(section, dict) and self._held_names() is None:
            return "The release record couldn't be read."  # the section exists, held is unknown
        return NO_HELD if self._state_known() else ""

    def _held_notes(self, names: list[str], default: str | None) -> list[Static]:
        """Lines under the table: whose data is gone, what is searched, why counts are missing."""
        notes = []
        section = self._releases()
        emptied = section.get("emptied") if isinstance(section, dict) else None
        if isinstance(emptied, list) and emptied:
            gone = one_line(", ".join(map(str, emptied)), limit=200)
            notes.append(Static(Text(DATA_GONE.format(names=gone)), classes="line w-bad"))
        if names and default == "current":
            notes.append(Static(Text(FOLLOWS_CURRENT), classes="note", markup=False))
        metrics = self.data.get("metrics")
        if isinstance(metrics, BridgeError):
            notes.append(self._unavailable("Counts", metrics.card))
        else:
            unavailable = metrics.get("unavailable") if isinstance(metrics, dict) else None
            card = unavailable.get("graph") if isinstance(unavailable, dict) else None
            if isinstance(card, dict):
                notes.append(self._unavailable("Counts", card))
        state = self.data.get("state")
        if isinstance(state, BridgeError):
            notes.append(self._unavailable("Pinned state and last updates", state.card))
        return notes

    @staticmethod
    def _unavailable(what: str, card: dict) -> Static:
        code, summary = clean(card.get("code") or ""), clean(card.get("summary") or "")
        return Static(
            Text(f"{what} not available: {code} {summary}".rstrip()),
            classes="line w-bad",
            markup=False,
        )

    def _draw_offered(self) -> None:
        offered = self.data.get("offered")
        if offered is None:
            return
        if isinstance(offered, BridgeError):
            self._offered = []
            self._show_card_only("offered", CardView(offered.card))
            return
        if not isinstance(offered, list):
            raise TypeError("offered is not a list")
        releases = self._releases()
        if "status" not in self.data:
            return  # which releases are held isn't known yet
        if isinstance(releases, BridgeError) or (
            isinstance(releases, dict) and self._held_names() is None
        ):
            # Without knowing what is held, a held release would be listed as addable.
            self._offered = []
            card = releases.card if isinstance(releases, BridgeError) else None
            if card is not None:
                self._show_card_only("offered", CardView(card))
            else:
                self._show_card_only("offered", Static(HELD_UNKNOWN, classes="note", markup=False))
            return
        table = self.query_one("#offered-table", DataTable)
        keep = self._selected_name(table, [o.name for o in self._offered])
        held = set(self._held_names() or [])
        rows = [o for o in offered if o.name not in held]
        table.clear()
        self._offered = rows
        for entry in rows:
            cells = (
                one_line(entry.name, limit=OFFERED_COLUMNS[0][1]),
                one_line(status_words(entry), limit=OFFERED_COLUMNS[1][1]),
                human_size(entry.baseline_size_bytes),
                human_size(entry.disk_estimate_bytes),
            )
            table.add_row(*(Text(cell) for cell in cells), key=entry.name)
        table.display = bool(rows)
        names = [o.name for o in rows]
        if keep in names:
            table.move_cursor(row=names.index(keep))
        self.query_one("#offered-extra").remove_children()
        self.query_one("#offered-note", Static).update(Text("" if rows else NOTHING_TO_ADD))

    @staticmethod
    def _selected_name(table: DataTable, names: list[str]) -> str | None:
        row = table.cursor_row
        return names[row] if 0 <= row < len(names) and table.row_count else None

    # ---- buttons ------------------------------------------------------------------

    def _busy(self) -> bool:
        """True while this tab's run goes or another tab's update, check or repair does."""
        elsewhere = getattr(self.screen, "other_flow_running", None)
        return self.flow_running or (callable(elsewhere) and bool(elsewhere(self)))

    def _selected_held(self) -> str | None:
        tables = self.query("#held-table")
        return self._selected_name(tables.first(DataTable), self._held) if tables else None

    def _selected_offered(self) -> str | None:
        tables = self.query("#offered-table")
        names = [o.name for o in self._offered]
        return self._selected_name(tables.first(DataTable), names) if tables else None

    def _buttons(self) -> None:
        """Enable only what makes sense for the selected rows; none while a run goes."""
        if not self.query("#release-buttons"):
            return
        idle = not self._busy()
        held, offered = self._selected_held(), self._selected_offered()
        single = self._is_single()
        self.query_one("#add", Button).disabled = not (idle and offered and not single)
        self.query_one("#drop", Button).disabled = not (idle and held)
        self.query_one("#default", Button).disabled = not (
            idle and held and self._default() != held
        )
        pin = self.query_one("#pin", Button)
        known = self._state_known()  # a pinned release must never read "Pin"
        pin.disabled = not (idle and held and known)
        if not known:
            pin.label = "Pin/Unpin"
        else:
            pin.label = "Unpin" if held and self._is_pinned(held) else "Pin"
        migrate = self.query_one("#migrate", Button)
        migrate.display = single
        migrate.disabled = not (idle and single)

    def flow_started(self) -> None:
        """Every action waits for the run."""
        self._buttons()

    def flow_ended(self) -> None:
        """The buttons are back; a run that queued a change opens its review, a drop's
        preview opens its confirm."""
        self._buttons()
        review, self._review_id = self._review_id, None
        confirm, self._confirm = self._confirm, None
        if review is not None and not self._reviewing and self.is_attached:
            self._reviewing = True
            self.app.push_screen(ReviewModal(self.bridge, review), self._review_closed)
        elif confirm is not None and not self._asking and self.is_attached:
            self._asking = True
            name, doc = confirm
            self._asked = name
            lines = self._preview_lines(doc)
            self.app.push_screen(DropConfirm(drop_question(name), lines), self._confirmed)

    @staticmethod
    def _preview_lines(doc: dict) -> list[str]:
        """The engine's dry-run preview lines, verbatim: its ``after``, then its ``before``."""
        preview = doc.get("preview") if isinstance(doc.get("preview"), dict) else {}
        lines = []
        for key in ("after", "before"):
            found = preview.get(key)
            lines += [one_line(t, limit=1000) for t in found if isinstance(t, str)] if found else []
        return lines

    def on_show(self) -> None:
        """The tab was opened: another tab may have started or ended a run since."""
        self._buttons()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """The cursor moved: the buttons follow the selected rows."""
        event.stop()
        self._buttons()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Start the action the button names on the selected row."""
        event.stop()
        button = event.button.id
        if button == "migrate":
            self._begin("migrate", None, ["releases", "migrate", "--yes", "--json"])
        elif button == "add" and (name := self._selected_offered()):
            self._begin("add", name, ["releases", "add", name, "--yes", "--json"])
        elif button == "drop" and (name := self._selected_held()):
            self._begin("drop-preview", name, ["releases", "drop", name, "--dry-run", "--json"])
        elif button == "default" and (name := self._selected_held()):
            self._begin("default", name, ["releases", "default", name, "--yes", "--json"])
        elif button == "pin" and (name := self._selected_held()):
            off = ["--off"] if self._is_pinned(name) else []
            self._begin("pin", name, ["releases", "pin", name, *off, "--yes", "--json"])

    def _begin(self, action: str, name: str | None, argv: list[str]) -> None:
        """Run one release command as a child flow, unless one already runs."""
        if self._busy() or not self.is_attached:
            self.app.notify(common.BUSY_TEXT, markup=False)
            return
        self._action = (action, name)
        self.start_flow("release", argv)

    # ---- what a run says ----------------------------------------------------------

    def _release_widgets(self, code: int | None, doc: dict) -> list[Widget]:
        """A run's end: the change to review, the drop to confirm, the engine's line or card."""
        action, name = self._action or ("", None)
        self._action = None
        self._skip_offered = action in ("pin", "default", "drop-preview")
        pid = doc.get("proposal_id")
        if code == 3 and isinstance(pid, str) and pid:
            self._review_id = pid
            return [Static(REVIEW_NOTE, classes="line", markup=False)]
        if code != 0:
            return [CardView(flow_card("release", code, doc))]
        if action == "drop-preview" and doc.get("route") == "dry-run" and name is not None:
            self._confirm = (name, doc)
            preview = doc.get("preview") if isinstance(doc.get("preview"), dict) else {}
            title = one_line(preview.get("title") or "", limit=200)
            shown = title or f"Checked {one_line(name, limit=40)}."
            return [Static(Text(shown), classes="line", markup=False)]
        lines: list[Widget] = []
        if doc.get("result"):
            text = one_line(doc["result"], limit=300)
            lines.append(Static(Text(text), classes="line w-ok", markup=False))
        warnings = doc.get("warnings")
        for warning in warnings if isinstance(warnings, list) else []:
            text = one_line(warning, limit=300)
            lines.append(Static(Text(text), classes="line w-warn", markup=False))
        return lines or [Static("Done.", classes="line w-ok", markup=False)]

    def _confirmed(self, yes: bool | None) -> None:
        """Continue to review queues the drop; Cancel leaves everything as it was."""
        self._asking = False
        if not yes or not self.is_attached:
            return
        # The row can have moved or gone since the question opened; the name is the one asked.
        name = self._asked
        if name is not None:
            self._begin("drop", name, ["releases", "drop", name, "--yes", "--json"])

    def _review_closed(self, result: str | None) -> None:
        """The review closed: read again."""
        self._reviewing = False
        if self.is_attached:
            read_after_review(self, result)
