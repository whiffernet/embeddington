"""The Updates tab: the last run, what's new, the nightly schedule and the run history.

Three engine reads (status, history, settings), each in a thread worker of its own: a read
that fails shows its error card in place of what it feeds and never blanks the rest. A
second request for a read still going only marks it to run once more.

The schedule is two controls drawn from ``bridge.settings()``: ``updates.enabled`` (a
switch) and ``updates.time`` (a field taking an HH:MM time, checked with the engine's
``normalize_time``; it is there only while the updates are on). A change goes to
``bridge.set_setting``; the screen never writes anything itself. When the engine queues the
change in Pending (turning updates on is preview-first) the review modal opens at once, on
Not now. **Update now** runs the update child through the flow runner with its step lane, as
Home's ``u`` does, one run at a time.

**What's new** is a fourth read, ``bridge.news()``. It asks GitHub, so only the button makes it:
not the tab opening, not ``r``, not the end of a run. Its panel is hidden until then. An update
that starts, on any tab, drops the answer and hides the panel, and so does every refresh: ``r``,
the end of a run, a decided review. An answer that was still on its way then is never shown.

Every worker result and every callback first checks the tab is still attached, so a late
answer after the tab is gone changes nothing. All text from the engine is untrusted: it is
cleaned, shown as plain `Text` and never read as markup.
"""

from __future__ import annotations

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
    BridgeError,
    SettingView,
    clean,
    code_line,
    elapsed_text,
    normalize_time,
    one_line,
    told,
)
from installer.tui.control import common
from installer.tui.control.common import (
    TIER_CLASSES,
    CodeLine,
    EditsReviewMixin,
    FlowRunMixin,
    SaveSettingMixin,
    broken_panel,
    card_line,
    count,
    late_cards,
    line,
    relative_time,
    unexpected_card,
)
from installer.tui.install.choices import TIME_MESSAGE
from installer.tui.widgets import CardView, history_glyph

