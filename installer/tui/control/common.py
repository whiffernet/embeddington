"""What every control-center tab shares: the tab list, the messages tabs send, the placeholder.

A tab is a widget built by a function in `TAB_BUILDERS` (see `installer.tui.control`). It
may define ``refresh_data()``, which the shell calls on mount, on ``r`` and whenever a flow
finishes, and it may post `CountsChanged` to update the ``Errors (N)`` and ``Pending (N)``
tab labels.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from installer.tui.bridge import BridgeError, clean, make_card, one_line
from installer.tui.install.run import UNEXPECTED_FIX
from installer.tui.widgets import CardView

NAME_WIDTH = 18
STOP_RUN_QUESTION = "A run is still going. Stop it?"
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


class FlowFinished(Message):
    """A tab's child flow (update, check) ended; every tab reads its data again.

    Attributes:
        verb: The flow's verb, such as ``update``.
    """

    def __init__(self, verb: str) -> None:
        super().__init__()
        self.verb = verb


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
    shown = f"{label:<{NAME_WIDTH}}{one_line(value, limit=70)}"
    return Static(Text(shown), classes=f"line w-{word_class or 'none'}", markup=False)


def card_line(err: BridgeError) -> Static:
    """A compact stand-in for a card shown in full somewhere else."""
    code = clean(err.card.get("code") or "")
    return Static(
        Text(f"Not available: {code} {clean(err.card.get('summary') or '')}"),
        classes="line w-bad",
        markup=False,
    )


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


class StopRunConfirm(ModalScreen[bool]):
    """Ask before stopping a running update or check; True for Yes. Starts on No."""

    BINDINGS = [Binding("escape", "no", "No")]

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

    def on_mount(self) -> None:
        """Start on No: a stray Enter must never stop a run."""
        self.query_one("#no", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Yes stops the run; No leaves it going."""
        event.stop()
        self.dismiss(event.button.id == "yes")

    def action_no(self) -> None:
        """Escape is No."""
        self.dismiss(False)
