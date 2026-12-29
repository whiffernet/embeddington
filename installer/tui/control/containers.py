"""The control center's Containers tab: the container runtimes, the services and their logs.

Four engine reads, each in a thread worker of its own: the findings (one row per container
runtime, with its evidence), the settings (the active runtime and where it came from), the
metrics (each service's state, memory meter and CPU) and the logs of one service (the last
`LOG_LINES` lines, in a `Log` that does no markup). A read that fails shows its error card in
place of what it feeds and never blanks the rest. A second request for a read still going only
marks it to run once more; a log answer for a service that is no longer picked is dropped.

**Who can connect** is one switch, drawn from the setting ``stack.network_access``. Turning
it on or off recreates the containers, so the engine queues it and its review opens at once.

Switching container apps in place is not in the app: the tab says how to do it from the
installer. Every worker result first checks the tab is still attached. All text from the
engine is untrusted: cleaned, shown as plain `Text`, never read as markup.
"""

from __future__ import annotations

import contextlib
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Log, Select, Static, Switch

from installer.tui.bridge import BridgeError, SettingView, clean, one_line
from installer.tui.control.common import (
    NAME_WIDTH,
    SaveSettingMixin,
    broken_panel,
    count,
    line,
    runtime_memory,
    unexpected_card,
)
from installer.tui.widgets import CardView, Meter, StateWord, finding_class

READING = "Reading…"
LOG_LINES = 100
LOG_KEPT = 500  # lines the Log widget keeps
SERVICES = ("qdrant", "arango", "embed")
SWITCH_TEXT = (
    "To switch container apps, run the installer again and pick another — "
    "the data is restored fresh on the new one."
)
UNREADABLE_LOGS = "The logs couldn't be read."
ACTIVE_KEY = "runtime.active"
NETWORK_KEY = "stack.network_access"
NETWORK_TEXT = {
    "off": "Only this computer can connect to your databases.",
    "on": (
        "Other computers on your network can connect to your databases. Qdrant and the search "
        "model have no login, so anyone on it can read, change or delete what Qdrant holds."
    ),
}
SOURCES = ("findings", "settings", "metrics", "logs")
PANEL_IDS = {
    "runtimes": "#panel-runtimes",
    "services": "#panel-services",
    "network": "#panel-network",
    "logs": "#panel-logs",
}
# Each panel and the reads it is drawn from.
PANELS = {
    "runtimes": ("findings", "settings"),
    "services": ("metrics",),
    "network": ("settings",),
    "logs": ("logs",),
}
RUNTIME_PREFIX = "runtime:"


def cpu_text(value: Any) -> str:
    """The CPU use as ``cpu 3.2%``, or ``cpu —`` when it isn't a number.

    Args:
        value: The service's ``cpu_percent`` (any type: it comes from the runtime).

    Returns:
        The text.
    """
    ok = isinstance(value, int | float) and not isinstance(value, bool)
    return f"cpu {value:.1f}%" if ok else "cpu —"


def evidence_text(evidence: Any) -> str:
    """A finding's evidence as one cleaned line, ``key value · key value``.

    Args:
        evidence: The finding's ``evidence`` dict (any shape).

    Returns:
        The line, or an empty string when there is nothing to say.
    """
    if not isinstance(evidence, dict):
        return ""
    return one_line(" · ".join(f"{k} {v}" for k, v in evidence.items()), limit=70)


