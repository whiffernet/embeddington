"""The control center's Claude tab: how Claude Code and Claude Desktop reach the server.

Two panels drawn from ``bridge.status()["claude"]``: Claude Code and Claude Desktop, each
with its state word, the interpreter Claude is wired to (and whether it exists), the MCP
mode and when Claude last connected. Two actions:

- **Test the tools** runs the health check child (``check --json``) and shows only its Claude
  rows, above all the server's smoke test (``mcp tools``).
- **Connect Claude Desktop** (shown when Desktop is installed and not wired) runs
  ``--desktop --yes`` on the second runner, the installer's own CLI. Desktop is wired only
  with a person at the keyboard, so that unattended run queues no change of its own; the tab
  still looks in Pending afterwards, opens the review of a ``desktop-config`` change that
  appeared during the run, and otherwise says plainly what to run in a terminal.

Nothing here writes a Claude config: a change goes through the engine's proposal path and the
review modal. Every worker result and callback first checks the tab is still attached. All
text from the engine or from files is untrusted: cleaned, shown as plain `Text`.
"""

from __future__ import annotations

import contextlib
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, Static

from installer.tui.bridge import BridgeError, one_line
from installer.tui.control import common
from installer.tui.control.common import (
    FlowFinished,
    FlowRunMixin,
    broken_panel,
    flow_card,
    line,
    relative_time,
    unexpected_card,
)
from installer.tui.review import ReviewModal
from installer.tui.widgets import CardView, StateWord, state_class

READING = "Reading…"
SOURCES = ("status", "pending")
PANEL_IDS = {"code": "#panel-code", "desktop": "#panel-desktop"}
PANELS = {"code": ("status",), "desktop": ("status",)}
MCP_MODE = "stdio — Claude starts the server when it needs it"
NOT_QUEUED = (
    "Nothing was queued. Claude Desktop is set up only with someone at the keyboard. "
    "In a terminal, run: embeddington-setup --desktop"
)
NO_TOOLS_ROW = "The check didn't report on the tools."
UNAVAILABLE = {
    "not installed": "Claude Desktop isn't installed on this computer.",
    "unsupported": "Claude Desktop isn't available on this kind of computer.",
}
# The check rows this tab shows, in order; "mcp tools" is the server's smoke test.
CLAUDE_ROWS = ("mcp python", "mcp tools")
# interpreter flag -> (the word, its colour class)
INTERPRETER_WORDS = {
    True: ("exists", "ok"),
    False: ("missing", "bad"),
    None: ("not checked", "info"),
}


def _when(seen: Any) -> str:
    """When Claude last connected, in words: ``3 hours ago``, ``never``, or the cleaned text."""
    if not seen:
        return "never"
    ago = relative_time(seen, now=common.now())
    return ago if ago is not None else one_line(seen, limit=30)


