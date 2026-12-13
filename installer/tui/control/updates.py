"""The control center's Updates tab: the last run, the nightly schedule and the run history.

Three engine reads (status, history, settings), each in a thread worker of its own: a read
that fails shows its error card in place of what it feeds and never blanks the rest. A
second request for a read still going only marks it to run once more.

The schedule is two controls drawn from ``bridge.settings()``: ``updates.enabled`` (a
switch) and ``updates.time`` (a field taking an HH:MM time, checked with the engine's
``normalize_time``). A change goes to ``bridge.set_setting``; the screen never writes
anything itself. When the engine queues the change in Pending (turning updates on is
preview-first) the review modal opens at once, on Not now. **Update now** runs the update
child through the flow runner with its step lane, as Home's ``u`` does, one run at a time.

Every worker result and every callback first checks the tab is still attached, so a late
answer after the tab is gone changes nothing. All text from the engine is untrusted: it is
cleaned, shown as plain `Text` and never read as markup.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, DataTable, Input, Static, Switch

from installer.tui.bridge import (
    UPDATE_STEPS,
    BridgeError,
    Route,
    SettingView,
    normalize_time,
    one_line,
)
from installer.tui.control import home as home_module
from installer.tui.control.common import (
    TIER_CLASSES,
    FlowFinished,
    StopRunConfirm,
    broken_panel,
    card_line,
    count,
    flow_card,
    line,
    unexpected_card,
)
from installer.tui.install.choices import TIME_MESSAGE
from installer.tui.install.run import receipt_lines
from installer.tui.review import ReviewModal
from installer.tui.widgets import STEP_MARKS, CardView, elapsed_text, history_glyph

HISTORY_READ = 30
READING = "Reading…"
ENABLED_KEY = "updates.enabled"
TIME_KEY = "updates.time"
SOURCES = ("status", "history", "settings")
# Each panel and the reads it is drawn from.
PANELS = {"last": ("status", "history"), "schedule": ("settings",), "history": ("history",)}
COLUMNS = ("When", "Flow", "Result", "Code", "Duration", "Actor")
RESULT_WORDS = {"■": ("ok", "ok"), "✕": ("failed", "bad"), "◆": ("paused for you", "warn")}


def when_text(value: Any) -> str:
    """A run's time as ``YYYY-MM-DD HH:MM``, or the cleaned text when it isn't a time.

    Args:
        value: The run's ``at`` (any type: it comes from a file).

    Returns:
        The time as recorded (its own offset, not converted).
    """
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return one_line(value, limit=20) or "?"


def duration_text(value: Any) -> str:
    """A run's length as the scoreboard shows it, or ``—`` when it has none.

    Args:
        value: The run's ``seconds`` (any type).

    Returns:
        For example ``1m 35s``.
    """
    ok = isinstance(value, int | float) and not isinstance(value, bool) and value >= 0
    return elapsed_text(value) if ok else "—"


def result_text(run: dict) -> tuple[str, str]:
    """The glyph-and-word for a run and its colour class.

    Args:
        run: A history entry.

    Returns:
        ``("■ ok", "ok")``, ``("✕ failed", "bad")`` or ``("◆ paused for you", "warn")``.
    """
    glyph = history_glyph(run)
    word, css = RESULT_WORDS[glyph]
    return f"{glyph} {word}", css


class UpdatesTab(VerticalScroll):
    """Updates: last run, schedule, history and Update now.

    Attributes:
        bridge: The engine bridge (or the demo's double).
        flows: The flow runner (or the demo's double).
        data: Each read's latest answer by source name: the engine's value or the
            `BridgeError` it raised. A source is missing until its first answer arrives.
    """

    DEFAULT_CSS = """
    UpdatesTab { padding: 0 1; }
    UpdatesTab Vertical, UpdatesTab Horizontal { height: auto; }
    UpdatesTab .panel { height: auto; border: round $primary; padding: 0 1; margin-bottom: 1; }
    UpdatesTab .line { height: auto; }
    UpdatesTab .w-ok { color: $success; }
    UpdatesTab .w-warn { color: $warning; }
    UpdatesTab .w-bad { color: $error; }
    UpdatesTab .w-info { color: $primary; }
    UpdatesTab .note { color: $text-muted; }
    UpdatesTab #update-buttons { height: auto; margin-bottom: 1; }
    UpdatesTab #run-panel { display: none; }
    UpdatesTab #run-panel.shown { display: block; }
    UpdatesTab .sched-row { height: 3; }
    UpdatesTab .sched-label { width: 20; padding-top: 1; }
    UpdatesTab .sched-word { width: 6; padding-top: 1; }
    UpdatesTab .sched-source { padding: 1 0 0 1; color: $text-muted; }
    UpdatesTab #time { width: 12; }
    UpdatesTab #time-error { color: $error; }
    UpdatesTab DataTable { height: auto; max-height: 34; }
    """

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge and the flow runner; nothing is read until `refresh_data`.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The `installer.tui.flows.FlowRunner` (or a demo double).
        """
        super().__init__(id="updates")
        self.bridge = bridge
        self.flows = flows
        self.data: dict[str, Any] = {}
        self._inflight: set[str] = set()
        self._again: set[str] = set()
        self._enabled = False  # what the engine says; a switch change equal to it is ours
        self._time = ""
        self._saving = False
        self._read_card = False
        self._verb: str | None = None
        self._stopping = False
        self._stop_task: asyncio.Future | None = None
        self._question: StopRunConfirm | None = None
        self._states: dict[str, str] = {}

    # ---- layout -------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        """The last run, the buttons, the run panel, the schedule and the history."""
        yield self._panel("last", "Last run", Static(READING, classes="note", markup=False))
        with Horizontal(id="update-buttons"):
            yield Button("Update now", id="update", variant="primary")
        run = Vertical(id="run-panel", classes="panel")
        run.border_title = "Update"
        with run:
            yield Static("", id="run-title", markup=False)
            yield Static("", id="run-steps", markup=False)
            yield Vertical(id="run-result")
        schedule = Vertical(id="panel-schedule", classes="panel")
        schedule.border_title = "Schedule"
        with schedule:
            yield Static(READING, id="sched-note", classes="note", markup=False)
            with Horizontal(classes="sched-row"):
                yield Static("", id="enabled-label", classes="sched-label", markup=False)
                yield Switch(False, id="enabled", disabled=True, animate=False)
                yield Static("", id="enabled-word", classes="sched-word", markup=False)
                yield Static("", id="enabled-source", classes="sched-source", markup=False)
            with Horizontal(classes="sched-row"):
                yield Static("", id="time-label", classes="sched-label", markup=False)
                yield Input(id="time", disabled=True, placeholder="06:00")
                yield Static("", id="time-source", classes="sched-source", markup=False)
            yield Static("", id="time-error", markup=False)
            yield Vertical(id="sched-card")
        history = Vertical(id="panel-history", classes="panel")
        history.border_title = f"History (last {HISTORY_READ} runs)"
        with history:
            yield Static(READING, id="history-note", classes="note", markup=False)
            yield Vertical(id="history-card")
            yield DataTable(id="history-table", cursor_type="row", zebra_stripes=True)

    @staticmethod
    def _panel(name: str, title: str, *body: Widget) -> Vertical:
        panel = Vertical(Vertical(*body, id=f"{name}-body"), id=f"panel-{name}", classes="panel")
        panel.border_title = title
        return panel

    def on_mount(self) -> None:
        """Set up the history table's columns and hide it until there are rows."""
        table = self.query_one("#history-table", DataTable)
        table.add_columns(*COLUMNS)
        table.display = False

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

    @work(thread=True, group="updates-read")
    def _read(self, source: str) -> None:
        """Make one engine read off the event loop and hand the answer back."""
        try:
            if source == "history":
                value = self.bridge.history(HISTORY_READ)
            else:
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
        try:
            if name == "last":
                self._replace("#last-body", self._build_last())
            elif name == "schedule":
                self._draw_schedule()
            else:
                self._draw_history()
        except Exception as exc:  # noqa: BLE001 - odd data shows a card, never a traceback
            card = broken_panel(exc)
            if name == "last":
                self._replace("#last-body", [card])
            elif name == "schedule":
                self._show_schedule_card(card.card)
            else:
                self._replace("#history-card", [card])

    def _replace(self, selector: str, widgets: list[Widget]) -> None:
        container = self.query_one(selector)
        container.remove_children()
        container.mount(*widgets)

    def _build_last(self) -> list[Widget]:
        status, runs = self.data.get("status"), self.data.get("history")
        if status is None or runs is None:
            return [Static(READING, classes="note", markup=False)]
        out: list[Widget] = []
        if isinstance(runs, BridgeError):
            out.append(card_line(runs))
        elif not [r for r in runs if isinstance(r, dict)]:
            out.append(line("last run", "no runs yet"))
        else:
            run = next(r for r in runs if isinstance(r, dict))
            text, css = result_text(run)
            code = one_line(run.get("code") or "", limit=20)
            parts = [
                text + (f" ({code})" if code else ""),
                duration_text(run.get("seconds")),
                one_line(run.get("actor") or "someone", limit=40),
            ]
            ago = home_module.relative_time(run.get("at"), now=home_module.now())
            if ago:
                parts.append(ago)
            out.append(line("last run", " · ".join(parts), css))
        if isinstance(status, BridgeError):
            out.append(card_line(status))
        else:
            updates = status.get("updates") if isinstance(status, dict) else None
            updates = updates if isinstance(updates, dict) else {}
            tier = one_line(updates.get("tier") or "unknown", limit=20)
            days = count(updates.get("days"))
            shown = tier if days is None else f"{tier} · {days} day{'' if days == 1 else 's'}"
            out.append(line("staleness", shown, TIER_CLASSES.get(tier, "info")))
        return out

    # ---- the schedule -------------------------------------------------------------

    def _draw_schedule(self) -> None:
        if self._saving:
            return  # the read that follows the save draws it
        value = self.data.get("settings")
        switch, field = self.query_one("#enabled", Switch), self.query_one("#time", Input)
        if isinstance(value, BridgeError):
            self.query_one("#sched-note", Static).update("Not available.")
            self._show_schedule_card(value.card)
            self._read_card = True
            switch.disabled = field.disabled = True
            return
        if self._read_card:  # a card from a failed read goes; one from a failed save stays
            self.query_one("#sched-card").remove_children()
            self._read_card = False
        views = {v.key: v for v in value if isinstance(v, SettingView)}
        self.query_one("#sched-note", Static).update("")
        enabled, when = views.get(ENABLED_KEY), views.get(TIME_KEY)
        self._show_setting(enabled, "enabled", switch)
        self._show_setting(when, "time", field)
        if enabled is not None:
            self._enabled = enabled.value == "on"
            switch.value = self._enabled
            self.query_one("#enabled-word", Static).update(Text("on" if self._enabled else "off"))
        if when is not None:
            self._time = when.value
            if not field.has_focus or not field.value:
                field.value = when.value

    def _show_setting(self, view: SettingView | None, name: str, control: Widget) -> None:
        label = self.query_one(f"#{name}-label", Static)
        source = self.query_one(f"#{name}-source", Static)
        if view is None:
            label.update("")
            source.update("")
            control.disabled = True
            return
        label.update(Text(one_line(view.label, limit=30)))
        source.update(Text(f"({one_line(view.source, limit=20)})"))
        control.disabled = not view.changeable

    def _show_schedule_card(self, card: dict) -> None:
        self._replace("#sched-card", [CardView(card)])

    def on_switch_changed(self, event: Switch.Changed) -> None:
        """The person flipped nightly updates: ask the engine, unless it is our own redraw."""
        event.stop()
        if event.switch.id != "enabled" or self._saving or event.value == self._enabled:
            return
        self._save(ENABLED_KEY, "on" if event.value else "off")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """The person pressed Enter on the time: check it, then ask the engine."""
        event.stop()
        if event.input.id != "time" or self._saving:
            return
        error = self.query_one("#time-error", Static)
        try:
            when = normalize_time(event.value)
        except ValueError:
            error.update(TIME_MESSAGE)
            return
        error.update("")
        event.input.value = when
        if when != self._time:
            self._save(TIME_KEY, when)

    def _save(self, key: str, raw: str) -> None:
        """Start the engine write; the controls stay off until the read after it."""
        self._saving = True
        self.query_one("#sched-card").remove_children()
        for control in self.query("#enabled, #time"):
            control.disabled = True
        self._write(key, raw)

    @work(thread=True, group="updates-save")
    def _write(self, key: str, raw: str) -> None:
        """Make the engine write off the event loop and hand the outcome back."""
        try:
            outcome: Any = self.bridge.set_setting(key, raw)
        except BridgeError as err:
            outcome = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            outcome = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):
            self.app.call_from_thread(self._saved, outcome)

    def _saved(self, outcome: Any) -> None:
        """The engine answered: show a card, open the review, or say it is saved."""
        if not self.is_attached:
            return
        self._saving = False
        if isinstance(outcome, BridgeError):
            self._show_schedule_card(outcome.card)
        elif outcome.route is Route.QUEUE and outcome.proposal_id:
            self.app.push_screen(ReviewModal(self.bridge, outcome.proposal_id), self._review_closed)
        else:
            self.app.notify("Saved.", markup=False)
        self.refresh_data()

    def _review_closed(self, result: str | None) -> None:
        """The review closed: read again, and tell the other tabs when something was decided."""
        if not self.is_attached:
            return
        self.refresh_data()
        if result is not None:
            self.post_message(FlowFinished("review"))

    # ---- the history table --------------------------------------------------------

    def _draw_history(self) -> None:
        runs = self.data.get("history")
        table = self.query_one("#history-table", DataTable)
        note = self.query_one("#history-note", Static)
        self.query_one("#history-card").remove_children()
        table.clear()
        if isinstance(runs, BridgeError):
            note.update("")
            table.display = False
            self._replace("#history-card", [CardView(runs.card)])
            return
        rows = [r for r in runs if isinstance(r, dict)][:HISTORY_READ]
        table.display = bool(rows)
        note.update("" if rows else "No runs yet.")
        for run in rows:
            result, _css = result_text(run)
            cells = (
                when_text(run.get("at")),
                one_line(run.get("flow") or "", limit=20),
                result,
                one_line(run.get("code") or "", limit=20),
                duration_text(run.get("seconds")),
                one_line(run.get("actor") or "", limit=40),
            )
            table.add_row(*(Text(c) for c in cells))

    # ---- update now ---------------------------------------------------------------

    @property
    def flow_running(self) -> bool:
        """True while the update child runs."""
        return self._verb is not None

    def start_flow(self, verb: str = "update") -> None:
        """Run the update as a child flow, unless a run is already going anywhere.

        Args:
            verb: ``update``.
        """
        if self._verb is not None or not self.is_attached:
            return
        elsewhere = getattr(self.screen, "other_flow_running", None)
        if callable(elsewhere) and elsewhere(self):
            return
        self._verb = verb
        self._stopping = False
        self._states = {}
        self.query_one("#run-title", Static).update(Text("Updating…"))
        self._draw_steps()
        self.query_one("#run-result").remove_children()
        self.query_one("#run-panel").add_class("shown")
        self.query_one("#update", Button).disabled = True
        self.screen.refresh_bindings()
        self._run_flow(verb)

    def _draw_steps(self) -> None:
        lines = []
        for name in UPDATE_STEPS:
            mark, word = STEP_MARKS[self._states.get(name)]
            lines.append(f"{mark} {name:<8} {word}".rstrip())
        self.query_one("#run-steps", Static).update(Text("\n".join(lines)))

    @work(exclusive=True, group="updates-flow")
    async def _run_flow(self, verb: str) -> None:
        outcome = None
        card = None
        try:
            outcome = await self.flows.run(
                ["update", "--yes", "--json"], on_line=self._on_line, on_step=self._on_step
            )
        except Exception as exc:  # noqa: BLE001 - shown as a card, never a traceback
            card = unexpected_card(exc)
        stop, self._stop_task = self._stop_task, None
        if stop is not None:
            with contextlib.suppress(Exception):
                await stop
        self._finished(verb, outcome, card)

    def _on_line(self, text: str) -> None:
        """The child's stderr lines aren't shown here (the receipt and cards say it)."""

    def _on_step(self, event: dict) -> None:
        if not self.is_attached or not isinstance(event, dict) or self._verb is None:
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
        self.query_one("#run-title", Static).update(Text("Update"))
        receipt = [Static(Text(t), classes="line", markup=False) for t in receipt_lines(doc)]
        widgets: list[Widget]
        if stopped and (outcome is None or code not in (0, 3)):
            widgets = [Static("The update was stopped.", classes="line", markup=False)]
        elif card is not None:
            widgets = [CardView(card)]
        elif code == 0:
            widgets = [Static("The update finished.", classes="line w-ok", markup=False), *receipt]
        elif code == 3:
            widgets = [
                Static(
                    "The update paused: a change is waiting for you. Press p to open Pending.",
                    classes="line w-warn",
                    markup=False,
                ),
                *receipt,
            ]
        else:
            widgets = [*receipt, CardView(flow_card("update", code, doc))]
        result.mount(*widgets)
        self.query_one("#update", Button).disabled = False
        self.screen.refresh_bindings()
        self.post_message(FlowFinished(verb))

    # ---- stopping -----------------------------------------------------------------

    def ask_to_stop(self) -> None:
        """Ask whether to stop the run (once at a time) while the child runs."""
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

    # ---- buttons ------------------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Update now."""
        event.stop()
        if event.button.id == "update":
            self.start_flow("update")
