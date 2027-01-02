"""What every control-center tab shares: the tab list, the messages tabs send, the placeholder.

A tab is a widget built by a function in `TAB_BUILDERS` (see `installer.tui.control`). It
may define ``refresh_data()``, which the shell calls on mount, on ``r`` and whenever a flow
finishes, and it may post `CountsChanged` to update the ``Errors (N)`` and ``Pending (N)``
tab labels. A tab that refreshes itself, after something it did, goes through `read_anew`.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, Static

from installer.tui.beside import beside_run
from installer.tui.bridge import (
    EDITS_ASIDE,
    INSTALL_STEPS,
    UPDATE_STEPS,
    BridgeError,
    Route,
    claude_on_windows,
    clean,
    make_card,
    one_line,
)
from installer.tui.install.done import lines_beside_cards, waiting_items
from installer.tui.install.run import UNEXPECTED_FIX, receipt_lines
from installer.tui.review import ReviewModal
from installer.tui.widgets import STEP_MARKS, CardView, format_size, warning_views

NAME_WIDTH = 18
WHOLE = 1000  # for texts that end in a path: long enough for any, and still an end
WAITING_TEXT = "The change is waiting in Pending. Press p to review it."
UNSURE_SERVER_NOTE = "I can't tell to which embeddington."
STOP_RUN_QUESTION = "A run is still going. Stop it?"
REPAIR_QUESTION = "Repair embeddington?"
REPAIR_DOES = (
    "This re-checks every part and fixes what is broken. Your data stays and is brought up to "
    "date, as in an update. It can take a few minutes, longer if something has to be downloaded "
    "again."
)
# An unattended repair registers Claude Code itself, also for someone who said no to that before
# (nothing records it), but only opens Claude Desktop's own window.
REPAIR_CLAUDE = (
    "If Claude Code is on this computer and isn't connected yet, it connects it. On a Mac, "
    "Claude Desktop may open and ask you to add embeddington."
)
REPAIR_WINDOWS = (  # only on WSL2
    "If this install's entry in Claude Code on Windows is out of date, it repairs that too."
)
TIER_CLASSES = {"fresh": "ok", "stale": "warn", "very-stale": "bad", "unknown": "info"}


@dataclass(frozen=True)
class NavEntry:
    """One tab of the control center.

    Attributes:
        id: The nav id; its pane is ``tab-<id>`` and its digit is its position.
        label: The tab's name.
    """

    id: str
    label: str


# The order is the digits 1-9 of the Global Constraints.
NAV: tuple[NavEntry, ...] = (
    NavEntry("home", "Home"),
    NavEntry("data", "Data"),
    NavEntry("updates", "Updates"),
    NavEntry("claude", "Claude"),
    NavEntry("containers", "Containers"),
    NavEntry("paths", "Paths"),
    NavEntry("releases", "Releases"),
    NavEntry("errors", "Errors"),
    NavEntry("pending", "Pending"),
)


class CountsChanged(Message):
    """A tab learned how many errors or waiting changes there are.

    Attributes:
        errors: The number of recent error cards, or None when this tab doesn't know.
        pending: The number of changes waiting for a person, or None when unknown.
    """

    def __init__(self, errors: int | None = None, pending: int | None = None) -> None:
        super().__init__()
        self.errors = errors
        self.pending = pending


class FlowStarted(Message):
    """A tab's child flow (update, check, repair) began.

    Attributes:
        verb: The flow's verb, such as ``update``.
    """

    def __init__(self, verb: str) -> None:
        super().__init__()
        self.verb = verb


class FlowFinished(Message):
    """A tab's child flow (update, check, repair) ended; every tab reads its data again.

    Attributes:
        verb: The flow's verb, such as ``update``.
    """

    def __init__(self, verb: str) -> None:
        super().__init__()
        self.verb = verb


def read_anew(tab: Any) -> None:
    """Refresh one tab after something it did, in a round of its own.

    The bridge answers a whole round from one read, and that can be from before what the tab did.

    Args:
        tab: The tab: it has ``bridge`` and ``refresh_data()``.
    """
    tab.bridge.new_round()
    tab.refresh_data()


def read_after_review(tab: Any, result: str | None) -> None:
    """Refresh after a review closed: the whole app when something was decided, else this tab.

    Args:
        tab: The tab that opened the review.
        result: What the review closed with: None when the change was left waiting.
    """
    if result is None:
        read_anew(tab)
    else:  # the control center then refreshes every tab, this one too: once, not twice
        tab.post_message(FlowFinished("review"))


class TabPlaceholder(Static):
    """What a tab shows until the task that builds it lands: a plain, clear note."""

    DEFAULT_CSS = "TabPlaceholder { padding: 1 2; color: $text-muted; }"

    def __init__(self, label: str) -> None:
        """Say which tab this is and that it isn't built yet.

        Args:
            label: The tab's name.
        """
        super().__init__(f"The {label} tab isn't built yet.", markup=False)


def count(value: Any) -> int | None:
    """``value`` when it is a real whole number, else None (bool is not a count)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def line(label: str, value: str, word_class: str | None = None) -> Static:
    """One ``label  value`` line, the value's colour set by ``word_class`` (plain text)."""
    # The space is outside the padding, so a label longer than the column keeps it too.
    shown = f"{label:<{NAME_WIDTH - 1}} {one_line(value, limit=70)}"
    return Static(Text(shown), classes=f"line w-{word_class or 'none'}", markup=False)