class ClaudeTab(FlowRunMixin, VerticalScroll):
    """Claude: Code and Desktop wiring, Test the tools, Connect Claude Desktop.

    Attributes:
        bridge: The engine bridge (or the demo's double).
        flows: The flow runner (or the demo's double).
        data: Each read's latest answer by source name: the engine's value or the
            `BridgeError` it raised. A source is missing until its first answer arrives.
    """

    DEFAULT_CSS = """
    ClaudeTab { padding: 0 1; }
    ClaudeTab Vertical, ClaudeTab Horizontal { height: auto; }
    ClaudeTab .panel { height: auto; border: round $primary; padding: 0 1; margin-bottom: 1; }
    ClaudeTab .line { height: auto; }
    ClaudeTab .w-ok { color: $success; }
    ClaudeTab .w-warn { color: $warning; }
    ClaudeTab .w-bad { color: $error; }
    ClaudeTab .w-info { color: $primary; }
    ClaudeTab .note { color: $text-muted; }
    ClaudeTab #claude-buttons { height: auto; margin-bottom: 1; }
    ClaudeTab #claude-buttons Button { margin-right: 2; }
    ClaudeTab #run-panel { display: none; }
    ClaudeTab #run-panel.shown { display: block; }
    ClaudeTab .svc-row { height: 1; }
    ClaudeTab .svc-row StateWord { margin-right: 1; }
    """

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge and the flow runner; nothing is read until `refresh_data`.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The `installer.tui.flows.FlowRunner` (or a demo double).
        """
        super().__init__(id="claude")
        self.bridge = bridge
        self.flows = flows
        self.data: dict[str, Any] = {}
        self._inflight: set[str] = set()
        self._again: set[str] = set()
        self._connecting = False  # a Connect Claude Desktop run is going (or just ended)
        self._connect_ok = False  # that run ended without a failure card
        self._waiting_before: set[str] | None = None  # Pending's ids when the run started
        self.init_run()

    # ---- layout -------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        """The two panels, the buttons and the run panel."""
        for name, title in (("code", "Claude Code"), ("desktop", "Claude Desktop")):
            panel = Vertical(
                Vertical(Static(READING, classes="note", markup=False), id=f"{name}-body"),
                id=f"panel-{name}",
                classes="panel",
            )
            panel.border_title = title
            yield panel
        with Horizontal(id="claude-buttons"):
            yield Button("Test the tools", id="test-tools", variant="primary")
            connect = Button("Connect Claude Desktop", id="connect-desktop")
            connect.display = False
            yield connect
        run = Vertical(id="run-panel", classes="panel")
        run.border_title = "Health check"
        with run:
            yield Static("", id="run-title", markup=False)
            yield Static("", id="run-steps", markup=False)
            yield Vertical(id="run-result")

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
        self._read(source)

    @work(thread=True, group="claude-read")
    def _read(self, source: str) -> None:
        """Make one engine read off the event loop and hand the answer back."""
        try:
            value = getattr(self.bridge, source)()
        except BridgeError as err:
            value = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            value = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):  # the app is closing
            self.app.call_from_thread(self._arrived, source, value)

    def _arrived(self, source: str, value: Any) -> None:
        """Take one answer (on the event loop) and redraw what it feeds."""
        if not self.is_attached:
            return
        self._inflight.discard(source)
        self.data[source] = value
        for name, sources in PANELS.items():
            if source in sources:
                self._draw(name)
        if source in self._again:
            self._again.discard(source)
            self._request(source)

    # ---- drawing ------------------------------------------------------------------

    def _draw(self, name: str) -> None:
        # Gone with the app closing: nothing to draw on. Any other missing widget is a bug.
        if not self.query(PANEL_IDS[name]):
            return
        try:
            widgets = self._build(name)
        except Exception as exc:  # noqa: BLE001 - odd data shows a card, never a traceback
            widgets = [broken_panel(exc)]
            self._show_connect(False)
        body = self.query_one(f"#{name}-body")
        body.remove_children()
        body.mount(*widgets)

    def _status(self) -> dict | BridgeError | None:
        """The status read: a dict, its `BridgeError`, or None before it arrives."""
        value = self.data.get("status")
        if value is None or isinstance(value, BridgeError):
            return value
        if not isinstance(value, dict):
            raise TypeError("status is not a document")
        return value

    def _build(self, name: str) -> list[Widget]:
        status = self._status()
        if status is None:
            return [Static(READING, classes="note", markup=False)]
        if isinstance(status, BridgeError):
            self._show_connect(False)
            return [CardView(status.card)]
        claude = status.get("claude") if isinstance(status.get("claude"), dict) else {}
        if name == "code":
            return self._code(claude)
        return self._desktop(claude)

    def _wiring(self, claude: dict) -> list[Widget]:
        """The interpreter and the MCP mode: the same for Code and Desktop."""
        word, css = INTERPRETER_WORDS.get(claude.get("mcp_python_ok"), INTERPRETER_WORDS[None])
        path = one_line(claude.get("mcp_python") or "", limit=50)
        return [
            line("interpreter", f"{path}  {word}".strip(), css),
            line("MCP mode", MCP_MODE),
        ]

    def _code(self, claude: dict) -> list[Widget]:
        word = one_line(claude.get("code") or "unknown", limit=30)
        return [
            line("state", word, state_class(word)),
            *self._wiring(claude),
            line("last connected", _when(claude.get("last_connected"))),
        ]

    def _desktop(self, claude: dict) -> list[Widget]:
        state = one_line(claude.get("desktop") or "unknown", limit=60)
        self._show_connect(state == "not wired")
        if state in UNAVAILABLE:
            return [
                line("state", state, "info"),
                Static(UNAVAILABLE[state], classes="note", markup=False),
            ]
        connected = state.startswith("connected ")
        word = "connected" if connected else state
        seen = state.removeprefix("connected ") if connected else None
        return [
            line("state", word, "ok" if connected else state_class(word)),
            *self._wiring(claude),
            line("last connected", _when(seen)),
        ]

    def _show_connect(self, shown: bool) -> None:
        for button in self.query("#connect-desktop"):
            button.display = shown

    # ---- Test the tools -----------------------------------------------------------

    def flow_started(self) -> None:
        """The buttons stay off while a run goes."""
        for button in self.query("#test-tools, #connect-desktop"):
            button.disabled = True

    def flow_ended(self) -> None:
        """The buttons are back; after a connect run, look for the change it queued."""
        for button in self.query("#test-tools, #connect-desktop"):
            button.disabled = False
        if self._connecting:
            self._connecting = False
            if self._connect_ok:
                self._look_for_change()

    def _check_widgets(self, code: int | None, doc: dict) -> list[Widget]:
        """The Claude rows of the check: each with its word and detail."""
        found = doc.get("rows")
        rows = [r for r in (found if isinstance(found, list) else []) if isinstance(r, dict)]
        if not rows and not doc.get("healthy"):
            return [CardView(flow_card("check", code, doc))]
        shown = [r for name in CLAUDE_ROWS for r in rows if r.get("name") == name]
        if not any(r.get("name") == "mcp tools" for r in shown):
            return [Static(NO_TOOLS_ROW, classes="line w-warn", markup=False), *self._rows(shown)]
        return self._rows(shown)

    @staticmethod
    def _rows(rows: list[dict]) -> list[Widget]:
        out: list[Widget] = []
        for row in rows:
            word = "OK" if row.get("ok") else ("WARN" if row.get("unknown") else "failed")
            name = one_line(row.get("name") or "", limit=30)
            detail = one_line(row.get("detail") or "", limit=60)
            out.append(
                Horizontal(
                    StateWord(word),
                    Static(Text(f"{name}  {detail}".rstrip()), markup=False),
                    classes="svc-row",
                )
            )
        return out

    # ---- Connect Claude Desktop ---------------------------------------------------

    def runner(self, verb: str) -> Any:
        """``desktop`` runs on the second runner the control center holds; the rest on ``flows``.

        Args:
            verb: ``check`` or ``desktop``.

        Returns:
            The flow runner for the verb.
        """
        if verb == "desktop":
            return getattr(self.screen, "desktop_flows", self.flows)
        return self.flows

    def connect_desktop(self) -> None:
        """Run ``--desktop --yes`` on the second runner, then look in Pending."""
        if self.flow_running:
            return
        waiting = self.data.get("pending")
        self._waiting_before = (
            {p.id for p in waiting} if isinstance(waiting, list) else None
        )  # unknown: any waiting desktop change is shown
        self._connecting = True
        self._connect_ok = False
        self.start_flow("desktop")
        if not self.flow_running:  # refused (another run is going)
            self._connecting = False

    def _desktop_widgets(self, code: int | None, doc: dict) -> list[Widget]:
        """The run's end: a card when the child failed; else nothing yet (Pending decides)."""
        if code == 0:
            self._connect_ok = True
            return []
        return [CardView(flow_card("desktop", code, doc))]

    def _look_for_change(self) -> None:
        self._read_waiting()

    @work(thread=True, group="claude-proposal")
    def _read_waiting(self) -> None:
        """Read Pending off the event loop after the connect run."""
        try:
            value: Any = self.bridge.pending()
        except BridgeError as err:
            value = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            value = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):
            self.app.call_from_thread(self._waiting_arrived, value)

    def _waiting_arrived(self, value: Any) -> None:
        """Open the review of a change the run queued, or say nothing was queued."""
        if not self.is_attached:
            return
        before = self._waiting_before
        if isinstance(value, BridgeError):
            widgets: list[Widget] = [CardView(value.card)]
        else:
            self.data["pending"] = value
            fresh = [
                p
                for p in value
                if getattr(p, "kind", None) == "desktop-config"
                and (before is None or p.id not in before)
            ]
            if fresh:
                self.app.push_screen(ReviewModal(self.bridge, fresh[0].id), self._review_closed)
                return
            widgets = [Static(NOT_QUEUED, classes="line w-warn", markup=False)]
        for result in self.query("#run-result"):
            result.mount(*widgets)

    def _review_closed(self, result: str | None) -> None:
        """The review closed: read again, and tell the other tabs when something was decided."""
        if not self.is_attached:
            return
        self.refresh_data()
        if result is not None:
            self.post_message(FlowFinished("review"))

    # ---- buttons ------------------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Test the tools, or Connect Claude Desktop."""
        event.stop()
        if event.button.id == "test-tools":
            self.start_flow("check")
        elif event.button.id == "connect-desktop":
            self.connect_desktop()
