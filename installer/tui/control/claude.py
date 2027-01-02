"""The control center's Claude tab: how Claude Code and Claude Desktop reach the server.

Two panels drawn from ``bridge.status()["claude"]``: Claude Code and Claude Desktop, each
with its state word. Claude Code also shows the interpreter this clone expects (and whether
Claude's registration points at it), when any Claude app last connected; the MCP mode is
shown only for a wired client. Two actions:

- **Test the tools** runs the health check child (``check --json``) and shows only its Claude
  rows, above all the server's smoke test (``mcp tools``).
- **Review connecting Claude Desktop** (shown when Desktop is installed and not wired, and for
  Desktop on Windows when its entry isn't this install's or a folder wasn't looked into) first
  reads Pending; when a ``desktop-config`` change already waits it says so and points to
  Pending. Otherwise it runs ``propose desktop-config --json`` through the flow runner
  (the engine's own queueing verb) and opens the review of the change it returns, on Not now.
  The person approves in the review; pressing the button never applies anything.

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

from installer.tui.bridge import USER_SCOPE_NAME, BridgeError, clean, one_line
from installer.tui.control import common
from installer.tui.control.common import (
    FlowRunMixin,
    broken_panel,
    desktop_note,
    flow_card,
    late_cards,
    line,
    on_windows,
    read_after_review,
    relative_time,
    unexpected_card,
    windows_lines,
)
from installer.tui.review import ReviewModal
from installer.tui.widgets import CardView, StateWord, state_class

READING = "Reading…"
SOURCES = ("status",)
PANEL_IDS = {"code": "#panel-code", "desktop": "#panel-desktop"}
PANELS = {"code": ("status",), "desktop": ("status",)}
MCP_MODE = "stdio — Claude starts the server when it needs it"
ALREADY_WAITING = "A change to connect Claude Desktop is already waiting. Press p to open Pending."
NO_CHANGE = "Claude Desktop needs no change."
NO_CHANGE_SEEN = "Nothing needs a change in the folders I could look at."
ON_WINDOWS = "on Windows"
NOT_ON_WINDOWS = "Claude Desktop isn't installed on Windows."
# States of Claude Desktop on Windows that the change can do something about.
OFFERED_ON_WINDOWS = ("not registered", "out of date", "another install")
CONNECT_LABEL = "Review connecting Claude Desktop"
NO_TOOLS_ROW = "The check didn't report on the tools."
UNAVAILABLE = {
    "not installed": "Claude Desktop isn't installed on this computer.",
    "unsupported": "Claude Desktop isn't available on this kind of computer.",
}
# The check rows this tab shows, in order; "mcp tools" is the server's smoke test.
CLAUDE_ROWS = ("mcp python", "mcp tools")
# registration check -> (the words, their colour class). False covers two causes the engine
# does not tell apart: the interpreter is gone, or Claude is wired to another one.
INTERPRETER_WORDS = {
    True: ("exists", "ok"),
    False: ("not the one Claude uses, or missing", "bad"),
    None: ("not checked", "info"),
}
WIRED_CODE = ("registered",)
CONNECTED_WORDS = {True: ("it can connect", "ok"), False: ("it can't connect", "bad")}
SAMPLE_QUESTION = "What does embeddington_status say?"
LOOK_TEXT = (
    f"In Claude Code: start a new session and type /mcp. It is listed as {USER_SCOPE_NAME}. It "
    "is an MCP server, so it isn't under /plugin.\n"
    f"To try it, ask Claude: {SAMPLE_QUESTION}\n"
    f"In a terminal: claude mcp get {USER_SCOPE_NAME}"
)
CANT_CONNECT_TEXT = "Claude Code has it, but can't start it. Press Test the tools to see why."
ADD_TEXT = "To add it, run in a terminal: embeddington-setup --repair, and say yes to Claude."


def _wired_desktop(state: str) -> bool:
    """Whether Desktop's state word means it is wired (an entry or a connection exists)."""
    return state.startswith("connected") or state == "wired, never connected"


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
        self._looking = False  # Pending is being read for the connect button
        self._proposal_id: str | None = None  # the change the propose run returned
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
            connect = Button(CONNECT_LABEL, id="connect-desktop")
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
            return [*self._code(claude), *map(CardView, late_cards(status, "claude"))]
        return self._desktop(claude)

    @staticmethod
    def _mode(wired: bool) -> list[Widget]:
        """The MCP mode, only for a client that is wired: otherwise there is no mode to name."""
        return [line("MCP mode", MCP_MODE)] if wired else []

    def _code(self, claude: dict) -> list[Widget]:
        word = one_line(claude.get("code") or "unknown", limit=30)
        shown, css = INTERPRETER_WORDS.get(claude.get("mcp_python_ok"), INTERPRETER_WORDS[None])
        path = one_line(claude.get("mcp_python") or "", limit=40)
        wired = word in WIRED_CODE
        rows = [line("state", word, state_class(word))]
        if wired and claude.get("code_settings"):
            rows.append(line("settings file", claude["code_settings"]))
        if claude.get("code_connected") in CONNECTED_WORDS:
            rows.append(line("Claude Code says", *CONNECTED_WORDS[claude["code_connected"]]))
        rows += [
            line("expected python", f"{path}  {shown}".strip(), css),
            *self._mode(wired),
            line("last seen by any Claude app", _when(claude.get("last_connected"))),
        ]
        windows = on_windows(claude, "code")
        rows += windows_lines(ON_WINDOWS, windows)
        if windows is not None and windows.fix:
            rows.append(Static(windows.fix, classes="note", markup=False))
        note = self._code_note(word, claude.get("code_connected"))
        if note is not None:
            rows.append(Static(note, classes="note", markup=False))
        return rows

    @staticmethod
    def _code_note(word: str, connected: bool | None) -> str | None:
        """What to do next about Claude Code's state, or None when there is nothing to do."""
        if word == "not registered":
            return ADD_TEXT
        if word not in WIRED_CODE:
            return None
        return CANT_CONNECT_TEXT if connected is False else LOOK_TEXT

    def _desktop_on_windows(self, claude: dict) -> list[Widget]:
        """The panel inside WSL2, where Claude Desktop is a program of Windows."""
        windows, found = claude["windows"], on_windows(claude, "desktop")
        state = windows.get("desktop")
        self._show_connect(state in OFFERED_ON_WINDOWS or bool(windows.get("desktop_unseen")))
        if found is None:
            return [Static(NOT_ON_WINDOWS, classes="note", markup=False)]
        return [*windows_lines(ON_WINDOWS, found), *self._mode(found.mark == "ok")]

    def _desktop(self, claude: dict) -> list[Widget]:
        if isinstance(claude.get("windows"), dict):
            return self._desktop_on_windows(claude)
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
            *self._mode(_wired_desktop(state)),
            line("last connected", _when(seen)),
            *desktop_note(claude),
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
        """The buttons are back; a propose run that returned a change opens its review."""
        for button in self.query("#test-tools, #connect-desktop"):
            button.disabled = False
        waiting, self._proposal_id = self._proposal_id, None
        if waiting is not None:
            self.app.push_screen(ReviewModal(self.bridge, waiting), self._review_closed)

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

    def connect_desktop(self) -> None:
        """Read Pending now; propose the Desktop change unless one already waits."""
        if self.flow_running or self._looking:
            return
        self._looking = True
        for button in self.query("#connect-desktop"):
            button.disabled = True
        self._read_waiting()

    @work(thread=True, group="claude-proposal")
    def _read_waiting(self) -> None:
        """Read Pending off the event loop (fresh, not the tab's last read)."""
        try:
            value: Any = self.bridge.pending()
        except BridgeError as err:
            value = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            value = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):
            self.app.call_from_thread(self._waiting_arrived, value)

    def _waiting_arrived(self, value: Any) -> None:
        """Say a change already waits, show a card, or start the propose run."""
        self._looking = False
        if not self.is_attached:
            return
        for button in self.query("#connect-desktop"):
            button.disabled = self.flow_running
        if isinstance(value, BridgeError):
            self._say([CardView(value.card)])
        elif any(getattr(p, "kind", None) == "desktop-config" for p in value):
            self._say([Static(ALREADY_WAITING, classes="line w-warn", markup=False)])
        else:
            self.start_flow("desktop")

    def _say(self, widgets: list[Widget]) -> None:
        """Show ``widgets`` in the run panel's result area (opening the panel)."""
        for panel in self.query("#run-panel"):
            panel.border_title = "Claude Desktop"
            panel.add_class("shown")
        for title in self.query("#run-title"):
            title.update("")
        for steps in self.query("#run-steps"):
            steps.display = False
        for result in self.query("#run-result"):
            result.remove_children()
            result.mount(*widgets)

    def _desktop_widgets(self, code: int | None, doc: dict) -> list[Widget]:
        """The propose run's end: the change to review, nothing to do, or the engine's card."""
        proposal = doc.get("proposal") if isinstance(doc.get("proposal"), dict) else {}
        pid = proposal.get("id")
        if code == 3 and isinstance(pid, str) and proposal.get("status") == "pending":
            self._proposal_id = pid
            return [
                Static("Review the change in the window that opened.", classes="line", markup=False)
            ]
        if code == 0 and doc.get("left_out"):
            left = [clean(str(text)) for text in doc["left_out"]]
            said = [Static(text, classes="line", markup=False) for text in left]
            return [Static(NO_CHANGE_SEEN, classes="line w-warn", markup=False), *said]
        if code == 0:
            return [Static(NO_CHANGE, classes="line w-ok", markup=False)]
        return [CardView(flow_card("desktop", code, doc))]

    def _review_closed(self, result: str | None) -> None:
        """The review closed: read again."""
        if self.is_attached:
            read_after_review(self, result)

    # ---- buttons ------------------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Test the tools, or review connecting Claude Desktop."""
        event.stop()
        if event.button.id == "test-tools":
            self.start_flow("check")
        elif event.button.id == "connect-desktop":
            self.connect_desktop()
