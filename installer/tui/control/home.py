"""The control center's Home tab: the whole install at a glance.

Seven panels (local stack, knowledge graph, Claude, updates, run history, graph growth,
notices) and four actions (update now, health check, repair, copy for Claude). Every panel is
drawn from one of five engine reads (status, metrics, history, pending, cards), each in a thread
worker of its own: a read that fails shows its error card in place of the panels it feeds
and never blanks the others.

Reads never pile up: a second request for a read that is still going only marks it to run
once more when it ends. Every worker result first checks the tab is still attached, so a
late answer after the tab is gone changes nothing.

The update, the health check and the repair run as child flows (`common.FLOW_ARGS`) through
the flow runner, one at a time, with their steps shown in a compact panel. All text from the
engine or from files is untrusted: it is cleaned, shown as plain `Text`, and never read as
markup.
"""

from __future__ import annotations

import contextlib
from datetime import date, datetime
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Button, Static

from installer.tui.beside import background_text, ended_text
from installer.tui.bridge import (
    BridgeError,
    clean,
    code_line,
    one_line,
)
from installer.tui.control.common import (
    TIER_CLASSES,
    BundleCopyMixin,
    CodeLine,
    CountsChanged,
    EditsReviewMixin,
    FlowFinished,
    FlowRunMixin,
    SaveSettingMixin,
    desktop_note,
    late_cards,
    now,
    on_windows,
    relative_time,
    runtime_memory,
    unexpected_card,
    windows_lines,
)
from installer.tui.control.common import broken_panel as _broken_panel
from installer.tui.control.common import card_line as _card_line
from installer.tui.control.common import count as _count
from installer.tui.control.common import flow_card as _flow_card
from installer.tui.control.common import line as _line
from installer.tui.widgets import (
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
PORTS_TEXT = (
    "Only this computer can connect to embeddington's databases now. If you use them from "
    "another computer, you can let it connect."
)
RETIRES_TEXT = "This install's release feed retires on {date}. Move to all releases…"
RETIRED_TEXT = "This install's release feed retired on {date}. Move to all releases…"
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
    "fix": ("status", "pending"),
}
READING = "Reading…"
RUN_LOOK_SECONDS = 2.0  # between two looks at the lock of the run in the background


def today() -> date:
    """Today's date; tests replace it with a fixed one.

    Returns:
        The date where the person is: a feed's last day comes with their own midnight.
    """
    return now().astimezone().date()


def retire_notice(value: Any, *, today: date | None = None) -> str | None:
    """The retiring-feed sentence for a saved end date, or None when it isn't a real date.

    Args:
        value: What the bridge read (any type: it comes from a file).
        today: The date to compare with (default: today).

    Returns:
        ``retires on`` for a later date, ``retired on`` once the day has come (the day
        itself included, as ``embeddington check`` counts it), with the date as
        ``YYYY-MM-DD``; None for a non-string or text that isn't an ISO date.
    """
    if not isinstance(value, str):
        return None
    try:
        when = date.fromisoformat(value.strip())
    except ValueError:
        return None
    text = RETIRES_TEXT if when > (today or globals()["today"]()) else RETIRED_TEXT
    return text.format(date=when.isoformat())


