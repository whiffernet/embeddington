"""Install screen 3, the scoreboard: the install runs as a child and every step is a frame.

`RunScreen` writes the person's answers to ``<state>/answers-<uuid>.json`` (mode 0600,
through the engine's `write_private`), runs ``install --answers PATH --json`` through the
flow runner, and deletes the file when the run ends, however it ends. Only the answers the
person changed (``Answers.given``) are written: the engine counts every answer in the file
as given and fills the rest with the plan's own defaults, so this is how ``given`` reaches
it. A plain dict has no ``given``, and all of it is written.

What the screen shows while the child runs:

    * **Frames**: one per step name, numbered from 1: the ten `INSTALL_STEPS`, or the
      seven `UPDATE_STEPS` when the answers' ``mode`` is ``update`` (the engine runs the
      update flow then). Each frame shows its step's short name, and the mark and word of
      its last step event (`STEP_MARKS`): ``·`` not yet, ``● rolling`` with the time so far,
      ``╳ strike``, ``/ spare``, ``✕ gutter``, ``◆ your turn``. An event with a step or
      state that isn't text is ignored.
    * **What is running**: the line under the frames says in a plain sentence what the
      rolling step does (`STEP_SENTENCES`).
    * **Lane**: while the ``graph`` frame rolls, a ball runs down a lane toward the pins.
      It shows activity, not progress (the graph updater reports no bytes), under the label
      ``Downloading and restoring the graph · about 1.2 GB · 3m 10s``.
    * **Log**: every stderr line, through `clean`, in a `Log` (which does no markup),
      keeping the last `LOG_LINES`.

How a run ends (exit codes are the engine's: 0 done, 3 waiting for a person, 1 failed):

    * 0, or 3 once the last frame has finished: `DoneScreen` with the receipt and what is
      waiting.
    * 3 before the run got to the end (``ok`` false, or the run held before it started,
      as it does for a container app to install): the receipt's lines (what the person
      has to do, such as Colima's steps), a line saying the install is paused and what to
      press, then **Review** and ``Your turn: {title}`` per waiting change; once every one
      is applied, **Continue install** runs again. The log's last line points up at them.
    * Anything else: the receipt's lines (the engine's own words for why it stopped) and
      the first error card (``errors[0]``, or the document's ``error``), with **Try
      again** (the same answers) and **Copy for Claude** (the debug bundle). An EMB-99
      card stands in only when the run left neither a receipt nor a card.

While the child runs the person can't leave the screen (ruling R11). ``q``, Ctrl+C and the
app's quit action ask `STOP_QUESTION`; Yes calls ``flows.stop()`` (SIGTERM, then SIGKILL)
and, once the child has gone, dismisses with ``"stopped"`` so the install flow reopens the
choices. Escape, once nothing runs, dismisses with ``"back"``; the receipt's **Open the
control center** dismisses with ``"control"``.

No freezes: the run is an async worker on the event loop; the 0.25 s timer only redraws
frames and the lane and never changes screens; every late callback checks ``still_here``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import Iterable
from pathlib import Path

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Log, Static

from installer.tui.bridge import (
    INSTALL_STEPS,
    UPDATE_STEPS,
    BridgeError,
    clean,
    elapsed_text,
    human_size,
    make_card,
    one_line,
    write_private,
)
from installer.tui.install.done import DoneScreen, WaitingItems, receipt_lines, waiting_items
from installer.tui.install.welcome import INSTALL_HEADER
from installer.tui.lifetime import still_here
from installer.tui.widgets import STEP_MARKS, CardView

__all__ = [
    "LANE_LABEL",
    "STOP_QUESTION",
    "Frame",
    "Lane",
    "RunScreen",
    "StopConfirm",
    "answers_text",
    "background_text",
    "download_size",
    "elapsed_text",
    "failure_card",
    "receipt_lines",
    "run_steps",
]

STOP_QUESTION = "The install is still running. Stop it?"
STOPPING = "Stopping the install…"
LANE_LABEL = "Downloading and restoring the graph"
STARTING = "Getting ready."
# What each step does, for the line under the frames. The frames have room for one word.
STEP_SENTENCES = {
    "check": "Checking this machine: disk space, ports and Python.",
    "docker": "Checking that your container runtime answers.",
    "code": "Getting the newest embeddington code.",
    "stack": "Starting the databases and the search model. The first time takes a while.",
    "graph": "Loading your releases into the databases.",
    "prove": "Testing that the databases answer with real data.",
    "record": "Adding this run to the history.",
    "claude": "Connecting embeddington to Claude.",
    "updates": "Setting up nightly updates the way you chose.",
    "command": "Setting up the embeddington command.",
    "receipt": "Writing the receipt.",
}
TURN_PREFIX = "Your turn: "
# What a paused run says, above its buttons. The log gets a line too: that is where people
# are looking when the run pauses, and its last words are often an error.
PAUSED = "The install is paused. "
TURN_REVIEW = "Press Review to see the change, then Approve it if you agree."
TURN_STEPS = "Do what it says here, then press Continue install."
TURN_APPROVED = "Approved. Now press Continue install."
# The change's own words first: there can be something to do before the install can go on.
TURN_APPROVED_SAID = "Approved. {said} Press Continue install when you're ready."
TURN_REJECTED = "You rejected a change this install needs, so it stops here."
TURN_FAILED = "You approved a change this install needs, but it failed: {said}"
TURN_WITHDRAWN = "A change this install needs no longer waits, so it stops here."
TURN_BACK = "Esc goes back."
TURN_AGAIN = "Esc goes back; Install there asks for it again."
LOG_REVIEW = "Press Review, above this log, to go on."
LOG_STEPS = "What to do is above this log, with the Continue install button."
TICK_SECONDS = 0.25
GRAPH_STEP = "graph"
LOG_LINES = 2000
RECEIPT_LIMIT = 500
_FINISHED = ("done", "skipped", "waiting")
_PINS = ("  ▲  ", " ▲ ▲ ", "▲ ▲ ▲")
STOP_BACKGROUND = "embeddington stop --background"
WAIT_FOR_IT = "Wait until it has ended, then press Try again."
# The engine's EMB-99 fix (`installer.engine.cards.unexpected_error`), for a run that
# ended without a card of its own.
UNEXPECTED_FIX = (
    "Run `embeddington bundle`, then open an issue at "
    "https://github.com/whiffernet/embeddington/issues and attach the file it writes."
)


def _how_it_ended(items: list[dict]) -> str:
    """Why a paused install can't go on, once none of its changes waits any more.

    Args:
        items: `WaitingItems.items`, at least one of them not applied.

    Returns:
        A sentence for each way they ended, then the way back.
    """
    ended = {item["status"] for item in items}
    lines = [TURN_REJECTED] if "rejected" in ended else []
    lines += [
        TURN_FAILED.format(said=item["said"] or "it gave no reason.")
        for item in items
        if item["status"] == "failed"
    ]
    if not lines:
        lines.append(TURN_WITHDRAWN)
    # Only a no stands: what failed or was withdrawn is asked for again.
    return " ".join([*lines, TURN_BACK if "rejected" in ended else TURN_AGAIN])


def background_text(run: dict) -> str:
    """Say that a run is going in the background, where it is and how to stop it.

    Args:
        run: Its ``flow``, and the ``step``, ``number`` and ``of`` when they are known.

    Returns:
        Two sentences for the person.
    """
    called = {"install": "An install", "update": "An update"}.get(str(run.get("flow")), "A run")
    at = ""
    if isinstance(run.get("number"), int):
        at = f", step {run['number']} of {run.get('of')} ({one_line(run.get('step'), limit=20)})"
    return f"{called} is running in the background{at}. To stop it: {STOP_BACKGROUND}"


def download_size(offered: Iterable, releases: str | None) -> int | None:
    """The bytes the answered releases download, for the lane's label.

    Args:
        offered: The offered releases (`Offered`: ``name``, ``baseline_size_bytes``).
        releases: The ``releases`` answer: ``all`` or names joined by commas.

    Returns:
        The sum of the picked releases' download sizes, or None when nothing offered
        matches (the label then leaves the size out).
    """
    offered = list(offered or [])
    if not offered or not isinstance(releases, str):
        return None
    words = [w.strip() for w in releases.split(",") if w.strip()]
    if words == ["all"]:
        picked = offered
    else:
        picked = [o for o in offered if o.name in set(words)]
    sizes = [o.baseline_size_bytes for o in picked if isinstance(o.baseline_size_bytes, int)]
    return sum(sizes) if sizes else None


def answers_text(answers: dict) -> str:
    """The answers file's text: the given answers of an `Answers`, all of a plain dict.

    Args:
        answers: ``{question id: answer}``, optionally with ``given``.

    Returns:
        A JSON object of text answers.
    """
    given = getattr(answers, "given", None)
    chosen = {k: str(v) for k, v in answers.items() if given is None or k in given}
    return json.dumps(chosen, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def run_steps(answers: dict) -> tuple[str, ...]:
    """The scoreboard's frames for these answers: the update flow's steps for ``mode=update``.

    Args:
        answers: The install answers.

    Returns:
        `UPDATE_STEPS` when the answers say ``mode=update``, else `INSTALL_STEPS`.
    """
    return UPDATE_STEPS if answers.get("mode") == "update" else INSTALL_STEPS


def failure_card(exit_code: int | None, doc: dict | None) -> dict | None:
    """The card to show for a run that failed, if any.

    Args:
        exit_code: The child's exit code.
        doc: Its ``--json`` document, or None.

    Returns:
        ``errors[0]`` when the run raised cards, else the document's ``error`` (an error
        document). With neither, None when the receipt says why in the engine's own
        words, and an EMB-99 card naming the exit code when it doesn't.
    """
    doc = doc if isinstance(doc, dict) else {}
    errors = doc.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        return errors[0]
    if isinstance(doc.get("error"), dict):
        return doc["error"]
    if receipt_lines(doc):
        return None
    return make_card(
        "EMB-99",
        f"The install stopped before it finished (exit code {exit_code}).",
        UNEXPECTED_FIX,
        fix_command="embeddington bundle",
    )


class Frame(Static):
    """One scoreboard frame: its number, its step, and the mark and word of its state.

    Attributes:
        number: 1-10.
        state: The last state its step reported (`installer.engine.progress.STATES`), or
            None before the step starts.
        started: When the step started (``time.monotonic``), while it rolls.
    """

    DEFAULT_CSS = """
    Frame {
        width: 1fr;
        height: auto;
        min-height: 5;
        text-align: center;
        border-right: vkey $panel;
        color: $text-muted;
    }
    Frame.last { border-right: none; }
    Frame.-start { color: $primary; text-style: bold; }
    Frame.-done { color: $success; }
    Frame.-skipped { color: $foreground; }
    Frame.-failed { color: $error; text-style: bold; }
    Frame.-waiting { color: $warning; text-style: bold; }
    """

    def __init__(self, number: int, step: str, **kwargs) -> None:
        """Start the frame empty.

        Args:
            number: Its place, 1-10.
            step: Its step name (also the widget's ``name``).
            **kwargs: Passed to `Static`.
        """
        super().__init__("", name=step, markup=False, **kwargs)
        self.number = number
        self.state: str | None = None
        self.started: float | None = None

    @property
    def mark(self) -> str:
        """The frame's mark (``·``, ``●``, ``╳``, ``/``, ``✕`` or ``◆``)."""
        return STEP_MARKS[self.state][0]

    @property
    def word(self) -> str:
        """The frame's word (blank before its step starts)."""
        return STEP_MARKS[self.state][1]

    def on_mount(self) -> None:
        """Draw the empty frame."""
        self.redraw()

    def reset(self) -> None:
        """Back to not yet, for a new run."""
        self.set_state(None)

    def set_state(self, state: str | None, now: float | None = None) -> None:
        """Show a new state; one the scoreboard doesn't know is ignored.

        Args:
            state: One of `STEP_MARKS`' keys.
            now: ``time.monotonic()`` when it arrived.
        """
        if state is not None and (not isinstance(state, str) or state not in STEP_MARKS):
            return
        if self.state is not None:
            self.remove_class(f"-{self.state}")
        self.state = state
        self.started = (now if now is not None else time.monotonic()) if state == "start" else None
        if state is not None:
            self.add_class(f"-{state}")
        self.redraw(now)

    def elapsed(self, now: float | None = None) -> float:
        """Seconds since the step started (0 when it isn't rolling)."""
        if self.started is None:
            return 0.0
        return (now if now is not None else time.monotonic()) - self.started

    def redraw(self, now: float | None = None) -> None:
        """Draw the number, the step, the mark, the word and, while rolling, the time.

        Args:
            now: ``time.monotonic()``, for the time so far.
        """
        lines = [str(self.number), self.name or "", self.mark, self.word]
        if self.state == "start":
            lines.append(elapsed_text(self.elapsed(now)))
        self.update(Text("\n".join(lines)))


class Lane(Static):
    """A ball rolling toward the pins while the graph downloads; activity, not progress.

    Attributes:
        position: How far the ball has rolled, in ticks.
    """

    DEFAULT_CSS = """
    Lane { height: 4; padding: 0 1; display: none; color: $secondary; }
    """

    def __init__(self, **kwargs) -> None:
        """Start the ball at the foul line.

        Args:
            **kwargs: Passed to `Static`.
        """
        super().__init__("", markup=False, **kwargs)
        self.position = 0

    def draw(self, elapsed: float, size_bytes: int | None) -> None:
        """Draw the lane, the pins and the label.

        Args:
            elapsed: Seconds the graph step has rolled.
            size_bytes: The download's size, or None to leave it out of the label.
        """
        track = max(10, (self.content_size.width or 60) - len(_PINS[0]) - 1)
        ball = self.position % track
        rows = [
            "─" * track + " " + _PINS[0],
            " " * ball + "●" + " " * (track - ball - 1) + " " + _PINS[1],
            "─" * track + " " + _PINS[2],
        ]
        parts = [LANE_LABEL]
        if isinstance(size_bytes, int) and not isinstance(size_bytes, bool) and size_bytes > 0:
            parts.append(f"about {human_size(size_bytes)}")
        parts.append(elapsed_text(elapsed))
        self.update(Text("\n".join([*rows, " · ".join(parts)])))


class StopConfirm(ModalScreen[bool]):
    """Ask before stopping a running install; True for Yes.

    It starts on No: a stray Enter must never stop an install.
    """

    # As the window's own first selection, not from `on_mount`: that comes a moment later, and
    # until then Textual has the first control selected, which is Yes.
    AUTO_FOCUS = "#no"

    BINDINGS = [Binding("escape", "no", "No")]

    DEFAULT_CSS = """
    StopConfirm { align: center middle; }
    #stop-confirm {
        width: 50;
        height: auto;
        border: round $warning;
        background: $surface;
        padding: 0 1;
    }
    #stop-buttons { height: auto; padding-top: 1; }
    #stop-buttons Button { margin-right: 2; }
    """

    def compose(self) -> ComposeResult:
        """The question and Yes / No."""
        with Vertical(id="stop-confirm"):
            yield Static(STOP_QUESTION, id="stop-question", markup=False)
            with Horizontal(id="stop-buttons"):
                yield Button("Yes", id="yes", variant="error")
                yield Button("No", id="no", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Yes stops the install; No leaves it running."""
        event.stop()
        self.dismiss(event.button.id == "yes")

    def action_no(self) -> None:
        """Escape is No."""
        self.dismiss(False)


class RunScreen(Screen[str]):
    """The scoreboard: runs the install as a child process and shows every step.

    Dismisses with ``"stopped"`` (the person stopped it), ``"back"`` (Escape once nothing
    runs) or ``"control"`` (from the receipt).

    Attributes:
        flows: The flow runner (`installer.tui.flows.FlowRunner` or a demo double).
        answers: The answers to install with.
        download_bytes: The graph download's size for the lane's label, or None; may be
            set after the screen opens.
    """

    BINDINGS = [
        Binding("ctrl+c", "ask_to_stop", "Stop", show=False),
        Binding("escape", "back", "Back"),
    ]

    DEFAULT_CSS = """
    #frames { height: auto; border-top: solid $panel; border-bottom: solid $panel; }
    #run-step { height: auto; padding: 0 1; }
    #run-status { height: auto; padding: 0 1; color: $warning; }
    #run-outcome { height: auto; max-height: 60%; padding: 0 1; }
    #run-receipt, #run-card, #run-turns { height: auto; }
    #turn-says { height: auto; color: $warning; text-style: bold; }
    #run-buttons { height: auto; }
    #run-buttons Button { margin-right: 2; display: none; }
    #run-log { height: 1fr; min-height: 3; border-top: solid $panel; }
    """

    def __init__(
        self, flows, answers: dict[str, str], download_bytes: int | None, *, bridge=None
    ) -> None:
        """Keep what the run needs; it starts when the screen mounts.

        Args:
            flows: The flow runner; its ``state_dir`` gets the answers file.
            answers: The answers (an `Answers` passes only its ``given`` ones on).
            download_bytes: The graph download's size, or None.
            bridge: The bridge for the review modal and the bundle; defaults to the app's.
        """
        super().__init__()
        self.flows = flows
        self.answers = answers
        self.download_bytes = download_bytes
        self.steps = run_steps(answers)
        self._bridge = bridge
        self._running = False
        self._stopping = False
        self._question: StopConfirm | None = None
        self._done_doc: dict | None = None
        self._leaving: str | None = None
        self._stop_task: asyncio.Task | None = None

    @property
    def bridge(self):
        """The bridge the review modal and the bundle use."""
        return self._bridge if self._bridge is not None else self.app.bridge

    @property
    def flow_running(self) -> bool:
        """Whether the install child is running (the app's quit asks first while it is)."""
        return self._running

    # ---- layout -------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        """The header, the frames, the lane, the outcome, the log and the key bar."""
        yield Static(INSTALL_HEADER, id="install-header", classes="header", markup=False)
        with Horizontal(id="frames"):
            for number, name in enumerate(self.steps, start=1):
                classes = "last" if number == len(self.steps) else ""
                yield Frame(number, name, id=f"frame-{number}", classes=classes)
        yield Static("", id="run-step", markup=False)
        yield Lane(id="lane")
        yield Static("", id="run-status", markup=False)
        with VerticalScroll(id="run-outcome"):
            yield Vertical(id="run-receipt")
            yield Vertical(id="run-card")
            yield Vertical(id="run-turns")
            with Horizontal(id="run-buttons"):
                yield Button("Try again", id="retry", variant="primary")
                yield Button("Continue install", id="continue", variant="primary")
                yield Button("Copy for Claude", id="copy")
        yield Log(id="run-log", highlight=False, max_lines=LOG_LINES)
        yield Footer()

    def on_mount(self) -> None:
        """Start the redraw timer and the run."""
        self.set_interval(TICK_SECONDS, self._tick)
        self._start_run()

    def frame(self, step: str) -> Frame | None:
        """The frame of ``step``, or None for a step the scoreboard doesn't have."""
        if not isinstance(step, str) or step not in self.steps:
            return None
        found = self.query(f"#frame-{self.steps.index(step) + 1}")
        return found.first(Frame) if found else None  # None while the screen is taken down

    # ---- the run ------------------------------------------------------------------

    def _start_run(self) -> None:
        self._running = True
        self._done_doc = None
        for frame in self.query(Frame):
            frame.reset()
        self.query_one(Lane).display = False
        self._say_step(STARTING)
        for slot in ("#run-receipt", "#run-card", "#run-turns"):
            self.query_one(slot).remove_children()
        for button in self.query("#run-buttons Button"):
            button.display = False
        self.refresh_bindings()
        self._run()

    @work(exclusive=True, group="install-run")
    async def _run(self) -> None:
        """Write the answers, run the child to its end, and always delete the answers."""
        path = Path(self.flows.state_dir) / f"answers-{uuid.uuid4().hex}.json"
        outcome = None
        card = None
        try:
            going = await asyncio.to_thread(self._background_run)
            if going is not None:
                card = make_card("EMB-94", background_text(going), WAIT_FOR_IT)
            else:
                await asyncio.to_thread(write_private, path, answers_text(self.answers))
                outcome = await self.flows.run(
                    ["install", "--answers", str(path), "--json"],
                    on_line=self._on_line,
                    on_step=self._on_step,
                )
        except Exception as exc:  # noqa: BLE001 - shown as a card, never a traceback
            card = make_card(
                "EMB-99",
                f"Something unexpected went wrong ({type(exc).__name__}).",
                UNEXPECTED_FIX,
                fix_command="embeddington bundle",
            )
        finally:
            with contextlib.suppress(OSError):
                path.unlink()
            self._running = False
        stop, self._stop_task = self._stop_task, None
        if stop is not None:
            # The child can exit before the stop has finished (its last step SIGKILLs the
            # whole group): let it finish before this screen, and its workers, go away.
            with contextlib.suppress(Exception):
                await stop
        self._finished(outcome, card)

    def _background_run(self) -> dict | None:
        """The run going in the background, or None: also when that can't be told."""
        try:
            return self.bridge.background_run()
        except BridgeError:
            return None

    def _on_line(self, text: str) -> None:
        if not still_here(self):
            return
        self.query_one("#run-log", Log).write_line(clean(text))

    def _on_step(self, event: dict) -> None:
        if not still_here(self) or not isinstance(event, dict):
            return
        step, state = event.get("step"), event.get("state")
        if not isinstance(step, str) or not isinstance(state, str) or state not in STEP_MARKS:
            return  # a malformed event never ends the run
        frame = self.frame(step)
        if frame is None:
            return
        now = time.monotonic()
        frame.set_state(state, now)
        if state == "start":
            self._say_step(STEP_SENTENCES.get(step, ""))
        if step == GRAPH_STEP:
            self._draw_lane(now)

    def _say_step(self, sentence: str) -> None:
        """Say in the line under the frames what is running ('' when nothing is)."""
        for says in self.query("#run-step").results(Static):
            says.update(sentence)

    def _draw_lane(self, now: float) -> None:
        lanes = self.query(Lane)
        if not lanes:
            return  # the screen is being taken down
        lane = lanes.first()
        graph = self.frame(GRAPH_STEP)
        rolling = graph is not None and graph.state == "start"
        lane.display = rolling
        if rolling:
            lane.draw(graph.elapsed(now), self.download_bytes)

    def _tick(self) -> None:
        """Redraw the rolling frames' times and roll the ball; never changes screens.

        Widgets are looked up with ``query`` (never ``query_one``): while the app closes,
        the screen can still be attached with its children already gone.
        """
        if not still_here(self):
            return
        now = time.monotonic()
        for frame in self.query(Frame):
            if frame.state == "start":
                frame.redraw(now)
        for lane in self.query(Lane):
            if lane.display:
                lane.position += 1
        self._draw_lane(now)

    # ---- how it ended -------------------------------------------------------------

    def _finished(self, outcome, card: dict | None) -> None:
        if not still_here(self):
            return
        self.refresh_bindings()
        self._say_step("")
        if self._stopping:
            self._stopping = False
            self.query_one("#run-status", Static).update("")
            if outcome is None or outcome.exit_code not in (0, 3):
                self._leave("stopped")
                return
            # It finished on its own just before the stop reached it: show how it ended.
        self._close_question()
        code = outcome.exit_code if outcome is not None else None
        doc = outcome.doc if outcome is not None and isinstance(outcome.doc, dict) else None
        if card is None and code == 0:
            self._open_done(doc)
        elif card is None and code == 3 and not self._paused(doc):
            self._open_done(doc)
        elif card is None and code == 3:
            self._show_turn(doc)
        else:
            self._show_failure(card if card is not None else failure_card(code, doc), doc)

    def _paused(self, doc: dict | None) -> bool:
        """Exit 3 before the end: it held for a person, rather than finished with changes."""
        if doc is not None and doc.get("ok") is False:
            return True
        last = self.frame(self.steps[-1])
        return last is None or last.state not in _FINISHED

    def _show_receipt(self, doc: dict | None) -> None:
        """The engine's own words for how the run ended, as plain lines."""
        lines = receipt_lines(doc)
        if lines:
            self.query_one("#run-receipt").mount(
                *(Static(text, classes="receipt-line", markup=False) for text in lines)
            )

    def _show_failure(self, card: dict | None, doc: dict | None = None) -> None:
        self._show_receipt(doc)
        if card is not None:
            self.query_one("#run-card").mount(CardView(card))
        self.query_one("#retry", Button).display = True
        self.query_one("#copy", Button).display = True
        self.query_one("#retry", Button).focus()

    def _show_turn(self, doc: dict | None) -> None:
        self._show_receipt(doc)
        items = waiting_items(doc)
        says = Static(PAUSED + (TURN_REVIEW if items else TURN_STEPS), id="turn-says", markup=False)
        waiting = WaitingItems(
            self.bridge, items, prefix=TURN_PREFIX, take_focus=True, id="run-waiting"
        )
        self.query_one("#run-turns").mount(says, waiting)
        log = self.query_one("#run-log", Log)
        log.write_lines(["", PAUSED + (LOG_REVIEW if items else LOG_STEPS)])
        cont = self.query_one("#continue", Button)
        cont.display = waiting.all_applied
        if not items:
            cont.focus()

    def on_waiting_items_changed(self, event: WaitingItems.Changed) -> None:
        """Show **Continue install** once every waiting change is applied, and say so."""
        event.stop()
        statuses = {item["status"] for item in event.waiting_items.items}
        said = " ".join(item["said"] for item in event.waiting_items.items if item["said"])
        for says in self.query("#turn-says").results(Static):
            if event.waiting_items.all_applied:
                says.update(TURN_APPROVED_SAID.format(said=said) if said else TURN_APPROVED)
            elif "pending" not in statuses:
                says.update(_how_it_ended(event.waiting_items.items))
        cont = self.query_one("#continue", Button)
        cont.display = event.waiting_items.all_applied and not self._running
        if cont.display:
            cont.focus()

    def _open_done(self, doc: dict | None) -> None:
        self._done_doc = doc if doc is not None else {}
        self._open_done_when_on_top()

    def _open_done_when_on_top(self) -> None:
        """Push the receipt once this screen is the one on top (a modal may be over it)."""
        if self._done_doc is None or self.app.screen is not self:
            return
        doc, self._done_doc = self._done_doc, None
        self.app.push_screen(DoneScreen(doc, bridge=self.bridge), self._done_closed)

    def _done_closed(self, result: str | None) -> None:
        if result is not None:
            self._leave(result)

    def _leave(self, outcome: str) -> None:
        """Dismiss with ``outcome``, after closing anything open over this screen."""
        if self.app.screen is self:
            self.dismiss(outcome)
            return
        self._leaving = outcome
        self.pop_until_active()

    def on_screen_resume(self) -> None:
        """Back on top: finish leaving, or open the receipt that waited for a modal."""
        if self._leaving is not None:
            outcome, self._leaving = self._leaving, None
            self.dismiss(outcome)
            return
        self._open_done_when_on_top()

    # ---- stopping -----------------------------------------------------------------

    def ask_to_stop(self) -> None:
        """Ask `STOP_QUESTION` (once at a time) while the child runs."""
        if not self._running or self._stopping or self._question is not None:
            return
        self._question = StopConfirm()
        self.app.push_screen(self._question, self._stop_answered)

    def _stop_answered(self, yes: bool | None) -> None:
        self._question = None
        if not yes or not self._running or self._stopping or not still_here(self):
            return
        self._stopping = True
        self.query_one("#run-status", Static).update(STOPPING)
        self.refresh_bindings()
        # A task of the event loop's, not a worker of this screen's: the run worker awaits
        # it before the screen leaves, and leaving can never cancel it half-way.
        self._stop_task = asyncio.ensure_future(self.flows.stop())

    def _close_question(self) -> None:
        """The run ended while the question was open: there is nothing left to stop."""
        question, self._question = self._question, None
        if question is not None and self.app.screen is question:
            question.dismiss(False)

    # ---- keys and buttons ---------------------------------------------------------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Ctrl+C asks only while the child runs; Escape works only once it doesn't."""
        if action == "ask_to_stop":
            return self._running and not self._stopping
        if action == "back":
            return not self._running
        return True

    def action_ask_to_stop(self) -> None:
        """Ctrl+C while the child runs."""
        self.ask_to_stop()

    def action_back(self) -> None:
        """Escape: back to the choices, once nothing runs."""
        if not self._running:
            self._leave("back")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Try again and Continue install re-run the same answers; Copy for Claude copies."""
        button = event.button.id
        if button in ("retry", "continue"):
            event.stop()
            if not self._running:
                self._start_run()
        elif button == "copy":
            event.stop()
            self._copy_bundle()

    @work(thread=True, exclusive=True, group="install-bundle")
    def _copy_bundle(self) -> None:
        """Write the debug bundle off the event loop."""
        try:
            path, text, copied = self.bridge.bundle()
        except BridgeError as err:
            self.app.call_from_thread(self._bundle_failed, err.card)
            return
        self.app.call_from_thread(self._bundle_ready, path, text, copied)

    def _bundle_ready(self, path, text: str, copied: bool = False) -> None:
        if not still_here(self):
            return
        self.app.copy_to_clipboard(text)  # OSC 52: helps over SSH, but can't say it worked
        where = one_line(path, limit=200)
        if copied:
            message = f"The bundle is on your clipboard. Give this file to your Claude: {where}"
        else:
            message = (
                f"The bundle is saved to {where}. Copy it from there "
                "(this terminal can't reach the clipboard)."
            )
        self.notify(message, markup=False)

    def _bundle_failed(self, card: dict) -> None:
        if not still_here(self):
            return
        summary = one_line(card.get("summary") or "", limit=200)
        code = one_line(card.get("code") or "", limit=12)
        self.notify(f"{code}: {summary}", severity="error", markup=False)
