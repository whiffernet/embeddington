"""The review modal: preview one waiting change, then approve it, reject it or leave it.

Pressing **Approve** here is the human approval; the app never answers the CLI's prompt
and never passes ``--yes``. The modal asks the bridge for the preview in a worker, shows
what will change, and applies only when the person presses Approve. If the change moved
under it (applied elsewhere, or the machine changed) it shows the error card and keeps
the person in charge: EMB-72 offers **Show the new preview**; EMB-81 and EMB-82 only offer
to close, and nothing is applied a second time.

While an install or update goes on in the background, a change can be read and rejected but
not approved: it may start containers or move files under that run. The modal looks for one
itself, when it opens and again right before it applies, so no opener has to.
"""

from __future__ import annotations

from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Log, Static

from installer.tui.beside import beside_run
from installer.tui.bridge import BridgeError, PreparedApproval, clean, one_line
from installer.tui.lifetime import still_here
from installer.tui.widgets import CardView

CHANGED_CODE = "EMB-72"  # the preview changed: offer a fresh one.
TITLE_LIMIT = 200
SAID_LIMIT = 600  # room for how to join the docker group, the longest a change says
NOT_YET = "You can approve this once it is over."


def _bullets(lines: list[str]) -> str:
    """Return ``lines`` as an untrusted-safe bulleted block."""
    return "\n".join(f"• {clean(line)}" for line in lines) or "—"