def desktop_note(claude: dict) -> list[Static]:
    """The note under Claude Desktop's connection when the record doesn't name its server.

    Args:
        claude: The status document's ``claude`` block.

    Returns:
        The one note, or nothing when this install answered or Desktop isn't connected.
    """
    if claude.get("desktop_server") != "unknown":
        return []
    return [Static(UNSURE_SERVER_NOTE, classes="note", markup=False)]


_MARK_CLASSES = {"ok": "ok", "bad": "bad", "choice": "info", "unsure": "warn"}


def on_windows(claude: dict, part: str) -> Any:
    """One Claude on Windows in words, for an install inside WSL2.

    Args:
        claude: The status document's ``claude`` block.
        part: ``code`` or ``desktop``.

    Returns:
        The `installer.windows_claude.Described`, or None outside WSL2 and for a Claude that
        isn't installed on Windows.
    """
    windows = claude.get("windows")
    if not isinstance(windows, dict):
        return None
    return claude_on_windows(windows, part, lambda stamp: relative_time(stamp, now=now()))


def windows_lines(label: str, found: Any) -> list[Static]:
    """A Claude on Windows as lines: its state, then the folders that weren't looked into.

    Nothing is cut: the texts name a file or a folder, and its end counts.

    Args:
        label: What stands in front of the state.
        found: What `on_windows` returned, or None for no line.

    Returns:
        The lines, as plain text.
    """
    if found is None:
        return []
    shown = f"{label:<{NAME_WIDTH - 1}} {one_line(found.text, limit=WHOLE)}"
    notes = [
        Static(one_line(text, limit=WHOLE), classes="note", markup=False) for text in found.unseen
    ]
    css = _MARK_CLASSES[found.mark]
    return [Static(Text(shown), classes=f"line w-{css}", markup=False), *notes]


def runtime_memory(metrics: dict) -> list[Static]:
    """The line under the memory meters: the runtime's whole memory, told once.

    Args:
        metrics: The metrics document.

    Returns:
        The one line, or nothing when the runtime didn't say.
    """
    total = count(metrics.get("mem_total_bytes"))
    if not total:
        return []
    return [line("runtime memory", f"{format_size(total)}, shared by every container")]


def card_line(err: BridgeError) -> Static:
    """A compact stand-in for a card shown in full somewhere else."""
    code = clean(err.card.get("code") or "")
    return Static(
        Text(f"Not available: {code} {clean(err.card.get('summary') or '')}"),
        classes="line w-bad",
        markup=False,
    )


