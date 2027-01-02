"""Install screen 2, "review your choices": one row per plan question, then Install.

Everything shown comes from the plan: the questions in its order, each one's prompt and
options, what it says about the chosen answer, the ``actions`` with their change levels and (read
through the bridge's settings) the state folder and how it was found. The screen decides
nothing: the time check is the engine's `normalize_time`.

How a question is answered:
    * ``install_dir``, ``runtime`` and ``releases`` show their value and a **Change…**
      button. Each id maps to an opener in ``ChoicesScreen.pickers``; the openers are
      `open_folder_picker`, `open_runtime_picker` and `open_release_picker` (each takes the
      question dict and calls ``set_answer`` when the person picks). A list of the question's
      options, `open_generic_select`, is the fallback when the release list can't be read.
    * ``updates_time`` is an `Input` that must read as a 24-hour ``HH:MM``; a bad time
      disables **Install** and says so.
    * Every other question (``claude_code``, ``claude_desktop``, the ``windows_claude_*``,
      ``updates``, ``path_entry``, ``mode`` and any id the screen has never seen) is an inline
      `Select`
      over the question's options, so a new engine question never breaks the screen.

**Install** dismisses the screen with `Answers`: ``{id: value}`` plus ``given``, the ids
the person changed and the ``windows_claude_*`` ones that were shown: nothing is connected in
Windows without an answer, and here pressing **Install** is one. Escape dismisses with None (back to
what I found). Engine text is untrusted and is shown through `one_line` as plain `Text`.
"""

from __future__ import annotations

import re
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
from installer.tui.install.pickers import FolderPicker, ReleasePicker, RuntimePicker
from installer.tui.lifetime import still_here
from installer.tui.widgets import CardView

TIME_QUESTION = "updates_time"
PICKER_QUESTIONS = ("install_dir", "runtime", "releases")
TIME_MESSAGE = "Use a time like 06:00 (24-hour)."
# The engine acts on these only when they were given.
ASKED_BY_INSTALL = "windows_claude_"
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