class HomeTab(BundleCopyMixin, EditsReviewMixin, FlowRunMixin, SaveSettingMixin, VerticalScroll):
    """Home: notices, the four actions, and the panels.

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
    HomeTab .retire-row Button { width: auto; margin-left: 1; }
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
        self._run_timer: Timer | None = None  # goes only while a run in the background does
        self._looking = False  # while a look at that run is going
        self._seen_run: Any = None  # when the run that Home last saw going had started
        self._saw_run = False
        self.init_run()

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
            yield Button("Repair", id="repair")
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
            value = BridgeError(unexpected_card(exc))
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
        if source == "status":
            self._follow_run(value)
        for name, sources in PANELS.items():
            if source in sources:
                self._draw(name)
        if source in ("cards", "pending"):
            self._post_counts()
        if source in self._again:
            self._again.discard(source)
            self._request(source)

    # ---- the run in the background ------------------------------------------------

    def _follow_run(self, status: Any) -> None:
        """Look for the end of the run that the status names, for as long as it goes."""
        if isinstance(status, BridgeError):
            return  # it says nothing about the run: who was looking goes on
        run = status.get("run") if isinstance(status, dict) else None
        going = isinstance(run, dict) and run.get("state") == "running"
        if going:
            self._saw_run, self._seen_run = True, run.get("started_at")
        if going and self._run_timer is None:
            self._run_timer = self.set_interval(RUN_LOOK_SECONDS, self._look_again)
        elif not going:
            self._stop_looking()

    def _stop_looking(self) -> None:
        timer, self._run_timer = self._run_timer, None
        if timer is not None:
            timer.stop()

    def _look_again(self) -> None:
        """Start a look, unless one is still going: its thread can't be ended."""
        if not self._looking:
            self._looking = True
            self._look_at_run()

    @work(thread=True, group="home-run")
    def _look_at_run(self) -> None:
        """Ask the lock alone, off the event loop: the whole status takes far longer."""
        try:
            over = self.bridge.background_run() is None
        except BridgeError:
            return  # it can't be told now; the next look may
        finally:
            self._looking = False
        if over:
            with contextlib.suppress(RuntimeError):  # the app is closing
                self.app.call_from_thread(self._run_ended)

    def _run_ended(self) -> None:
        """The run is over: every tab reads again, as after a run of the app's own."""
        if self._run_timer is None or not self.is_attached:
            return
        self._stop_looking()
        self.post_message(FlowFinished("background"))

    def forget_run(self) -> None:
        """Say no more what became of a run in the background: something newer started."""
        if self._saw_run:
            self._saw_run = False
            self._draw("fix")

    def _run_line(self, run: Any) -> list[Widget]:
        """The run that is going, or what became of the one that Home saw going.

        A run that was over before Home looked isn't news: the history has it.
        """
        if not isinstance(run, dict):
            return []
        if run.get("state") == "running":
            text = background_text(run)
        elif self._saw_run and run.get("started_at") == self._seen_run:
            text = ended_text(run)
        else:
            return []
        return [Static(text, classes="line", markup=False)]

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
        told = late_cards(status, "stack")
        out.extend(map(CardView, told))
        out.extend(self._metrics_extras(metrics, [card.get("fix") for card in told]))
        return out

    def _metrics_extras(self, metrics: Any, told: list) -> list[Widget]:
        """The runtime's memory, volumes, free disk and unreadable sections' cards.

        A card whose advice is in ``told`` is left out: the status found the same.
        """
        if isinstance(metrics, BridgeError):
            return [CardView(metrics.card)]
        if not isinstance(metrics, dict):
            return []
        out: list[Widget] = [*runtime_memory(metrics)]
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
        cards = late_cards(metrics, "services", "volumes", "disk_free_bytes")
        out.extend(CardView(card) for card in cards if card.get("fix") not in told)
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
        code_word, code_class = code, state_class(code)
        if code == "registered":
            if claude.get("code_connected") is False:
                code_word, code_class = "registered, can't connect", "bad"
            else:
                code_word = "registered (see /mcp)"
        desktop = str(claude.get("desktop", "unknown"))
        python_ok = claude.get("mcp_python_ok")
        python_word = {True: "OK", False: "WARN"}.get(python_ok, "not checked")
        path = one_line(claude.get("mcp_python") or "", limit=40)
        seen = claude.get("last_connected")
        seen_text = "never"
        if seen:
            ago = relative_time(seen, now=now())
            seen_text = ago if ago is not None else one_line(seen, limit=30)
        desktop_css = "ok" if desktop.startswith("connected") else state_class(desktop)
        desktop_rows = [_line("Claude Desktop", desktop, desktop_css), *desktop_note(claude)]
        if isinstance(claude.get("windows"), dict):  # WSL2: Claude Desktop is only on Windows
            desktop_rows = [
                *windows_lines("Code on Windows", on_windows(claude, "code")),
                *windows_lines("Desktop on Windows", on_windows(claude, "desktop")),
            ]
        return [
            _line("Claude Code", code_word, code_class),
            *desktop_rows,
            _line("MCP python", f"{python_word}  {path}", state_class(python_word)),
            _line("last connected", seen_text),
            *map(CardView, late_cards(status, "claude")),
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
            *map(CardView, late_cards(status, "updates")),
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
            Static("■ ok   ✕ failed   ◆ paused for you   □ stopped", classes="note", markup=False),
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
            text = f"{_errors(len(cards))} · {len(pending)} waiting for you"
        elif isinstance(cards, list):
            text = _errors(len(cards))
        elif isinstance(pending, list):
            text = f"{len(pending)} waiting for you"
        else:
            return out
        return [Static(text, classes="line", markup=False), *out]

    def _build_fix(self) -> list[Widget]:
        status = self._status()
        if status is None or isinstance(status, BridgeError):
            return []
        about_code, review = code_line(status), self.edits_waiting() is not None
        out = self._run_line(status.get("run"))
        out += [
            CodeLine(text, review=True)
            if review and text == about_code
            else Static(clean(text), classes="line", markup=False)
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
        notices = status.get("notices")
        rows = [n for n in (notices if isinstance(notices, list) else []) if isinstance(n, dict)]
        if any(n.get("id") == "local-ports" for n in rows):
            out.append(
                Horizontal(
                    Static(PORTS_TEXT, markup=False),
                    Button("Change it", id="ports-open"),
                    Button("Keep it this way", id="ports-keep"),
                    classes="retire-row",
                )
            )
        return out

    # ---- actions: update, check, copy ---------------------------------------------

    def flow_started(self) -> None:
        """Nothing else on Home changes while a run goes."""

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

    # ---- buttons ------------------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """The four actions, and the buttons of the notices."""
        event.stop()
        button = event.button.id
        if button == "update":
            self.start_flow("update")
        elif button == "check":
            self.start_flow("check")
        elif button == "repair":
            self.ask_to_repair()
        elif button == "bundle":
            self.copy_for_claude()
        elif button == "edits-review":
            self.review_edits()
        elif button == "retire-open":
            self.screen.action_show_tab("releases")
        elif button == "ports-open":
            self.screen.action_show_tab("containers")
        elif button == "ports-keep":
            self.save_setting("stack.network_access", "off")

    def save_started(self) -> None:
        """Both answers stay off until the read after the write redraws them."""
        for one in self.query("#ports-open, #ports-keep"):
            one.disabled = True


def _errors(count: int) -> str:
    """``1 error``, ``0 errors``, ``2 errors``: the notices line's error count."""
    return f"{count} error" if count == 1 else f"{count} errors"


def _total(rows: list, key: str) -> int:
    """The sum of ``key`` over the rows that carry a whole number for it."""
    return sum(_count(r.get(key)) or 0 for r in rows if isinstance(r, dict))


def _run_label(run: dict) -> str:
    """``MM-DD`` for a run's time, or ``?`` when it has none."""
    try:
        return datetime.fromisoformat(str(run.get("at")).replace("Z", "+00:00")).strftime("%m-%d")
    except ValueError:
        return "?"
