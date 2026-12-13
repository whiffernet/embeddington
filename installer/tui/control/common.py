"""What every control-center tab shares: the tab list, the messages tabs send, the placeholder.

A tab is a widget built by a function in `TAB_BUILDERS` (see `installer.tui.control`). It
may define ``refresh_data()``, which the shell calls on mount, on ``r`` and whenever a flow
finishes, and it may post `CountsChanged` to update the ``Errors (N)`` and ``Pending (N)``
tab labels.
"""

from __future__ import annotations

from dataclasses import dataclass

from textual.message import Message
from textual.widgets import Static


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