def late_cards(document: Any, *sections: str) -> list[dict]:
    """The cards of a document's sections that couldn't be read, each told once.

    Args:
        document: The status or the metrics document (any type).
        *sections: The sections a panel shows.

    Returns:
        The cards under ``unavailable``, in the order of ``sections``. Two sections that
        ask the same program can have the same one.
    """
    unavailable = document.get("unavailable") if isinstance(document, dict) else None
    found: list[dict] = []
    for section in sections if isinstance(unavailable, dict) else ():
        card = unavailable.get(section)
        if isinstance(card, dict) and card not in found:
            found.append(card)
    return found


def unexpected_card(exc: Exception) -> dict:
    """The EMB-99 card for an exception no one planned for; it names only its type."""
    return make_card(
        "EMB-99",
        f"Something unexpected went wrong ({type(exc).__name__}).",
        UNEXPECTED_FIX,
        fix_command="embeddington bundle",
    )


def broken_panel(exc: Exception) -> CardView:
    """The card for a panel whose data had a shape it couldn't draw."""
    return CardView(
        make_card(
            "EMB-99",
            f"This panel couldn't be drawn ({type(exc).__name__}).",
            UNEXPECTED_FIX,
            fix_command="embeddington bundle",
        )
    )


def flow_card(verb: str, code: int | None, doc: dict) -> dict:
    """The card for a child that failed: its own first card, else one naming the exit code."""
    errors = doc.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        return errors[0]
    error = doc.get("error")
    if isinstance(error, dict):
        return {
            **error,
            "summary": error.get("summary") or error.get("friendly") or "",
        }
    return make_card(
        "EMB-99",
        f"The {verb} stopped before it finished (exit code {code}).",
        UNEXPECTED_FIX,
        fix_command="embeddington bundle",
    )


def repair_cards(code: int | None, doc: dict) -> list[dict]:
    """The cards of a repair that failed: every one it lists, not only the first.

    Args:
        code: The child's exit code.
        doc: Its ``install-result`` or error document (empty when it gave none).

    Returns:
        The cards; none when the run raised no error and its receipt says why it ended.
    """
    listed = doc.get("errors")
    cards = [c for c in listed if isinstance(c, dict)] if isinstance(listed, list) else []
    error = doc.get("error")
    if isinstance(error, dict) and error.get("code") == "EMB-73":
        # The engine asks whether to update or repair only on a finished install, so on any
        # other it refuses the app's own answer, in words about answers.
        return [
            make_card(
                "EMB-34",
                "This install isn't complete, so there is nothing to repair yet.",
                "Run embeddington-setup in a terminal: it finishes the install.",
                fix_command="embeddington-setup",
            )
        ]
    if cards or (receipt_lines(doc) and not isinstance(error, dict)):
        return cards
    return [flow_card("repair", code, doc)]


