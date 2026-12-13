"""Install screen 2, "review your choices": one row per plan question, then Install.

Everything shown comes from the plan: the questions in its order, each one's prompt and
options, the recommendation's reason, the ``actions`` with their change levels and (read
through the bridge's settings) the state folder and how it was found. The screen decides
nothing: the time check is the engine's `normalize_time`.

How a question is answered:
    * ``install_dir``, ``runtime`` and ``releases`` show their value and a **Change…**
      button. Each id maps to an opener in ``ChoicesScreen.pickers``; for now every opener
      is `open_generic_select`, a list of the question's options. Task 9 swaps the real
      pickers in by replacing those mapping entries (an opener takes the question dict and
      calls ``set_answer`` when the person picks).
    * ``updates_time`` is an `Input` that must read as a 24-hour ``HH:MM``; a bad time
      disables **Install** and says so.
    * Every other question (``claude_code``, ``claude_desktop``, ``updates``,
      ``path_entry``, ``mode`` and any id the screen has never seen) is an inline `Select`
      over the question's options, so a new engine question never breaks the screen.

**Install** dismisses the screen with `Answers`: ``{id: value}`` plus ``given``, the ids
the person changed. Escape dismisses with None (back to what I found). Engine text is
untrusted and is shown through `one_line` as plain `Text`.
"""

from __future__ import annotations

from collections.abc import Callable

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Collapsible, Footer, Input, OptionList, Select, Static
from textual.widgets.option_list import Option

from installer.tui.bridge import BridgeError, normalize_time, one_line
from installer.tui.install.answers import Answers
from installer.tui.widgets import CardView

TIME_QUESTION = "updates_time"
PICKER_QUESTIONS = ("install_dir", "runtime", "releases")
TIME_MESSAGE = "Use a time like 06:00 (24-hour)."
STATE_FOLDER_KEY = "state.dir"
_LABEL_LIMIT = 70


def option_label(option: dict) -> str:
    """The words for an option: its label, else its value, on one line.

    Args:
        option: A plan option.

    Returns:
        Cleaned text.
    """
    return one_line(option.get("label") or option.get("value") or "", limit=_LABEL_LIMIT)


class SelectModal(ModalScreen["str | None"]):
    """A list of a question's options; dismisses with the value picked, or None on Escape."""

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, question: dict, current: str) -> None:
        """Start with ``current`` highlighted.

        Args:
            question: The plan question.
            current: The answer now.
        """
        super().__init__()
        self.question = question
        self.values = [o["value"] for o in question["options"]]
        self.current = current

    def compose(self) -> ComposeResult:
        """The prompt and the options."""
        with Vertical(id="select-modal"):
            yield Static(
                one_line(self.question.get("prompt") or "", limit=120),
                classes="picker-title",
                markup=False,
            )
            yield OptionList(*(Option(Text(option_label(o))) for o in self.question["options"]))

    def on_mount(self) -> None:
        """Highlight the current answer and give the list the keyboard."""
        options = self.query_one(OptionList)
        if self.current in self.values:
            options.highlighted = self.values.index(self.current)
        options.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Enter on an option picks it."""
        event.stop()
        self.dismiss(self.values[event.option_index])

    def action_close(self) -> None:
        """Escape changes nothing."""
        self.dismiss(None)


class ChoiceRow(Vertical):
    """One question: its prompt, the control, and the recommendation's reason."""

    def __init__(self, question: dict, **kwargs) -> None:
        """Keep the question.

        Args:
            question: The plan question.
            **kwargs: Passed to `Vertical`.
        """
        super().__init__(classes="choice-row", **kwargs)
        self.question = question
        self.question_id: str = question["id"]