def clean_question(raw: dict) -> dict | None:
    """Make a plan question safe to render, whatever keys it lacks.

    Args:
        raw: A question dict from the plan.

    Returns:
        A dict with a text ``id``, ``prompt``, ``options`` (each with a text ``value``) and
        a text ``default``; or None when it has no usable id.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
        return None
    options = [
        {**o, "value": str(o.get("value", ""))}
        for o in (raw.get("options") or [])
        if isinstance(o, dict)
    ]
    default = raw.get("default")
    return {
        **raw,
        "options": options,
        "default": "" if default is None else str(default),
    }


def widget_ids(question_ids: list[str]) -> dict[str, str]:
    """Map question ids to strings that are valid, unique Textual widget id parts.

    Args:
        question_ids: The ids as the plan has them (they may hold spaces or dots).

    Returns:
        ``{question id: safe suffix}``.
    """
    taken: set[str] = set()
    found: dict[str, str] = {}
    for qid in question_ids:
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", qid)
        unique, n = safe, 1
        while unique in taken:
            n += 1
            unique = f"{safe}_{n}"
        taken.add(unique)
        found[qid] = unique
    return found


class SelectModal(ModalScreen["str | None"]):
    """A list of a question's options; dismisses with the value picked, or None on Escape."""

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, question: dict, current: str, card: dict | None = None) -> None:
        """Start with ``current`` highlighted.

        Args:
            question: The plan question.
            current: The answer now.
            card: An error card to show above the list (why a better picker wasn't used).
        """
        super().__init__()
        self.card = card
        self.question = question
        self.values = [str(o.get("value", "")) for o in question.get("options") or []]
        self.current = current

    def compose(self) -> ComposeResult:
        """The prompt and the options."""
        with Vertical(id="select-modal"):
            if self.card is not None:
                yield CardView(self.card)
            yield Static(
                one_line(self.question.get("prompt") or "", limit=120),
                classes="picker-title",
                markup=False,
            )
            options = self.question.get("options") or []
            yield OptionList(*(Option(Text(option_label(o))) for o in options))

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
    """One question: its prompt, the control, and what the plan says about the answer."""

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
        cleaned = (clean_question(q) for q in plan.get("questions") or [])
        self.questions: list[dict] = [q for q in cleaned if q is not None]
        self._wid = widget_ids([q["id"] for q in self.questions])
        self.answers: dict[str, str] = {q["id"]: q["default"] for q in self.questions}
        self.given: set[str] = set()
        self.pickers: dict[str, Callable[[dict], None]] = {
            "install_dir": self.open_folder_picker,
            "runtime": self.open_runtime_picker,
            "releases": self.open_release_picker,
        }
        self._time_ok = True
        self._reading_offered = False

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
                with Vertical(id="advanced-body"):
                    yield Static("Data folder: reading…", id="state-folder", markup=False)
        yield Static("", id="time-error", markup=False)
        with Horizontal(id="choices-buttons"):
            yield Button("Install", id="install", variant="primary")
        yield Footer()

    def _row(self, question: dict) -> ComposeResult:
        qid = question["id"]
        wid = self._wid[qid]
        current = self.answers[qid]
        with ChoiceRow(question):
            yield Static(
                one_line(question.get("prompt") or qid, limit=120),
                classes="choice-prompt",
                markup=False,
            )
            if qid == TIME_QUESTION:
                yield Input(value=current, id=f"answer-{wid}", classes="choice-control")
            elif qid in PICKER_QUESTIONS:
                with Horizontal(classes="choice-line"):
                    yield Static(
                        self._shown_value(question, current),
                        id=f"value-{wid}",
                        classes="choice-value",
                        markup=False,
                    )
                    yield Button("Change…", id=f"change-{wid}", classes="choice-control")
            else:
                values = [o["value"] for o in question["options"]]
                yield Select(
                    [(Text(option_label(o)), o["value"]) for o in question["options"]],
                    value=current if current in values else Select.NULL,
                    allow_blank=current not in values,
                    id=f"answer-{wid}",
                    classes="choice-control",
                )
            yield Static(
                self._reason(question, current),
                id=f"reason-{wid}",
                classes="choice-reason",
                markup=False,
            )

    @staticmethod
    def _reason(question: dict, value: str) -> str:
        """What the plan says about the chosen answer; nothing for one that is no option."""
        chosen = next((o for o in question["options"] if o["value"] == value), {})
        return one_line(chosen.get("reason") or "", limit=140)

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
        self.app.call_from_thread(self._state_folder_ready, text)

    def _state_folder_ready(self, text: str) -> None:
        if not still_here(self):
            return  # the person left before the read came back
        self.query_one("#state-folder", Static).update(Text(text))

    def _state_folder_failed(self, card: dict) -> None:
        if not still_here(self):
            return
        self.query_one("#state-folder").remove()
        self.query_one("#advanced-body").mount(CardView(card))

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
        question = next((q for q in self.questions if q["id"] == qid), None)
        if question is None:
            return
        for prefix, words in (("value", self._shown_value), ("reason", self._reason)):
            for shown in self.query(f"#{prefix}-{self._wid[qid]}").results(Static):
                shown.update(Text(words(question, value)))

    def on_select_changed(self, event: Select.Changed) -> None:
        """A Select row changed (the value it started with is not a change)."""
        event.stop()
        wid = (event.select.id or "").removeprefix("answer-")
        qid = next((q for q, w in self._wid.items() if w == wid), "")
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

    def open_generic_select(self, question: dict, card: dict | None = None) -> None:
        """Open a list of the question's options (the fallback when a real picker can't open).

        Args:
            question: The plan question.
            card: An error card to show with the list, saying why this fallback was used.
        """
        qid = question["id"]

        def picked(value: str | None) -> None:
            if value is not None:
                self.set_answer(qid, value)

        self.app.push_screen(SelectModal(question, self.answers[qid], card), picked)

    def _picked(self, qid: str):
        """A picker callback that records the answer unless the picker was left."""

        def picked(value: str | None) -> None:
            if value is not None and still_here(self):
                self.set_answer(qid, value)

        return picked

    def open_folder_picker(self, question: dict) -> None:
        """Open the folder picker on the current install folder.

        Args:
            question: The ``install_dir`` question.
        """
        qid = question["id"]
        self.app.push_screen(FolderPicker(self.bridge, self.answers[qid]), self._picked(qid))

    def open_runtime_picker(self, question: dict) -> None:
        """Open the container runtime picker over the question's options.

        Args:
            question: The ``runtime`` question.
        """
        qid = question["id"]
        picker = RuntimePicker(question["options"], current=self.answers[qid])
        self.app.push_screen(picker, self._picked(qid))

    def open_release_picker(self, question: dict) -> None:
        """Read the offered releases in a worker, then open the release picker.

        Args:
            question: The ``releases`` question.
        """
        if self._reading_offered:
            return  # a second press while the list is being read
        self._reading_offered = True
        self._read_offered(question)

    @work(thread=True, exclusive=True, group="choices-offered")
    def _read_offered(self, question: dict) -> None:
        """Read what is offered off the event loop; on failure pass its card on."""
        try:
            offered = self.bridge.offered_releases()
        except BridgeError as err:
            self.app.call_from_thread(self._push_release_picker, question, [], err.card)
            return
        self.app.call_from_thread(self._push_release_picker, question, offered, None)

    def _push_release_picker(self, question: dict, offered: list, card: dict | None) -> None:
        self._reading_offered = False
        if not still_here(self):
            return  # the person left before the list came back
        if not offered:
            self.open_generic_select(question, card)
            return
        qid = question["id"]
        picker = ReleasePicker(question["options"], offered)
        self.app.push_screen(picker, self._picked(qid))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Change… opens that question's picker; Install hands the answers back."""
        event.stop()
        button = event.button.id or ""
        if button == "install" and self._time_ok:
            shown = {qid for qid in self.answers if qid.startswith(ASKED_BY_INSTALL)}
            self.dismiss(Answers(self.answers, self.given | shown))
        elif button.startswith("change-"):
            wid = button.removeprefix("change-")
            question = next((q for q in self.questions if self._wid[q["id"]] == wid), None)
            if question is not None:
                qid = question["id"]
                self.pickers.get(qid, self.open_generic_select)(question)

    def action_back(self) -> None:
        """Escape goes back to what I found."""
        self.dismiss(None)