class _Question(ModalScreen[bool]):
    """A window with a **yes** and a **no** button; True for yes.

    It starts on no: a stray Enter must never start or stop a run.
    """

    # As the window's own first selection, not from `on_mount`: that comes a moment later, and
    # until then Textual has the first control selected, which is Yes.
    AUTO_FOCUS = "#no"

    BINDINGS = [Binding("escape", "no", "No")]

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Answer with the button that was pressed."""
        event.stop()
        self.dismiss(event.button.id == "yes")

    def action_no(self) -> None:
        """Escape is No."""
        self.dismiss(False)


class StopRunConfirm(_Question):
    """Ask before stopping a running update, check or repair; True for Yes."""

    DEFAULT_CSS = """
    StopRunConfirm { align: center middle; }
    #stop-run {
        width: 50;
        height: auto;
        border: round $warning;
        background: $surface;
        padding: 0 1;
    }
    #stop-run-buttons { height: auto; padding-top: 1; }
    #stop-run-buttons Button { margin-right: 2; }
    """

    def compose(self) -> ComposeResult:
        """The question and Yes / No."""
        with Vertical(id="stop-run"):
            yield Static(STOP_RUN_QUESTION, markup=False)
            with Horizontal(id="stop-run-buttons"):
                yield Button("Yes", id="yes", variant="error")
                yield Button("No", id="no", variant="primary")


class RepairConfirm(_Question):
    """Say what a repair does before it starts; True for Repair."""

    DEFAULT_CSS = """
    RepairConfirm { align: center middle; }
    #repair-ask {
        width: 66;
        height: auto;
        border: round $primary;
        background: $surface;
        padding: 0 1;
    }
    #repair-ask .ask-title { text-style: bold; }
    #repair-ask .ask-text { padding-top: 1; }
    #repair-ask-buttons { height: auto; padding-top: 1; }
    #repair-ask-buttons Button { margin-right: 2; }
    """

    def __init__(self, *, on_wsl2: bool) -> None:
        """Build the question.

        Args:
            on_wsl2: Whether to name the entry in Claude Code on Windows.
        """
        super().__init__()
        self._on_wsl2 = on_wsl2

    def compose(self) -> ComposeResult:
        """The question, what a repair does, and Repair / Not now."""
        with Vertical(id="repair-ask"):
            yield Static(REPAIR_QUESTION, classes="ask-title", markup=False)
            yield Static(REPAIR_DOES, classes="ask-text", markup=False)
            yield Static(REPAIR_CLAUDE, classes="ask-text", markup=False)
            if self._on_wsl2:
                yield Static(REPAIR_WINDOWS, classes="ask-text", markup=False)
            with Horizontal(id="repair-ask-buttons"):
                yield Button("Repair", id="yes")
                yield Button("Not now", id="no", variant="primary")


def now() -> datetime:
    """The current time; tests replace it with a fixed one.

    Returns:
        A timezone-aware UTC datetime.
    """
    return datetime.now(timezone.utc)


def relative_time(value: Any, *, now: datetime | None = None) -> str | None:
    """Say how long ago an ISO time was, in words.

    Args:
        value: An ISO 8601 time as text (``Z`` or an offset; naive reads as UTC).
        now: The time to measure from (default: the current time).

    Returns:
        ``just now``, ``3 minutes ago``, ``1 hour ago``, ``2 days ago``; ``just now`` too
        for a time slightly ahead. None when ``value`` isn't a time.
    """
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    # `now` the parameter hides the module's clock, which tests replace.
    seconds = ((now or globals()["now"]()) - at).total_seconds()
    if seconds < 60:
        return "just now"
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = int(seconds // size)
            return f"{count} {unit}{'' if count == 1 else 's'} ago"
    return None  # unreachable


BUSY_TEXT = "Another update, check or repair is running."
REPAIR_WAITS = (
    "The repair is done as far as it can go: a change is waiting for you. Press p to open Pending."
)
# It ends as waiting with nothing in Pending when there is no container runtime to use and none
# that can be installed from here: the receipt says what to do.
REPAIR_HELD = "The repair didn't start: there is something for you to do first."
DESKTOP_WHY = "Connect Claude Desktop to embeddington (asked for in the app)."
FLOW_ARGS = {
    "update": ["update", "--yes", "--json"],
    "check": ["check", "--json"],
    # No other answer: the app decides nothing else for the person.
    "repair": ["install", "--answer", "mode=repair", "--json"],
    # Queue the change that connects Claude Desktop; the person reviews it in the app.
    "desktop": ["propose", "desktop-config", "--why", DESKTOP_WHY, "--json"],
}
# verb -> (the run panel's border title, the title while it runs)
FLOW_TITLES = {
    "update": ("Update", "Updating…"),
    "check": ("Health check", "Checking…"),
    "repair": ("Repair", "Repairing…"),
    "desktop": ("Claude Desktop", "Preparing the change…"),
    "release": ("Releases", "Working…"),
}
# The verbs that may run beside an install or update in the background: they change no part of it.
ONLY_LOOKS = ("check", "desktop")
# verb -> the steps its run reports, for the verbs whose steps the run panel shows
FLOW_STEPS = {"update": UPDATE_STEPS, "repair": INSTALL_STEPS}


class FlowRunMixin:
    """The one lifecycle of a child run (update, check, repair) for every tab that starts one.

    A tab mixes this into a widget that has ``flows`` and the run panel's ids
    (``#run-panel``, ``#run-title``, ``#run-steps``, ``#run-result``), calls `init_run`
    in ``__init__`` and may define `flow_started`, `flow_ended` and (for ``check``)
    ``_check_widgets(code, doc)`` (or, for ``desktop``, ``_desktop_widgets(code, doc)``, for
    ``release``, ``_release_widgets(code, doc)`` with the argv `start_flow` was given).
    A run starts one at a time across all tabs, and none beside one in the background; a start
    that is refused says so. Stopping
    runs ``flows.stop()`` as an event-loop task the run worker awaits, so leaving the tab
    can never cancel the stop half-way.
    """

    flows: Any
    bridge: Any

    def init_run(self) -> None:
        """Set the run state; call from ``__init__``."""
        self._verb: str | None = None
        self._argv: list[str] | None = None
        self._stopping = False
        self._stop_task: asyncio.Future | None = None
        self._question: ModalScreen | None = None
        self._states: dict[str, str] = {}

    def flow_started(self) -> None:
        """Hook: a run just started (a tab may disable its own buttons)."""

    def flow_ended(self) -> None:
        """Hook: a run just ended (a tab may enable its own buttons)."""

    @property
    def flow_running(self) -> bool:
        """True while this tab's child runs."""
        return self._verb is not None

    def refused_as_busy(self) -> bool:
        """Say so when another tab's child runs.

        Returns:
            Whether one does.
        """
        elsewhere = getattr(self.screen, "other_flow_running", None)
        busy = callable(elsewhere) and elsewhere(self)
        if busy:
            self.app.notify(BUSY_TEXT, markup=False)
        return bool(busy)

    def refused_beside_background(self) -> bool:
        """Say so when an install or update goes on in the background.

        Looked at now: one may have started since the tab was read.

        Returns:
            Whether one does. False when that can't be told.
        """
        why = beside_run(self.bridge)
        if why is not None:
            self.app.notify(why, markup=False, timeout=15)
        return why is not None

    def start_flow(self, verb: str, argv: list[str] | None = None) -> None:
        """Run a child flow (``update``, ``check``, ...), unless one already runs anywhere.

        Args:
            verb: ``update``, ``check``, ``repair``, ``desktop`` or ``release``.
            argv: The child's arguments; the verb's own in `FLOW_ARGS` when None (the
                ``release`` verb always brings its own).
        """
        if self._verb is not None or not self.is_attached or self.refused_as_busy():
            return
        if verb not in ONLY_LOOKS and self.refused_beside_background():
            return
        self._verb = verb
        self._argv = argv
        self._stopping = False
        self._states = {}
        border, title = FLOW_TITLES[verb]
        self.query_one("#run-panel").border_title = border
        self.query_one("#run-title", Static).update(Text(title))
        self.query_one("#run-steps", Static).display = verb in FLOW_STEPS
        self._draw_steps()
        self.query_one("#run-result").remove_children()
        self.query_one("#run-panel").add_class("shown")
        self.flow_started()
        self.post_message(FlowStarted(verb))
        self.screen.refresh_bindings()
        self._run_flow(verb)

    def _draw_steps(self) -> None:
        lane = self.query("#run-steps")
        if not lane:
            return
        lines = []
        for name in FLOW_STEPS.get(self._verb or "", ()):
            mark, word = STEP_MARKS[self._states.get(name)]
            lines.append(f"{mark} {name:<8} {word}".rstrip())
        lane.first(Static).update(Text("\n".join(lines)))

    @work(exclusive=True, group="flow-run")
    async def _run_flow(self, verb: str) -> None:
        outcome = None
        card = None
        try:
            outcome = await self.flows.run(
                self._argv or FLOW_ARGS[verb], on_line=self._on_line, on_step=self._on_step
            )
        except Exception as exc:  # noqa: BLE001 - shown as a card, never a traceback
            card = unexpected_card(exc)
        stop, self._stop_task = self._stop_task, None
        if stop is not None:
            with contextlib.suppress(Exception):
                await stop
        self._finished(verb, outcome, card)

    def _on_line(self, text: str) -> None:
        """The child's stderr lines aren't shown (the receipt and cards say it)."""

    def _on_step(self, event: dict) -> None:
        if not self.is_attached or not isinstance(event, dict):
            return
        step, state = event.get("step"), event.get("state")
        if not isinstance(step, str) or not isinstance(state, str):
            return  # a malformed event never ends the run
        if step not in FLOW_STEPS.get(self._verb or "", ()) or state not in STEP_MARKS:
            return
        self._states[step] = state
        self._draw_steps()

    def _finished(self, verb: str, outcome, card: dict | None) -> None:
        """Show how the child ended, then let every tab read again."""
        stopped = self._stopping
        self._verb = None
        self._stopping = False
        if not self.is_attached or not self.query("#run-result"):
            return  # the tab is leaving: no panel left to show the end on
        result = self.query_one("#run-result")
        result.remove_children()
        code = outcome.exit_code if outcome is not None else None
        doc = outcome.doc if outcome is not None and isinstance(outcome.doc, dict) else {}
        self.query_one("#run-title", Static).update(Text(FLOW_TITLES[verb][0]))
        widgets: list[Widget] = []
        if stopped and (outcome is None or code not in (0, 3)):
            widgets.append(Static(f"The {verb} was stopped.", classes="line", markup=False))
        elif card is not None:
            widgets.append(CardView(card))
        elif verb == "check":
            widgets.extend(self._check_widgets(code, doc))
        elif verb == "repair":
            widgets.extend(self._repair_widgets(code, doc))
        elif verb == "desktop":
            widgets.extend(self._desktop_widgets(code, doc))
        elif verb == "release":
            widgets.extend(self._release_widgets(code, doc))
        else:
            widgets.extend(self._update_widgets(code, doc))
        result.mount(*widgets)
        self.flow_ended()
        self.screen.refresh_bindings()
        self.post_message(FlowFinished(verb))

    def _update_widgets(self, code: int | None, doc: dict) -> list[Widget]:
        receipt = [Static(Text(text), classes="line", markup=False) for text in receipt_lines(doc)]
        warnings = warning_views(doc)
        if code == 0:
            head = Static("The update finished.", classes="line w-ok", markup=False)
            return [head, *receipt, *warnings]
        if code == 3:
            head = Static(
                "The update paused: a change is waiting for you. Press p to open Pending.",
                classes="line w-warn",
                markup=False,
            )
            return [head, *receipt, *warnings]
        return [*receipt, CardView(flow_card("update", code, doc)), *warnings]

    def _repair_widgets(self, code: int | None, doc: dict) -> list[Widget]:
        """How a repair ended: what it did, what waits for a person, or every card it raised."""
        cards = [] if code in (0, 3) else repair_cards(code, doc)
        said = lines_beside_cards(doc, cards)
        receipt = [Static(Text(text), classes="line", markup=False) for text in said]
        if code == 0:
            return [Static("The repair finished.", classes="line w-ok", markup=False), *receipt]
        if code == 3:
            head = REPAIR_WAITS if waiting_items(doc) else REPAIR_HELD
            return [Static(head, classes="line w-warn", markup=False), *receipt]
        return [*receipt, *(CardView(card) for card in cards)]

    def ask_to_repair(self) -> None:
        """Ask `REPAIR_QUESTION` and start a repair on yes; say so when a run is going."""
        if self._verb is not None:
            self.app.notify(BUSY_TEXT, markup=False)
        elif (
            self._question is None
            and not self.refused_as_busy()
            and not self.refused_beside_background()
        ):
            self._question = RepairConfirm(on_wsl2=self.bridge.on_wsl2())
            self.app.push_screen(self._question, self._repair_answered)

    def _repair_answered(self, yes: bool | None) -> None:
        self._question = None
        if yes:
            self.start_flow("repair")

    def ask_to_stop(self) -> None:
        """Ask `STOP_RUN_QUESTION` (once at a time) while the child runs."""
        if self._verb is None or self._stopping or self._question is not None:
            return
        self._question = StopRunConfirm()
        self.app.push_screen(self._question, self._stop_answered)

    def _stop_answered(self, yes: bool | None) -> None:
        self._question = None
        if not yes or self._verb is None or self._stopping or not self.is_attached:
            return
        self._stopping = True
        for title in self.query("#run-title"):
            title.update(Text("Stopping…"))
        self._stop_task = asyncio.ensure_future(self.flows.stop())


BUNDLE_BUSY_TEXT = "Already copying the bundle."


# Settings that `set_setting` carries out at once, beyond saving them: the time is written into
# the schedule, which an install or update puts right too. Every other one is only noted.
CARRIED_OUT_AT_ONCE = ("updates.time",)
WAIT_FOR_IT = "Wait until it has ended, then try again."


class SaveSettingMixin:
    """Changing one setting from a tab, through ``bridge.set_setting``, one at a time.

    The engine decides: a just-do-it setting is saved, a preview-first one is queued in
    Pending and its review opens at once, on Not now. The tab is read again after either, so
    a control goes back to what the engine says. The tab needs ``bridge`` and
    ``refresh_data()``, and may define ``save_started()`` and ``save_failed(card)``.
    """

    _saving = False

    def save_started(self) -> None:
        """A write starts: the tab turns its controls off until the read after it."""

    def save_failed(self, card: dict) -> None:
        """The engine refused: say so. A tab with a place for the card shows it there."""
        text = f"{card.get('friendly') or ''} ({card.get('code') or 'EMB-99'})"
        self.app.notify(one_line(text, limit=300), severity="error", markup=False)

    def save_setting(self, key: str, raw: str) -> None:
        """Ask the engine to change ``key`` to ``raw``, unless a change is being saved.

        One of `CARRIED_OUT_AT_ONCE` fails with EMB-94 beside a run in the background.

        Args:
            key: The setting's key.
            raw: The new value.
        """
        if self._saving:
            return
        why = beside_run(self.bridge) if key in CARRIED_OUT_AT_ONCE else None
        if why is not None:
            self.save_failed(make_card("EMB-94", why, WAIT_FOR_IT))
            return
        self._saving = True
        self.save_started()
        self._write_setting(key, raw)

    @work(thread=True, group="save-setting")
    def _write_setting(self, key: str, raw: str) -> None:
        """Make the engine write off the event loop and hand the outcome back."""
        try:
            outcome: Any = self.bridge.set_setting(key, raw)
        except BridgeError as err:
            outcome = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            outcome = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):  # the app is closing
            self.app.call_from_thread(self._setting_saved, outcome)

    def _setting_saved(self, outcome: Any) -> None:
        """The engine answered: show a card, open the review, or say it is saved."""
        if not self.is_attached:
            return
        self._saving = False
        if isinstance(outcome, BridgeError):
            self.save_failed(outcome.card)
        elif outcome.route is Route.QUEUE and outcome.proposal_id:
            review = ReviewModal(self.bridge, outcome.proposal_id)
            self.app.push_screen(review, self._setting_reviewed)
        elif outcome.route is Route.QUEUE:
            self.app.notify(WAITING_TEXT, markup=False)
        else:
            self.app.notify(f"Saved. {outcome.note}".rstrip(), markup=False)
        read_anew(self)

    def _setting_reviewed(self, result: str | None) -> None:
        """The review closed: read again."""
        if self.is_attached:
            read_after_review(self, result)