class ChoicesScreen(Screen[Answers]):
    """The plan's questions with their recommended answers, ready to change.

    Attributes:
        answers: ``{question id: answer}`` now.
        given: The question ids the person changed.
        pickers: Question id -> opener, called with the question dict by **Change…**.
    """

    BINDINGS = [Binding("escape", "back", "Back")]

    def __init__(self, bridge, plan: dict) -> None:
        """Start every answer at the plan's recommended default.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            plan: The ``install-plan`` document from `Bridge.plan`.
        """
        super().__init__()
        self.bridge = bridge
        self.plan = plan
        self.questions: list[dict] = list(plan.get("questions", []))
        self.answers: dict[str, str] = {q["id"]: q["default"] for q in self.questions}
        self.given: set[str] = set()
        self.pickers: dict[str, Callable[[dict], None]] = {
            qid: self.open_generic_select for qid in PICKER_QUESTIONS
        }
        self._time_ok = True

    # ---- layout -------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        """The header, one row per question, Advanced, and the buttons."""
        yield Static("Review your choices", id="choices-header", classes="header", markup=False)
        with VerticalScroll(id="choices-scroll"):
            for question in self.questions:
                yield from self._row(question)
            with Collapsible(title="Advanced", collapsed=True, id="advanced"):
                for action in self.plan.get("actions", []):
                    label = one_line(action.get("label") or "", limit=_LABEL_LIMIT)
                    level = one_line(action.get("level") or "", limit=20)
                    yield Static(f"{label}  ({level})", classes="advanced-line", markup=False)
                yield Static("Data folder: reading…", id="state-folder", markup=False)
        yield Static("", id="time-error", markup=False)
        with Horizontal(id="choices-buttons"):
            yield Button("Install", id="install", variant="primary")
        yield Footer()

    def _row(self, question: dict) -> ComposeResult:
        qid = question["id"]
        current = self.answers[qid]
        recommended = next((o for o in question["options"] if o.get("recommended")), None)
        recommended = recommended or (question["options"][0] if question["options"] else {})
        with ChoiceRow(question):
            yield Static(
                one_line(question.get("prompt") or qid, limit=120),
                classes="choice-prompt",
                markup=False,
            )
            if qid == TIME_QUESTION:
                yield Input(value=current, id=f"answer-{qid}", classes="choice-control")
            elif qid in PICKER_QUESTIONS:
                with Horizontal(classes="choice-line"):
                    yield Static(
                        self._shown_value(question, current),
                        id=f"value-{qid}",
                        classes="choice-value",
                        markup=False,
                    )
                    yield Button("Change…", id=f"change-{qid}", classes="choice-control")
            else:
                values = [o["value"] for o in question["options"]]
                yield Select(
                    [(Text(option_label(o)), o["value"]) for o in question["options"]],
                    value=current if current in values else Select.BLANK,
                    allow_blank=current not in values,
                    id=f"answer-{qid}",
                    classes="choice-control",
                )
            reason = one_line(recommended.get("reason") or "", limit=140)
            if reason:
                yield Static(reason, classes="choice-reason", markup=False)

    @staticmethod
    def _shown_value(question: dict, value: str) -> str:
        for option in question["options"]:
            if option["value"] == value:
                return option_label(option)
        return one_line(value, limit=_LABEL_LIMIT)

    def on_mount(self) -> None:
        """Read the state folder for Advanced."""
        self._read_state_folder()

    @work(thread=True, group="choices-state-folder")
    def _read_state_folder(self) -> None:
        """Read the data folder and how it was found, off the event loop."""
        try:
            views = self.bridge.settings()
        except BridgeError as err:
            self.app.call_from_thread(self._state_folder_failed, err.card)
            return
        view = next((v for v in views if v.key == STATE_FOLDER_KEY), None)
        text = "Data folder: not reported"
        if view is not None:
            how = view.evidence or view.source
            text = (
                f"Data folder: {one_line(view.value, limit=120)}"
                f" (how it was found: {one_line(how, limit=60)})"
            )
        self.app.call_from_thread(self.query_one("#state-folder", Static).update, Text(text))

    def _state_folder_failed(self, card: dict) -> None:
        self.query_one("#state-folder").remove()
        self.query_one("#advanced").query_one("Contents").mount(CardView(card))

    # ---- answering ----------------------------------------------------------------

    def set_answer(self, qid: str, value: str) -> None:
        """Record an answer; a value different from the current one counts as given.

        The pickers (Task 9) call this when the person picks.

        Args:
            qid: The question id.
            value: The new answer.
        """
        if self.answers.get(qid) == value:
            return
        self.answers[qid] = value
        self.given.add(qid)
        shown = self.query(f"#value-{qid}")
        if shown:
            question = next(q for q in self.questions if q["id"] == qid)
            shown.first(Static).update(Text(self._shown_value(question, value)))

    def on_select_changed(self, event: Select.Changed) -> None:
        """A Select row changed (the value it started with is not a change)."""
        event.stop()
        qid = (event.select.id or "").removeprefix("answer-")
        if isinstance(event.value, str) and qid in self.answers:
            self.set_answer(qid, event.value)

    def on_input_changed(self, event: Input.Changed) -> None:
        """The time field changed: keep a valid time, or disable Install and say why."""
        event.stop()
        try:
            time = normalize_time(event.value)
        except ValueError:
            self._time_ok = False
            self.query_one("#time-error", Static).update(TIME_MESSAGE)
        else:
            self._time_ok = True
            self.query_one("#time-error", Static).update("")
            self.set_answer(TIME_QUESTION, time)
        self.query_one("#install", Button).disabled = not self._time_ok

    def open_generic_select(self, question: dict) -> None:
        """Open a list of the question's options (stands in for the real pickers).

        Args:
            question: The plan question.
        """
        qid = question["id"]

        def picked(value: str | None) -> None:
            if value is not None:
                self.set_answer(qid, value)

        self.app.push_screen(SelectModal(question, self.answers[qid]), picked)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Change… opens that question's picker; Install hands the answers back."""
        event.stop()
        button = event.button.id or ""
        if button == "install" and self._time_ok:
            self.dismiss(Answers(self.answers, self.given))
        elif button.startswith("change-"):
            qid = button.removeprefix("change-")
            question = next((q for q in self.questions if q["id"] == qid), None)
            if question is not None:
                self.pickers.get(qid, self.open_generic_select)(question)

    def action_back(self) -> None:
        """Escape goes back to what I found."""
        self.dismiss(None)