HISTORY_READ = 30
READING = "Reading…"
LOOKING = "Looking…"
ENABLED_KEY = "updates.enabled"
TIME_KEY = "updates.time"
UNKNOWN = "unknown"  # a setting's source when what holds it didn't answer in time
SOURCES = ("status", "history", "settings", "pending")
# Each panel and the reads it is drawn from.
PANEL_IDS = {
    "last": "#panel-last",
    "news": "#panel-news",
    "schedule": "#panel-schedule",
    "history": "#panel-history",
}
PANELS = {
    "last": ("status", "history", "pending"),
    "news": ("news",),
    "schedule": ("settings",),
    "history": ("history",),
}
COLUMNS = ("When", "Flow", "Result", "Code", "Duration", "Actor")
RESULT_WORDS = {
    "■": ("ok", "ok"),
    "✕": ("failed", "bad"),
    "◆": ("paused for you", "warn"),
    "□": ("stopped", "info"),
}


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
        ``("■ ok", "ok")``, ``("✕ failed", "bad")``, ``("◆ paused for you", "warn")`` or
        ``("□ stopped", "info")``.
    """
    glyph = history_glyph(run)
    word, css = RESULT_WORDS[glyph]
    return f"{glyph} {word}", css


def run_code(run: dict) -> str:
    """The code that ended a run, else the first one it warned of; empty without either."""
    warned = run.get("warnings")
    first = warned[0] if isinstance(warned, list) and warned else ""
    return one_line(run.get("code") or first, limit=20)


class UpdatesTab(EditsReviewMixin, FlowRunMixin, SaveSettingMixin, VerticalScroll):
    """Updates: last run, what's new, schedule, history and Update now.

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
    UpdatesTab #update-buttons Button { margin-right: 2; }
    UpdatesTab #run-panel, UpdatesTab #panel-news { display: none; }
    UpdatesTab #run-panel.shown, UpdatesTab #panel-news.shown { display: block; }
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
        self._looking = False  # What's new was pressed, and its answer isn't here yet
        self._enabled = False  # what the engine says; a switch change equal to it is ours
        self._time = ""
        self._read_card = False
        self.init_run()

    # ---- layout -------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        """The last run, the buttons, the run panel, the news, the schedule and the history."""
        yield self._panel("last", "Last run", Static(READING, classes="note", markup=False))
        with Horizontal(id="update-buttons"):
            yield Button("Update now", id="update", variant="primary")
            yield Button("What's new", id="whats-new")
        run = Vertical(id="run-panel", classes="panel")
        run.border_title = "Update"
        with run:
            yield Static("", id="run-title", markup=False)
            yield Static("", id="run-steps", markup=False)
            yield Vertical(id="run-result")
        yield self._panel("news", "What's new")
        schedule = Vertical(id="panel-schedule", classes="panel")
        schedule.border_title = "Schedule"
        with schedule:
            yield Static(READING, id="sched-note", classes="note", markup=False)
            with Horizontal(classes="sched-row"):
                yield Static("", id="enabled-label", classes="sched-label", markup=False)
                yield Switch(False, id="enabled", disabled=True, animate=False)
                yield Static("", id="enabled-word", classes="sched-word", markup=False)
                yield Static("", id="enabled-source", classes="sched-source", markup=False)
            with Horizontal(id="time-row", classes="sched-row"):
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
        # News nobody waits for, or that was asked for again, is from before an update.
        if source != "news" or (self._looking and source not in self._again):
            self.data[source] = value
            for name, sources in PANELS.items():
                if source in sources:
                    self._draw(name)
            if source == "news":
                self._looking = False
        if source in self._again:
            self._again.discard(source)
            self._request(source)

    # ---- drawing ------------------------------------------------------------------

    def _draw(self, name: str) -> None:
        # A read can land while the app closes and its panel is already gone: then there
        # is nothing to draw on. Any other missing widget is a bug and must show.
        if not self.query(PANEL_IDS[name]):
            return
        try:
            if name == "last":
                self._replace("#last-body", self._build_last())
            elif name == "news":
                self._replace("#news-body", self._build_news())
            elif name == "schedule":
                self._draw_schedule()
            else:
                self._draw_history()
        except Exception as exc:  # noqa: BLE001 - odd data shows a card, never a traceback
            card = broken_panel(exc)
            if name in ("last", "news"):
                self._replace(f"#{name}-body", [card])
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
            code = run_code(run)
            parts = [
                text + (f" ({code})" if code else ""),
                duration_text(run.get("seconds")),
                one_line(run.get("actor") or "someone", limit=40),
            ]
            ago = relative_time(run.get("at"), now=common.now())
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
            about_code = code_line(status)
            if about_code:
                out.append(CodeLine(about_code, review=self.edits_waiting() is not None))
            out.extend(map(CardView, late_cards(status, "updates")))
        return out

    # ---- what's new ---------------------------------------------------------------

    def look_for_news(self) -> None:
        """Ask what is out, unless that is going on already or a run is."""
        if self._looking or self.flow_running or self.refused_as_busy():
            return
        self._looking = True
        self._replace("#news-body", [Static(LOOKING, classes="note", markup=False)])
        panel = self.query_one("#panel-news")
        panel.add_class("shown")
        self.call_after_refresh(panel.scroll_visible, animate=False)
        self._request("news")

    def drop_news(self) -> None:
        """Forget the news and hide its panel: it is from before something changed."""
        self._looking = False
        self.data.pop("news", None)
        self.query("#panel-news").remove_class("shown")

    def _build_news(self) -> list[Widget]:
        news = self.data["news"]
        if isinstance(news, BridgeError):
            return [CardView(news.card)]
        lines = told(news, get_it="press Update now.")
        return [Static(Text(clean(text)), classes="line", markup=False) for text in lines]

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
        enabled, when = views.get(ENABLED_KEY), views.get(TIME_KEY)
        unknown = enabled is not None and enabled.source == UNKNOWN
        self.query_one("#sched-note", Static).update(
            Text(one_line(enabled.evidence or "", limit=200) if unknown else "")
        )
        self._show_setting(enabled, "enabled", switch)
        self._show_setting(when, "time", field)
        if enabled is not None:
            self._enabled = enabled.value == "on"
            switch.value = self._enabled
            word = UNKNOWN if unknown else "on" if self._enabled else "off"
            self.query_one("#enabled-word", Static).update(Text(word))
        # Nothing runs at that time while they are off, so there is none to show or to set.
        # When nobody knows whether they are on, neither can be set.
        off = enabled is not None and not self._enabled
        self.query_one("#time-row").display = not off
        if off:
            self.query_one("#time-error", Static).update("")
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
        control.disabled = not view.changeable or view.source == UNKNOWN

    def _show_schedule_card(self, card: dict) -> None:
        self._replace("#sched-card", [CardView(card)])

    def on_switch_changed(self, event: Switch.Changed) -> None:
        """The person flipped nightly updates: ask the engine, unless it is our own redraw."""
        event.stop()
        if event.switch.id != "enabled" or self._saving or event.value == self._enabled:
            return
        self.save_setting(ENABLED_KEY, "on" if event.value else "off")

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
            self.save_setting(TIME_KEY, when)

    def save_started(self) -> None:
        """The controls stay off until the read after the write."""
        self.query_one("#sched-card").remove_children()
        for control in self.query("#enabled, #time"):
            control.disabled = True

    def save_failed(self, card: dict) -> None:
        """Show the engine's card under the schedule."""
        if self.query("#panel-schedule"):  # gone as the app closes: nowhere to show it
            self._show_schedule_card(card)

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
                run_code(run),
                duration_text(run.get("seconds")),
                one_line(run.get("actor") or "", limit=40),
            )
            table.add_row(*(Text(c) for c in cells))

    # ---- update now ---------------------------------------------------------------

    def flow_started(self) -> None:
        """Update now and What's new stay off while a run goes."""
        for button in self.query("#update, #whats-new"):
            button.disabled = True

    def flow_ended(self) -> None:
        """Update now and What's new are back."""
        for button in self.query("#update, #whats-new"):
            button.disabled = False

    # ---- buttons ------------------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Update now, What's new, or the review of the edits that stop an update."""
        event.stop()
        if event.button.id == "update":
            self.start_flow("update")
        elif event.button.id == "whats-new":
            self.look_for_news()
        elif event.button.id == "edits-review":
            self.review_edits()