class CodeLine(Horizontal):
    """Why there is no new code, with **Review** when a change waits that would help."""

    DEFAULT_CSS = """
    CodeLine { height: auto; }
    CodeLine Static { width: 1fr; }
    CodeLine Button { width: auto; margin-left: 1; }
    """

    def __init__(self, text: str, *, review: bool) -> None:
        """Make the row.

        Args:
            text: The status document's line about it.
            review: Whether to offer **Review**.
        """
        button = [Button("Review", id="edits-review")] if review else []
        super().__init__(Static(clean(text), markup=False), *button)


class EditsReviewMixin:
    """**Review** for the change that sets aside the edits that keep new code out.

    Mixed into the tabs that show a `CodeLine` (Home, Updates). The tab needs ``bridge``,
    ``data`` with the ``status`` and ``pending`` reads, `FlowRunMixin` and `SaveSettingMixin`.
    """

    _reviewing = False

    def edits_waiting(self) -> str | None:
        """The id of the change that waits, while edits keep new code out; else None."""
        status, waiting = self.data.get("status"), self.data.get("pending")
        updates = status.get("updates") if isinstance(status, dict) else None
        stuck = updates.get("code_stuck") if isinstance(updates, dict) else None
        if stuck != "edits" or not isinstance(waiting, list):
            return None
        return next((p.id for p in waiting if p.kind == EDITS_ASIDE), None)

    def review_edits(self) -> None:
        """Open the change's review, unless an update of the app's own may be pulling now.

        Beside a run in the background it opens, and can't be approved: see `ReviewModal`.
        """
        waiting = self.edits_waiting()
        if waiting is None or self._reviewing or self.flow_running or self.refused_as_busy():
            return
        self._reviewing = True
        modal = ReviewModal(self.bridge, waiting)
        self.app.push_screen(modal, lambda result: self._edits_reviewed(result, modal.said))

    def _edits_reviewed(self, result: str | None, said: str) -> None:
        self._reviewing = False
        if said and self.is_attached:
            self.app.notify(said, markup=False)
        self._setting_reviewed(result)


