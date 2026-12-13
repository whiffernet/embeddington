"""The control center's Home tab: the whole install at a glance.

Seven panels (local stack, knowledge graph, Claude, updates, run history, graph growth,
notices) and three actions (update now, health check, copy for Claude). Every panel is drawn
from one of five engine reads (status, metrics, history, pending, cards), each in a thread
worker of its own: a read that fails shows its error card in place of the panels it feeds
and never blanks the others.

Reads never pile up: a second request for a read that is still going only marks it to run
once more when it ends. Every worker result first checks the tab is still attached, so a
late answer after the tab is gone changes nothing.

The update and the health check run as child flows (``update --yes --json``,
``check --json``) through the flow runner, one at a time, with their steps shown in a
compact panel. All text from the engine or from files is untrusted: it is cleaned, shown as
plain `Text`, and never read as markup.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import date, datetime, timezone
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, Static

from installer.tui.bridge import (
    UPDATE_STEPS,
    BridgeError,
    clean,
    make_card,
    one_line,
)
from installer.tui.control.common import CountsChanged, FlowFinished
from installer.tui.install.run import UNEXPECTED_FIX, receipt_lines
from installer.tui.widgets import (
    STEP_MARKS,
    BarChart,
    CardView,
    HistorySquares,
    Meter,
    StateWord,
    format_size,
    state_class,
)

GROWTH_RUNS = 12
GROWTH_BAR = 30
HISTORY_READ = 30
NAME_WIDTH = 18
RETIRES_TEXT = "This install's release feed retires on {date}. Move to all releases…"
RETIRED_TEXT = "This install's release feed retired on {date}. Move to all releases…"
STOP_RUN_QUESTION = "A run is still going. Stop it?"
SOURCES = ("status", "metrics", "history", "pending", "cards")
# Each panel and the reads it is drawn from.
PANELS = {
    "stack": ("status", "metrics"),
    "kg": ("metrics",),
    "claude": ("status",),
    "updates": ("status",),
    "runs": ("history",),
    "growth": ("history",),
    "counts": ("cards", "pending"),
    "fix": ("status",),
}
READING = "Reading…"
TIER_CLASSES = {"fresh": "ok", "stale": "warn", "very-stale": "bad", "unknown": "info"}


def today() -> date:
    """Today's date; tests replace it with a fixed one.

    Returns:
        The current UTC date.
    """
    return now().date()


def retire_notice(value: Any, *, today: date | None = None) -> str | None:
    """The retiring-feed sentence for a saved end date, or None when it isn't a real date.

    Args:
        value: What the bridge read (any type: it comes from a file).
        today: The date to compare with (default: today).

    Returns:
        ``retires on`` for today or later, ``retired on`` for a past date, with the date
        as ``YYYY-MM-DD``; None for a non-string or text that isn't an ISO date.
    """
    if not isinstance(value, str):
        return None
    try:
        when = date.fromisoformat(value.strip())
    except ValueError:
        return None
    text = RETIRES_TEXT if when >= (today or globals()["today"]()) else RETIRED_TEXT
    return text.format(date=when.isoformat())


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


def _count(value: Any) -> int | None:
    """``value`` when it is a real whole number, else None (bool is not a count)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _total(rows: list, key: str) -> int:
    """The sum of ``key`` over the rows that carry a whole number for it."""
    return sum(_count(r.get(key)) or 0 for r in rows if isinstance(r, dict))


def _line(label: str, value: str, word_class: str | None = None) -> Static:
    """One ``label  value`` line, the value's colour set by ``word_class`` (plain text)."""
    shown = f"{label:<{NAME_WIDTH}}{one_line(value, limit=70)}"
    return Static(Text(shown), classes=f"line w-{word_class or 'none'}", markup=False)


def _card_line(err: BridgeError) -> Static:
    """A compact stand-in for a card shown in full somewhere else on Home."""
    code = clean(err.card.get("code") or "")
    return Static(
        Text(f"Not available: {code} {clean(err.card.get('summary') or '')}"),
        classes="line w-bad",
        markup=False,
    )