class ReviewModal(ModalScreen["str | None"]):
    """Preview a waiting change; dismisses ``applied``, ``rejected`` or None (not now).

    Attributes:
        said: What the applied change said, for whoever opened this to show: it can hold what
            to do next, and the modal closes. Empty until then.
    """

    BINDINGS = [Binding("escape", "not_now", "Not now")]

    DEFAULT_CSS = """
    ReviewModal { align: center middle; }
    #review {
        width: 90%;
        max-width: 100;
        height: 90%;
        border: round $primary;
        background: $surface;
        padding: 0 1;
    }
    #review-body { height: 1fr; }
    #review-title { color: $primary; text-style: bold; }
    #columns { height: auto; }
    #columns > Vertical { width: 1fr; height: auto; padding-right: 1; }
    .col-head { color: $secondary; text-style: bold; }
    .section-head { color: $secondary; text-style: bold; padding-top: 1; }
    #review-log { height: 8; display: none; }
    #review-log.shown { display: block; }
    #review-buttons { height: auto; padding-top: 1; }
    #review-buttons Button { margin-right: 1; }
    #new-preview { display: none; }
    #review-beside { display: none; height: auto; color: $warning; padding-top: 1; }
    """

    def __init__(self, bridge, proposal_id: str) -> None:
        """Keep what the modal needs to prepare and apply the change.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            proposal_id: The waiting proposal to review.
        """
        super().__init__()
        self.bridge = bridge
        self.proposal_id = proposal_id
        self.prepared: PreparedApproval | None = None
        self.said = ""
        self.working = False  # True only while approve or reject runs: then closing is blocked
        self.closed = False  # set once dismissed, so a late worker result is dropped

    def compose(self) -> ComposeResult:
        """The preview, the log, the card slot and the buttons."""
        with Vertical(id="review"):
            with VerticalScroll(id="review-body"):
                yield Static("Reading the change…", id="review-title", markup=False)
                with Horizontal(id="columns"):
                    with Vertical():
                        yield Static("Before", classes="col-head", markup=False)
                        yield Static("", id="review-before", markup=False)
                    with Vertical():
                        yield Static("After", classes="col-head", markup=False)
                        yield Static("", id="review-after", markup=False)
                yield Static("What happens", classes="section-head", markup=False)
                yield Static("", id="review-steps", markup=False)
                yield Static("", id="review-backup", markup=False)
                yield Static("", id="review-undo", markup=False)
                yield Log(id="review-log", highlight=False)
                yield Vertical(id="review-card")
            yield Static("", id="review-beside", markup=False)
            with Horizontal(id="review-buttons"):
                yield Button("Approve", id="approve", variant="success", disabled=True)
                yield Button("Reject", id="reject", variant="error", disabled=True)
                yield Button("Show the new preview", id="new-preview", variant="primary")
                yield Button("Not now", id="not-now")

    def on_mount(self) -> None:
        """Ask the bridge for the preview."""
        self._prepare()

    # ---- workers: engine calls on a thread, results back on the app's thread -------

    @work(thread=True, group="review")
    def _prepare(self) -> None:
        try:
            prepared = self.bridge.prepare(self.proposal_id)
        except BridgeError as err:
            self.app.call_from_thread(self._show_error, err.card)
            return
        beside = beside_run(self.bridge)
        self.app.call_from_thread(self._show_preview, prepared, beside)

    @work(thread=True, group="review")
    def _approve(self, prepared: PreparedApproval) -> None:
        def stream(line: str) -> None:
            self.app.call_from_thread(self._log_line, line)

        beside = beside_run(self.bridge)
        self.app.call_from_thread(self._show_beside, beside)
        if beside is not None:
            return
        try:
            applied = self.bridge.approve(prepared, on_line=stream)
        except BridgeError as err:
            self.app.call_from_thread(self._show_error, err.card)
            return
        self.said = one_line(applied.result or "", limit=SAID_LIMIT)
        self.app.call_from_thread(self._finish, "applied")

    @work(thread=True, group="review")
    def _reject(self) -> None:
        try:
            self.bridge.reject(self.proposal_id)
        except BridgeError as err:
            self.app.call_from_thread(self._show_error, err.card)
            return
        self.app.call_from_thread(self._finish, "rejected")

    # ---- results (always on the app's thread) --------------------------------------

    def _finish(self, result: str) -> None:
        if self.closed or not still_here(self):
            return
        self.working = False
        self.closed = True
        self.dismiss(result)

    def _log_line(self, line: str) -> None:
        if self.closed or not still_here(self):
            return
        self.query_one("#review-log", Log).write_line(clean(line))

    def _show_beside(self, why: str | None) -> None:
        """Say why the change can't be approved now, or that nothing is in its way any more.

        The buttons work again: approving looks anew, and rejecting is always possible.
        """
        if self.closed or not still_here(self):
            return
        note = self.query_one("#review-beside", Static)
        note.update(f"{why} {NOT_YET}" if why else "")
        note.display = why is not None
        if why is not None and self.working:
            self.working = False
            self.query_one("#review-log", Log).remove_class("shown")
            for button in self.query("#approve, #reject"):
                button.disabled = False

    def _clear_card(self) -> None:
        self.query_one("#review-card").remove_children()
        self.query_one("#new-preview", Button).display = False

    def _show_preview(self, prepared: PreparedApproval, beside: str | None = None) -> None:
        """Fill the modal from a fresh preview and let the person decide.

        ``beside`` says why it can't be approved now, when a run goes on in the background.
        """
        if self.closed or not still_here(self):
            return
        self.prepared = prepared
        self.working = False
        preview = prepared.preview
        self._clear_card()
        self._show_beside(beside)
        self.query_one("#review-title", Static).update(one_line(preview.title, limit=TITLE_LIMIT))
        self.query_one("#review-before", Static).update(_bullets(preview.before))
        self.query_one("#review-after", Static).update(_bullets(preview.after))
        self.query_one("#review-steps", Static).update(_bullets(preview.steps))
        backup = preview.backup
        self.query_one("#review-backup", Static).update(
            f"Backup: {clean(backup)}" if backup else "No backup needed."
        )
        self.query_one("#review-undo", Static).update(f"Undo: {clean(preview.undo)}")
        self.query_one("#approve", Button).disabled = False
        self.query_one("#reject", Button).disabled = False
        # Focus stays on Not now: a stray Enter must never approve.
        self.query_one("#not-now", Button).focus()

    def _show_error(self, card: dict) -> None:
        """Show the card in place of the preview's buttons; only EMB-72 can go on."""
        if self.closed or not still_here(self):
            return
        self.working = False
        self.prepared = None
        self._clear_card()
        self.query_one("#review-card").mount(CardView(card))
        self.query_one("#approve", Button).disabled = True
        self.query_one("#reject", Button).disabled = True
        if card.get("code") == CHANGED_CODE:
            button = self.query_one("#new-preview", Button)
            button.display = True
            button.disabled = False
            button.focus()
        else:
            self.query_one("#not-now", Button).focus()

    # ---- keys and buttons ----------------------------------------------------------

    def action_not_now(self) -> None:
        """Leave the change waiting and close (not while it is being applied)."""
        if not self.working and not self.closed:
            self.closed = True
            self.dismiss(None)

    @on(Button.Pressed, "#not-now")
    def _not_now(self) -> None:
        self.action_not_now()

    @on(Button.Pressed, "#approve")
    def _approve_pressed(self) -> None:
        if self.working or self.prepared is None:
            return
        self.working = True
        for button in self.query("#approve, #reject"):
            button.disabled = True
        self.query_one("#review-log", Log).add_class("shown")
        self._approve(self.prepared)

    @on(Button.Pressed, "#reject")
    def _reject_pressed(self) -> None:
        if self.working:
            return
        self.working = True
        for button in self.query("#approve, #reject"):
            button.disabled = True
        self._reject()

    @on(Button.Pressed, "#new-preview")
    def _new_preview_pressed(self) -> None:
        self.query_one("#new-preview", Button).disabled = True
        self._prepare()