class BundleCopyMixin:
    """Copy for Claude: write the debug bundle off the event loop, then copy its text.

    Mixed into a tab widget (Home, Errors). A second request while one bundle is being
    written only says so; it never starts another thread.
    """

    _bundle_busy = False

    def copy_for_claude(self) -> None:
        """Write the debug bundle in a worker and copy it (one at a time)."""
        if self._bundle_busy:
            self.app.notify(BUNDLE_BUSY_TEXT, markup=False)
            return
        self._bundle_busy = True
        self._copy_bundle()

    @work(thread=True, exclusive=True, group="bundle-copy")
    def _copy_bundle(self) -> None:
        try:
            path, text, copied = self.bridge.bundle()
        except BridgeError as err:
            card = err.card
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            card = unexpected_card(exc)
        else:
            with contextlib.suppress(RuntimeError):  # the app is closing
                self.app.call_from_thread(self._bundle_ready, path, text, copied)
            return
        with contextlib.suppress(RuntimeError):
            self.app.call_from_thread(self._bundle_failed, card)

    def _bundle_ready(self, path, text: str, copied: bool = False) -> None:
        self._bundle_busy = False
        if not self.is_attached:
            return
        self.app.copy_to_clipboard(text)  # OSC 52: helps over SSH, but can't say it worked
        where = clean(str(path))
        if copied:
            message = f"Debug bundle saved to {where} and copied for Claude."
        else:
            message = (
                f"Debug bundle saved to {where}. Copy it from there "
                "(this terminal can't reach the clipboard)."
            )
        self.app.notify(message, markup=False)

    def _bundle_failed(self, card: dict) -> None:
        self._bundle_busy = False
        if not self.is_attached:
            return
        code, summary = clean(card.get("code") or ""), clean(card.get("summary") or "")
        self.app.notify(
            f"The debug bundle couldn't be made: {code} {summary}", severity="error", markup=False
        )