def _broken_panel(exc: Exception) -> CardView:
    """The card for a panel whose data had a shape it couldn't draw."""
    return CardView(
        make_card(
            "EMB-99",
            f"This panel couldn't be drawn ({type(exc).__name__}).",
            UNEXPECTED_FIX,
            fix_command="embeddington bundle",
        )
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


class HomeTab(VerticalScroll):
    """Home: notices, the three actions, and the panels.

    Attributes:
        bridge: The engine bridge (or the demo's double).
        flows: The flow runner (or the demo's double).
        data: Each read's latest answer by source name: the engine's value, or the
            `BridgeError` it raised. A source is missing until its first answer arrives.
    """

    DEFAULT_CSS = """
    HomeTab { padding: 0 1; }
    HomeTab Vertical, HomeTab Horizontal { height: auto; }
    HomeTab .panel { height: auto; border: round $primary; padding: 0 1; margin-bottom: 1; }
    HomeTab .panel-body { height: auto; }
    HomeTab .pair { height: auto; }
    HomeTab .pair > .panel { width: 1fr; }
    HomeTab .line { height: auto; }
    HomeTab .w-ok { color: $success; }
    HomeTab .w-warn { color: $warning; }
    HomeTab .w-bad { color: $error; }
    HomeTab .w-info { color: $primary; }
    HomeTab .svc-row { height: 1; }
    HomeTab .svc-name { width: 20; }
    HomeTab .svc-row StateWord { margin-right: 1; }
    HomeTab .note { color: $text-muted; }
    HomeTab #home-buttons { height: auto; margin-bottom: 1; }
    HomeTab #home-buttons Button { margin-right: 2; }
    HomeTab #run-panel { display: none; }
    HomeTab #run-panel.shown { display: block; }
    HomeTab .retire-row { height: auto; }
    HomeTab .retire-row Static { width: 1fr; }
    HomeTab .retire-row Button { width: auto; }
    """

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge and the flow runner; nothing is read until `refresh_data`.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The `installer.tui.flows.FlowRunner` (or a demo double).
        """
        super().__init__(id="home")
        self.bridge = bridge
        self.flows = flows
        self.data: dict[str, Any] = {}
        self._retires_on: str | None = None
        self._inflight: set[str] = set()
        self._again: set[str] = set()
        self._verb: str | None = None
        self._stopping = False
        self._stop_task: asyncio.Future | None = None
        self._question: ModalScreen | None = None
        self._states: dict[str, str] = {}

    # ---- layout -------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        """Notices, buttons, the run panel, then the panels."""
        notices = Vertical(id="notices", classes="panel")
        notices.border_title = "Notices"
        with notices:
            yield Vertical(Static(READING, classes="note", markup=False), id="notes-counts")
            yield Vertical(id="notes-fix")
        with Horizontal(id="home-buttons"):
            yield Button("Update now", id="update", variant="primary")
            yield Button("Health check", id="check")
            yield Button("Copy for Claude", id="bundle")
        run = Vertical(id="run-panel", classes="panel")
        run.border_title = "Running"
        with run:
            yield Static("", id="run-title", markup=False)
            yield Static("", id="run-steps", markup=False)
            yield Vertical(id="run-result")
        yield self._panel("stack", "Local stack")
        yield self._panel("kg", "Knowledge graph")
        with Horizontal(classes="pair"):
            yield self._panel("claude", "Claude")
            yield self._panel("updates", "Updates")
        yield self._panel("runs", "Run history")
        yield self._panel("growth", "Graph growth")

    @staticmethod
    def _panel(name: str, title: str) -> Vertical:
        panel = Vertical(
            Vertical(
                Static(READING, classes="note", markup=False),
                id=f"{name}-body",
                classes="panel-body",
            ),
            id=f"panel-{name}",
            classes="panel",
        )
        panel.border_title = title
        return panel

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

    @work(thread=True, group="home-read")
    def _read(self, source: str) -> None:
        """Make one engine read off the event loop and hand the answer back."""
        try:
            value = self._call(source)
        except BridgeError as err:
            value = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            value = BridgeError(
                make_card(
                    "EMB-99",
                    f"Something unexpected went wrong ({type(exc).__name__}).",
                    UNEXPECTED_FIX,
                    fix_command="embeddington bundle",
                )
            )
        with contextlib.suppress(RuntimeError):  # the app is closing
            self.app.call_from_thread(self._arrived, source, value)

    def _call(self, source: str) -> Any:
        if source == "status":
            status = self.bridge.status()
            releases = status.get("releases") if isinstance(status, dict) else None
            single = not (isinstance(releases, dict) and releases.get("install") == "releases")
            retires = None
            if single:
                try:
                    retires = self.bridge.retires_on()
                except BridgeError:
                    retires = None  # the notice is optional; the status itself is fine
            return status, retires
        if source == "history":
            return self.bridge.history(HISTORY_READ)
        return getattr(self.bridge, source)()

    def _arrived(self, source: str, value: Any) -> None:
        """Take one answer (on the event loop) and redraw the panels it feeds."""
        if not self.is_attached:
            return
        self._inflight.discard(source)
        if source == "status" and not isinstance(value, BridgeError):
            value, self._retires_on = value
        self.data[source] = value
        for name, sources in PANELS.items():
            if source in sources:
                self._draw(name)
        if source in ("cards", "pending"):
            self._post_counts()
        if source in self._again:
            self._again.discard(source)
            self._request(source)

    def _post_counts(self) -> None:
        cards, pending = self.data.get("cards"), self.data.get("pending")
        self.post_message(
            CountsChanged(
                errors=None if isinstance(cards, BridgeError) or cards is None else len(cards),
                pending=None
                if isinstance(pending, BridgeError) or pending is None
                else len(pending),
            )
        )

    # ---- drawing ------------------------------------------------------------------

    def _draw(self, name: str) -> None:
        body = self.query(f"#notes-{name}" if name in ("counts", "fix") else f"#{name}-body")
        if not body:
            return
        try:
            widgets = getattr(self, f"_build_{name}")()
        except Exception as exc:  # noqa: BLE001 - odd data shows a card, never a traceback
            widgets = [_broken_panel(exc)]
        container = body.first()
        container.remove_children()
        container.mount(*widgets)

    def _status(self) -> dict | BridgeError | None:
        """The status read: a dict, its `BridgeError`, or None before it arrives."""
        value = self.data.get("status")
        if value is None or isinstance(value, BridgeError):
            return value
        if not isinstance(value, dict):
            raise TypeError("status is not a document")
        return value

    @staticmethod
    def _reading() -> list[Widget]:
        return [Static(READING, classes="note", markup=False)]

    def _build_stack(self) -> list[Widget]:
        status, metrics = self._status(), self.data.get("metrics")
        if status is None:
            return self._reading()
        if isinstance(status, BridgeError):
            return [CardView(status.card)]
        stack = status.get("stack") if isinstance(status.get("stack"), dict) else {}
        usage = {}
        if isinstance(metrics, dict) and isinstance(metrics.get("services"), list):
            usage = {s.get("name"): s for s in metrics["services"] if isinstance(s, dict)}
        out: list[Widget] = []
        for key, label in (
            ("docker", "container runtime"),
            ("qdrant", "qdrant"),
            ("arango", "arango"),
            ("embed", "embed"),
        ):
            word = str(stack.get(key, "unknown"))
            row = [Static(Text(label), classes="svc-name", markup=False), StateWord(word)]
            service = usage.get(key)
            if service and service.get("state") == "running":
                row.append(
                    Meter(
                        "memory",
                        _count(service.get("mem_used_bytes")),
                        _count(service.get("mem_limit_bytes")),
                    )
                )
            out.append(Horizontal(*row, classes="svc-row"))
        out.extend(self._metrics_extras(metrics))
        return out

    def _metrics_extras(self, metrics: Any) -> list[Widget]:
        """Volumes, free disk and the cards of unreadable sections, under the service rows."""
        if isinstance(metrics, BridgeError):
            return [CardView(metrics.card)]
        if not isinstance(metrics, dict):
            return []
        out: list[Widget] = []
        unavailable = (
            metrics.get("unavailable") if isinstance(metrics.get("unavailable"), dict) else {}
        )
        volumes = metrics.get("volumes")
        if isinstance(volumes, list) and volumes:
            parts = []
            for vol in volumes:
                size = _count(vol.get("bytes")) if isinstance(vol, dict) else None
                name = one_line(vol.get("name") if isinstance(vol, dict) else "", limit=40)
                parts.append(f"{name} {format_size(size) if size is not None else '—'}")
            out.append(_line("volumes", " · ".join(parts)))
        free = _count(metrics.get("disk_free_bytes"))
        if free is not None:
            out.append(_line("disk free", format_size(free)))
        for section in ("services", "volumes", "disk_free_bytes"):
            if isinstance(unavailable.get(section), dict):
                out.append(CardView(unavailable[section]))
        return out

    def _build_kg(self) -> list[Widget]:
        metrics = self.data.get("metrics")
        if metrics is None:
            return self._reading()
        if isinstance(metrics, BridgeError):
            return [CardView(metrics.card)]
        graph = metrics.get("graph") if isinstance(metrics, dict) else None
        if not isinstance(graph, list):
            card = (metrics.get("unavailable") or {}).get("graph")
            return [CardView(card)] if isinstance(card, dict) else [_line("graph", "not counted")]
        rows = [r for r in graph if isinstance(r, dict)]
        names = [
            one_line(r["release"], limit=40) if r.get("release") else "single feed" for r in rows
        ]
        return [
            _line("vectors", f"{_total(rows, 'points'):,}"),
            _line("entities", f"{_total(rows, 'entities'):,}"),
            _line("relationships", f"{_total(rows, 'edges'):,}"),
            _line("releases", ", ".join(names) if names else "none held"),
        ]

    def _build_claude(self) -> list[Widget]:
        status = self._status()
        if status is None:
            return self._reading()
        if isinstance(status, BridgeError):
            return [_card_line(status)]
        claude = status.get("claude") if isinstance(status.get("claude"), dict) else {}
        code = str(claude.get("code", "unknown"))
        desktop = str(claude.get("desktop", "unknown"))
        python_ok = claude.get("mcp_python_ok")
        python_word = {True: "OK", False: "WARN"}.get(python_ok, "not checked")
        path = one_line(claude.get("mcp_python") or "", limit=40)
        seen = claude.get("last_connected")
        seen_text = "never"
        if seen:
            ago = relative_time(seen, now=now())
            seen_text = ago if ago is not None else one_line(seen, limit=30)
        return [
            _line("Claude Code", code, state_class(code)),
            _line(
                "Claude Desktop",
                desktop,
                "ok" if desktop.startswith("connected") else state_class(desktop),
            ),
            _line("MCP python", f"{python_word}  {path}", state_class(python_word)),
            _line("last connected", seen_text),
        ]

    def _build_updates(self) -> list[Widget]:
        status = self._status()
        if status is None:
            return self._reading()
        if isinstance(status, BridgeError):
            return [_card_line(status)]
        updates = status.get("updates") if isinstance(status.get("updates"), dict) else {}
        last = updates.get("last")
        if last:
            ago = relative_time(last, now=now())
            last_text = ago if ago is not None else one_line(last, limit=30)
        else:
            last_text = "never"
        tier = str(updates.get("tier", "unknown"))
        schedule = updates.get("schedule")
        return [
            _line("last run", last_text),
            _line("staleness", tier, TIER_CLASSES.get(tier, "info")),
            _line("schedule", str(schedule) if schedule else "no schedule"),
        ]

    def _build_runs(self) -> list[Widget]:
        runs = self.data.get("history")
        if runs is None:
            return self._reading()
        if isinstance(runs, BridgeError):
            return [CardView(runs.card)]
        runs = [r for r in runs if isinstance(r, dict)]
        if not runs:
            return [Static("No runs yet.", classes="note", markup=False)]
        return [
            HistorySquares(runs),
            Static("■ ok   ✕ failed   ◆ paused for you", classes="note", markup=False),
        ]

    def _build_growth(self) -> list[Widget]:
        runs = self.data.get("history")
        if runs is None:
            return self._reading()
        if isinstance(runs, BridgeError):
            return [_card_line(runs)]
        counted = [
            r for r in runs if isinstance(r, dict) and _count(r.get("entities")) is not None
        ][:GROWTH_RUNS]
        if not counted:
            return [Static("Nothing to chart yet.", classes="note", markup=False)]
        rows = [(_run_label(r), r["entities"]) for r in reversed(counted)]
        return [BarChart(rows, width=GROWTH_BAR)]

    def _build_counts(self) -> list[Widget]:
        cards, pending = self.data.get("cards"), self.data.get("pending")
        if cards is None and pending is None:
            return self._reading()
        out: list[Widget] = []
        for value in (cards, pending):
            if isinstance(value, BridgeError):
                out.append(CardView(value.card))
        if isinstance(cards, list) and isinstance(pending, list):
            text = f"{len(cards)} errors · {len(pending)} waiting for you"
        elif isinstance(cards, list):
            text = f"{len(cards)} errors"
        elif isinstance(pending, list):
            text = f"{len(pending)} waiting for you"
        else:
            return out
        return [Static(text, classes="line", markup=False), *out]

    def _build_fix(self) -> list[Widget]:
        status = self._status()
        if status is None or isinstance(status, BridgeError):
            return []
        out: list[Widget] = [
            Static(clean(text), classes="line", markup=False)
            for text in (status.get("fix") if isinstance(status.get("fix"), list) else [])
        ]
        releases = status.get("releases")
        single = not (isinstance(releases, dict) and releases.get("install") == "releases")
        notice = retire_notice(self._retires_on) if single else None
        if notice:
            out.append(
                Horizontal(
                    Static(notice, markup=False),
                    Button("Open Releases", id="retire-open"),
                    classes="retire-row",
                )
            )
        return out

    # ---- actions: update, check, copy ---------------------------------------------

    @property
    def flow_running(self) -> bool:
        """True while the update or the check child runs."""
        return self._verb is not None

    def start_flow(self, verb: str) -> None:
        """Run ``update`` or ``check`` as a child flow, unless one already runs.

        Args:
            verb: ``update`` or ``check``.
        """
        if self._verb is not None or not self.is_attached:
            return
        self._verb = verb
        self._stopping = False
        self._states = {}
        title = "Updating…" if verb == "update" else "Checking…"
        self.query_one("#run-panel").border_title = "Update" if verb == "update" else "Health check"
        self.query_one("#run-title", Static).update(Text(title))
        self.query_one("#run-steps", Static).display = verb == "update"
        self._draw_steps()
        self.query_one("#run-result").remove_children()
        self.query_one("#run-panel").add_class("shown")
        self.screen.refresh_bindings()
        self._run_flow(verb)

    def _draw_steps(self) -> None:
        lines = []
        for name in UPDATE_STEPS:
            mark, word = STEP_MARKS[self._states.get(name)]
            lines.append(f"{mark} {name:<8} {word}".rstrip())
        self.query_one("#run-steps", Static).update(Text("\n".join(lines)))

    @work(exclusive=True, group="home-flow")
    async def _run_flow(self, verb: str) -> None:
        args = ["update", "--yes", "--json"] if verb == "update" else ["check", "--json"]
        outcome = None
        card = None
        try:
            outcome = await self.flows.run(args, on_line=self._on_line, on_step=self._on_step)
        except Exception as exc:  # noqa: BLE001 - shown as a card, never a traceback
            card = make_card(
                "EMB-99",
                f"Something unexpected went wrong ({type(exc).__name__}).",
                UNEXPECTED_FIX,
                fix_command="embeddington bundle",
            )
        stop, self._stop_task = self._stop_task, None
        if stop is not None:
            with contextlib.suppress(Exception):
                await stop
        self._finished(verb, outcome, card)

    def _on_line(self, text: str) -> None:
        """The child's stderr lines aren't shown on Home (the receipt and cards say it)."""

    def _on_step(self, event: dict) -> None:
        if not self.is_attached or not isinstance(event, dict) or self._verb != "update":
            return
        step, state = event.get("step"), event.get("state")
        if not isinstance(step, str) or not isinstance(state, str):
            return  # a malformed event never ends the run
        if step not in UPDATE_STEPS or state not in STEP_MARKS:
            return
        self._states[step] = state
        self._draw_steps()

    def _finished(self, verb: str, outcome, card: dict | None) -> None:
        """Show how the child ended, then let every tab read again."""
        stopped = self._stopping
        self._verb = None
        self._stopping = False
        if not self.is_attached:
            return
        result = self.query_one("#run-result")
        result.remove_children()
        code = outcome.exit_code if outcome is not None else None
        doc = outcome.doc if outcome is not None and isinstance(outcome.doc, dict) else {}
        self.query_one("#run-title", Static).update(
            Text("Update" if verb == "update" else "Health check")
        )
        widgets: list[Widget] = []
        if stopped and (outcome is None or code not in (0, 3)):
            widgets.append(Static(f"The {verb} was stopped.", classes="line", markup=False))
        elif card is not None:
            widgets.append(CardView(card))
        elif verb == "check":
            widgets.extend(self._check_widgets(code, doc))
        else:
            widgets.extend(self._update_widgets(code, doc))
        result.mount(*widgets)
        self.screen.refresh_bindings()
        self.post_message(FlowFinished(verb))

    def _update_widgets(self, code: int | None, doc: dict) -> list[Widget]:
        receipt = [Static(Text(text), classes="line", markup=False) for text in receipt_lines(doc)]
        if code == 0:
            head = Static("The update finished.", classes="line w-ok", markup=False)
            return [head, *receipt]
        if code == 3:
            head = Static(
                "The update paused: a change is waiting for you. Press p to open Pending.",
                classes="line w-warn",
                markup=False,
            )
            return [head, *receipt]
        return [*receipt, CardView(_flow_card("update", code, doc))]

    def _check_widgets(self, code: int | None, doc: dict) -> list[Widget]:
        rows = []
        for key in ("preflight", "rows"):
            found = doc.get(key)
            rows.extend(
                r for r in (found if isinstance(found, list) else []) if isinstance(r, dict)
            )
        if not rows and not doc.get("healthy"):
            return [CardView(_flow_card("check", code, doc))]
        out: list[Widget] = []
        bad = 0
        for row in rows:
            word = "OK" if row.get("ok") else ("WARN" if row.get("unknown") else "failed")
            bad += 0 if row.get("ok") else 1
            name = one_line(row.get("name") or "", limit=30)
            detail = one_line(row.get("detail") or "", limit=60)
            out.append(
                Horizontal(
                    StateWord(word),
                    Static(Text(f"{name}  {detail}".rstrip()), markup=False),
                    classes="svc-row",
                )
            )
        if doc.get("healthy") and not bad:
            head = Static("All checks passed.", classes="line w-ok", markup=False)
        else:
            noun = "check needs" if bad == 1 else "checks need"
            head = Static(f"{bad} {noun} attention.", classes="line w-warn", markup=False)
        return [head, *out]

    # ---- stopping -----------------------------------------------------------------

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
        self.query_one("#run-title", Static).update(Text("Stopping…"))
        # An event-loop task, not a worker of this tab: the run worker awaits it, so
        # leaving can never cancel the stop half-way.
        self._stop_task = asyncio.ensure_future(self.flows.stop())

    # ---- copy for Claude ----------------------------------------------------------

    def copy_for_claude(self) -> None:
        """Write the debug bundle off the event loop, then copy its text."""
        self._copy_bundle()

    @work(thread=True, exclusive=True, group="home-bundle")
    def _copy_bundle(self) -> None:
        try:
            path, text = self.bridge.bundle()
        except BridgeError as err:
            card = err.card
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            card = make_card(
                "EMB-99",
                f"Something unexpected went wrong ({type(exc).__name__}).",
                UNEXPECTED_FIX,
                fix_command="embeddington bundle",
            )
        else:
            with contextlib.suppress(RuntimeError):
                self.app.call_from_thread(self._bundle_ready, path, text)
            return
        with contextlib.suppress(RuntimeError):
            self.app.call_from_thread(self._bundle_failed, card)

    def _bundle_ready(self, path, text: str) -> None:
        if not self.is_attached:
            return
        self.app.copy_to_clipboard(text)
        self.app.notify(
            f"Debug bundle saved to {clean(str(path))} and copied for Claude.", markup=False
        )

    def _bundle_failed(self, card: dict) -> None:
        if not self.is_attached:
            return
        code, summary = clean(card.get("code") or ""), clean(card.get("summary") or "")
        self.app.notify(
            f"The debug bundle couldn't be made: {code} {summary}", severity="error", markup=False
        )

    # ---- buttons ------------------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """The three actions, and the retiring-feed notice's way to Releases."""
        event.stop()
        button = event.button.id
        if button == "update":
            self.start_flow("update")
        elif button == "check":
            self.start_flow("check")
        elif button == "bundle":
            self.copy_for_claude()
        elif button == "retire-open":
            self.screen.action_show_tab("releases")


def _run_label(run: dict) -> str:
    """``MM-DD`` for a run's time, or ``?`` when it has none."""
    try:
        return datetime.fromisoformat(str(run.get("at")).replace("Z", "+00:00")).strftime("%m-%d")
    except ValueError:
        return "?"


def _flow_card(verb: str, code: int | None, doc: dict) -> dict:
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