class ContainersTab(SaveSettingMixin, VerticalScroll):
    """Containers: runtimes, active runtime, services, who can connect, logs.

    Attributes:
        bridge: The engine bridge (or the demo's double).
        flows: The flow runner (unused here; every tab is built the same way).
        data: Each read's latest answer by source name: the engine's value or the
            `BridgeError` it raised. A source is missing until its first answer arrives.
    """

    DEFAULT_CSS = """
    ContainersTab { padding: 0 1; }
    ContainersTab Vertical, ContainersTab Horizontal { height: auto; }
    ContainersTab .panel { height: auto; border: round $primary; padding: 0 1; margin-bottom: 1; }
    ContainersTab .line { height: auto; }
    ContainersTab .w-ok { color: $success; }
    ContainersTab .w-warn { color: $warning; }
    ContainersTab .w-bad { color: $error; }
    ContainersTab .w-info { color: $primary; }
    ContainersTab .note { color: $text-muted; }
    ContainersTab .svc-row { height: 1; }
    ContainersTab .svc-row StateWord { margin-right: 1; }
    ContainersTab .svc-name { width: 18; }
    ContainersTab .evidence { color: $text-muted; padding-left: 14; }
    ContainersTab #network-row { height: 3; }
    ContainersTab #network-label { width: auto; padding: 1 1 0 0; }
    ContainersTab #network-word { width: 5; padding-top: 1; }
    ContainersTab #log-service { width: 24; margin-bottom: 1; }
    ContainersTab #service-log { height: 14; }
    """

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge; nothing is read until `refresh_data`.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The flow runner (or a demo double).
        """
        super().__init__(id="containers")
        self.bridge = bridge
        self.flows = flows
        self.data: dict[str, Any] = {}
        self._inflight: set[str] = set()
        self._again: set[str] = set()
        self._service = SERVICES[0]  # the service whose logs are shown
        self._network = False  # what the engine says; a switch change equal to it is ours
        self._network_read_card = False

    # ---- layout -------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        """The runtimes, the services, who can connect, the logs and the line about switching."""
        for name, title in (("runtimes", "Container runtimes"), ("services", "Services")):
            panel = Vertical(
                Vertical(Static(READING, classes="note", markup=False), id=f"{name}-body"),
                id=f"panel-{name}",
                classes="panel",
            )
            panel.border_title = title
            yield panel
        network = Vertical(id="panel-network", classes="panel")
        network.border_title = "Who can connect"
        with network:
            with Horizontal(id="network-row"):
                yield Static("", id="network-label", markup=False)
                yield Switch(False, id="network", disabled=True, animate=False)
                yield Static("", id="network-word", markup=False)
            yield Static(READING, id="network-note", classes="note", markup=False)
            yield Vertical(id="network-card")
        logs = Vertical(id="panel-logs", classes="panel")
        logs.border_title = f"Logs (last {LOG_LINES} lines)"
        with logs:
            yield Select(
                [(name, name) for name in SERVICES],
                allow_blank=False,
                value=self._service,
                id="log-service",
            )
            yield Static("", id="logs-note", classes="note", markup=False)
            yield Vertical(id="logs-card")
            yield Log(id="service-log", highlight=False, max_lines=LOG_KEPT)
        yield Static(SWITCH_TEXT, classes="note", markup=False)

    # ---- reading ------------------------------------------------------------------

    def refresh_data(self) -> None:
        """Read everything again (a read still in flight runs once more when it ends)."""
        for source in SOURCES:
            self._request(source)

    def _request(self, source: str) -> None:
        if source in self._inflight:
            self._again.add(source)
            return
        self._inflight.add(source)
        self._read(source, self._service)

    @work(thread=True, group="containers-read")
    def _read(self, source: str, service: str) -> None:
        """Make one engine read off the event loop and hand the answer back."""
        try:
            if source == "logs":
                value: Any = self.bridge.logs(service, LOG_LINES)
            else:
                value = getattr(self.bridge, source)()
        except BridgeError as err:
            value = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            value = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):  # the app is closing
            self.app.call_from_thread(self._arrived, source, service, value)

    def _arrived(self, source: str, service: str, value: Any) -> None:
        """Take one answer (on the event loop) and redraw what it feeds."""
        if not self.is_attached:
            return
        self._inflight.discard(source)
        if (
            source != "logs" or service == self._service
        ):  # a log answer for a service no longer picked is dropped
            self.data[source] = value
            for name, sources in PANELS.items():
                if source in sources:
                    self._draw(name)
            if source in self._again:
                self._again.discard(source)
                self._request(source)
        else:
            self._again.discard(source)
            self._request(source)

    def on_select_changed(self, event: Select.Changed) -> None:
        """The person picked another service: read its logs."""
        event.stop()
        if event.select.id != "log-service" or not isinstance(event.value, str):
            return
        if event.value == self._service:
            return
        self._service = event.value
        self._request("logs")

    # ---- drawing ------------------------------------------------------------------

    def _draw(self, name: str) -> None:
        # Gone with the app closing: nothing to draw on. Any other missing widget is a bug.
        if not self.query(PANEL_IDS[name]):
            return
        try:
            if name == "logs":
                self._draw_logs()
            elif name == "network":
                self._draw_network()
            else:
                self._replace(f"#{name}-body", self._build(name))
        except Exception as exc:  # noqa: BLE001 - odd data shows a card, never a traceback
            card = broken_panel(exc)
            if name in ("logs", "network"):
                self._replace(f"#{name}-card", [card])
            else:
                self._replace(f"#{name}-body", [card])

    def _replace(self, selector: str, widgets: list[Widget]) -> None:
        container = self.query_one(selector)
        container.remove_children()
        container.mount(*widgets)

    def _build(self, name: str) -> list[Widget]:
        if name == "runtimes":
            return self._runtimes()
        return self._services()

    def _runtimes(self) -> list[Widget]:
        found, views = self.data.get("findings"), self.data.get("settings")
        if found is None and views is None:
            return [Static(READING, classes="note", markup=False)]
        out: list[Widget] = []
        if isinstance(found, BridgeError):
            out.append(CardView(found.card))
        elif found is not None:
            rows = [f for f in found if str(getattr(f, "key", "")).startswith(RUNTIME_PREFIX)]
            if not rows:
                out.append(Static("No container runtime found.", classes="note", markup=False))
            for finding in rows:
                text = one_line(f"{finding.label}  {finding.value}", limit=60)
                out.append(
                    Horizontal(
                        StateWord(finding.state, tone=finding_class(finding.ok, finding.state)),
                        Static(Text(text), markup=False),
                        classes="svc-row",
                    )
                )
                extra = evidence_text(finding.evidence)
                if extra:
                    out.append(Static(Text(extra), classes="evidence", markup=False))
        out.append(self._active(views))
        return out

    @staticmethod
    def _active(views: Any) -> Widget:
        """The runtime in use, from the settings, with where that came from."""
        if views is None:
            return line("active runtime", "reading…")
        if isinstance(views, BridgeError):
            return CardView(views.card)
        view = next((v for v in views if isinstance(v, SettingView) and v.key == ACTIVE_KEY), None)
        if view is None:
            return line("active runtime", "unknown")
        how = one_line(view.source, limit=20)
        note = one_line(view.evidence or "", limit=50)
        shown = f"{one_line(view.value, limit=30)} ({how}{': ' + note if note else ''})"
        return line("active runtime", shown, "ok")

    def _services(self) -> list[Widget]:
        metrics = self.data.get("metrics")
        if metrics is None:
            return [Static(READING, classes="note", markup=False)]
        if isinstance(metrics, BridgeError):
            return [CardView(metrics.card)]
        if not isinstance(metrics, dict):
            raise TypeError("metrics is not a document")
        services = metrics.get("services")
        if not isinstance(services, list):
            unavailable = metrics.get("unavailable")
            card = unavailable.get("services") if isinstance(unavailable, dict) else None
            return [CardView(card) if isinstance(card, dict) else line("services", "not read")]
        out: list[Widget] = []
        for row in (r for r in services if isinstance(r, dict)):
            name = one_line(row.get("name") or "?", limit=NAME_WIDTH - 2)
            state = one_line(row.get("state") or "unknown", limit=13)
            out.append(
                Horizontal(
                    Static(Text(name), classes="svc-name", markup=False),
                    StateWord(state),
                    Meter(
                        "memory",
                        count(row.get("mem_used_bytes")),
                        count(row.get("mem_limit_bytes")),
                    ),
                    Static(Text(f" {cpu_text(row.get('cpu_percent'))}"), markup=False),
                    classes="svc-row",
                )
            )
        if not out:
            return [Static("No services found.", classes="note", markup=False)]
        return [*out, *runtime_memory(metrics)]

    # ---- who can connect ----------------------------------------------------------

    def _draw_network(self) -> None:
        if self._saving:
            return  # the read that follows the save draws it
        views = self.data.get("settings")
        switch = self.query_one("#network", Switch)
        note = self.query_one("#network-note", Static)
        if isinstance(views, BridgeError):
            note.update("Not available.")
            self._replace("#network-card", [CardView(views.card)])
            self._network_read_card = True
            switch.disabled = True
            return
        if self._network_read_card:  # a failed read's card goes; a failed save's stays
            self.query_one("#network-card").remove_children()
            self._network_read_card = False
        view = next((v for v in views if isinstance(v, SettingView) and v.key == NETWORK_KEY), None)
        switch.disabled = view is None or not view.changeable
        if view is None:
            note.update("Not available.")
            return
        self._network = view.value == "on"
        switch.value = self._network
        word = "on" if self._network else "off"
        self.query_one("#network-label", Static).update(Text(one_line(view.label, limit=40)))
        self.query_one("#network-word", Static).update(word)
        note.update(NETWORK_TEXT[word])

    def on_switch_changed(self, event: Switch.Changed) -> None:
        """The person flipped the switch: ask the engine, unless it is our own redraw."""
        event.stop()
        if event.switch.id != "network" or self._saving or event.value == self._network:
            return
        self.save_setting(NETWORK_KEY, "on" if event.value else "off")

    def save_started(self) -> None:
        """The switch stays off limits until the read after the write."""
        self.query_one("#network-card").remove_children()
        self.query_one("#network", Switch).disabled = True

    def save_failed(self, card: dict) -> None:
        """Show the engine's card under the switch."""
        if self.query("#panel-network"):  # gone as the app closes: nowhere to show it
            self._replace("#network-card", [CardView(card)])

    # ---- the logs -----------------------------------------------------------------

    def _draw_logs(self) -> None:
        value = self.data.get("logs")
        log = self.query_one("#service-log", Log)
        note = self.query_one("#logs-note", Static)
        self.query_one("#logs-card").remove_children()
        log.clear()
        if isinstance(value, BridgeError):
            note.update("")
            self._replace("#logs-card", [CardView(value.card)])
            return
        text, readable = value
        note.update("" if readable else UNREADABLE_LOGS)
        log.write_lines([clean(one) for one in str(text).splitlines()])
