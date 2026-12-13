"""The control center's Data tab: what the graph holds, and what it takes on disk.

One section per held release (counts, then a bar chart of its entity types and one of its
relationships), then the volumes and the free disk. Everything comes from one engine read
(``bridge.metrics()``), taken in a thread worker. A failed read shows its error card in
place of the numbers; a section the engine could not read (the graph, the volumes, the
disk) shows its own card and leaves the rest drawn. Names and counts are untrusted: they
are cleaned, shown as plain `Text`, and never read as markup.

Reads never pile up: a second request while one is going only marks it to run once more.
A late answer after the tab is gone changes nothing.
"""

from __future__ import annotations

import contextlib
from typing import Any

from textual import work
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Static

from installer.tui.bridge import BridgeError, human_size, one_line
from installer.tui.control.common import broken_panel, count, line, unexpected_card
from installer.tui.widgets import BarChart, CardView

CHART_WIDTH = 30
NAME_LIMIT = 40
READING = "Reading…"
MAX_CHART_ROWS = 12  # the engine keeps its top 12; a longer list is cut here too
TYPES_TITLE = "Entity types"
PREDICATES_TITLE = "Relationships"


def chart_rows(raw: Any) -> list[tuple[str, int]]:
    """The ``(label, count)`` pairs of a chart, skipping any entry that isn't one.

    Args:
        raw: What the engine gave for ``types`` or ``predicates`` (any shape).

    Returns:
        The rows whose count is a whole number, in the engine's order.
    """
    rows = []
    for entry in raw if isinstance(raw, list | tuple) else []:
        if isinstance(entry, list | tuple) and len(entry) == 2 and count(entry[1]) is not None:
            rows.append((str(entry[0]), entry[1]))
    return rows[:MAX_CHART_ROWS]


class DataTab(VerticalScroll):
    """Data: counts and charts per release, volumes and free disk.

    Attributes:
        bridge: The engine bridge (or the demo's double).
        flows: The flow runner (unused here; every tab is built the same way).
        data: The latest answer by source name (``metrics``): the engine's document or the
            `BridgeError` it raised. Missing until the first answer arrives.
    """

    DEFAULT_CSS = """
    DataTab { padding: 0 1; }
    DataTab Vertical { height: auto; }
    DataTab .panel { height: auto; border: round $primary; padding: 0 1; margin-bottom: 1; }
    DataTab .line { height: auto; }
    DataTab .w-bad { color: $error; }
    DataTab .chart-title { color: $secondary; text-style: bold; padding-top: 1; }
    DataTab .note { color: $text-muted; }
    DataTab .panel-title { color: $primary; text-style: bold; }
    """

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge; nothing is read until `refresh_data`.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The flow runner (or a demo double).
        """
        super().__init__(id="data")
        self.bridge = bridge
        self.flows = flows
        self.data: dict[str, Any] = {}
        self._inflight: set[str] = set()
        self._again: set[str] = set()

    def compose(self) -> ComposeResult:
        """One body that is redrawn whenever the metrics arrive."""
        yield Vertical(Static(READING, classes="note", markup=False), id="data-body")

    # ---- reading ------------------------------------------------------------------

    def refresh_data(self) -> None:
        """Read the metrics again (a read still in flight runs once more when it ends)."""
        if "metrics" in self._inflight:
            self._again.add("metrics")
            return
        self._inflight.add("metrics")
        self._read()

    @work(thread=True, group="data-read")
    def _read(self) -> None:
        """Make the engine read off the event loop and hand the answer back."""
        try:
            value = self.bridge.metrics()
        except BridgeError as err:
            value = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            value = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):  # the app is closing
            self.app.call_from_thread(self._arrived, value)

    def _arrived(self, value: Any) -> None:
        """Take the answer (on the event loop) and redraw."""
        if not self.is_attached:
            return
        self._inflight.discard("metrics")
        self.data["metrics"] = value
        self._draw()
        if "metrics" in self._again:
            self._again.discard("metrics")
            self.refresh_data()

    # ---- drawing ------------------------------------------------------------------

    def _draw(self) -> None:
        try:
            widgets = self._build()
        except Exception as exc:  # noqa: BLE001 - odd data shows a card, never a traceback
            widgets = [broken_panel(exc)]
        body = self.query("#data-body")
        if not body:  # the app is closing: nothing left to draw on
            return
        container = body.first()
        container.remove_children()
        container.mount(*widgets)

    def _build(self) -> list[Widget]:
        metrics = self.data.get("metrics")
        if isinstance(metrics, BridgeError):
            return [CardView(metrics.card)]
        if not isinstance(metrics, dict):
            raise TypeError("metrics is not a document")
        unavailable = (
            metrics.get("unavailable") if isinstance(metrics.get("unavailable"), dict) else {}
        )
        return [
            *self._graph(metrics.get("graph"), unavailable),
            self._storage(metrics, unavailable),
        ]

    def _graph(self, graph: Any, unavailable: dict) -> list[Widget]:
        """One section per release, or the graph's card when it could not be counted."""
        if not isinstance(graph, list):
            card = unavailable.get("graph")
            body = CardView(card) if isinstance(card, dict) else line("graph", "not counted")
            return [self._panel("Knowledge graph", [body])]
        sections = []
        for row in (r for r in graph if isinstance(r, dict)):
            name = one_line(row["release"], limit=NAME_LIMIT) if row.get("release") else None
            sections.append(self._release(name or "Single feed", row))
        return sections or [self._panel("Knowledge graph", [line("releases", "none held")])]

    def _release(self, name: str, row: dict) -> Vertical:
        parts = []
        for label, key in (
            ("vectors", "points"),
            ("entities", "entities"),
            ("relationships", "edges"),
        ):
            number = count(row.get(key))
            parts.append(f"{number:,} {label}" if number is not None else f"— {label}")
        body: list[Widget] = [Static(" · ".join(parts), classes="line", markup=False)]
        for title, key in ((TYPES_TITLE, "types"), (PREDICATES_TITLE, "predicates")):
            rows = chart_rows(row.get(key))
            body.append(Static(title, classes="chart-title", markup=False))
            body.append(
                BarChart(rows, width=CHART_WIDTH)
                if rows
                else Static("Nothing counted.", classes="note", markup=False)
            )
        return self._panel(name, body, classes="release panel")

    def _storage(self, metrics: dict, unavailable: dict) -> Vertical:
        body: list[Widget] = []
        volumes = metrics.get("volumes")
        if isinstance(volumes, list):
            for vol in (v for v in volumes if isinstance(v, dict)):
                size = count(vol.get("bytes"))
                shown = human_size(size) if size is not None and size >= 0 else "—"
                name = one_line(vol.get("name") or "", limit=NAME_LIMIT)
                body.append(Static(f"{name} · {shown}", classes="line volume", markup=False))
            if not body:
                body.append(Static("No volumes yet.", classes="note", markup=False))
        free = count(metrics.get("disk_free_bytes"))
        if free is not None and free >= 0:
            body.append(Static(f"Disk free {human_size(free)}", classes="line", markup=False))
        for section in ("volumes", "disk_free_bytes"):
            if isinstance(unavailable.get(section), dict):
                body.append(CardView(unavailable[section]))
        return self._panel("Disk", body)

    @staticmethod
    def _panel(title: str, body: list[Widget], classes: str = "panel") -> Vertical:
        """A bordered section headed by ``title`` (a Static, so a name is never markup)."""
        head = Static(title, classes="panel-title", markup=False)
        return Vertical(head, *body, classes=classes)
