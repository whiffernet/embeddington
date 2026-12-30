"""The three pickers the review screen's **Change…** buttons open.

* `FolderPicker`: a typed path and a folder tree. Every pause in typing (300 ms) asks the
  engine (`bridge.check_dir`) about the path in a worker and lists its checks, each with
  its level word. A ``refuse`` disables **Use this folder**; a ``warn`` relabels it **Use
  it anyway**. A check that carries a suggested folder adds a **Use <folder>** button, which
  types that folder, so it gets its own checks.
* `RuntimePicker`: one row per plan option (label, ``(Recommended)`` on the first, reason,
  evidence) and a last **Other…** row that takes a Docker context name or a socket path.
  The text goes back unchanged; the engine validates it when the install applies.
* `ReleasePicker`: **All releases** (the default) or **Pick…**, a checklist with each
  release's status words, frozen date and download size and a running total. The last
  ticked release cannot be unticked. It answers ``all`` or the names joined by commas, the
  plan's own format. What isn't picked has an empty box or circle: Textual draws the same
  mark both ways and only dims it.

All text from the engine or the disk is untrusted: it is shown as plain `Text` through
`one_line`, never as markup.
"""

from __future__ import annotations

from pathlib import Path

from rich.cells import cell_len
from rich.segment import Segment
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.strip import Strip
from textual.timer import Timer
from textual.widgets import (
    Button,
    DirectoryTree,
    Input,
    OptionList,
    RadioButton,
    RadioSet,
    SelectionList,
    Static,
)
from textual.widgets.option_list import Option, OptionDoesNotExist

from installer.tui.bridge import BridgeError, human_size, one_line, status_words
from installer.tui.lifetime import still_here
from installer.tui.widgets import CardView, StateWord

DEBOUNCE_SECONDS = 0.3
CANT_READ = "(can't read)"
KEEP_ONE = "Keep at least one release."
ADD_LATER = "To add one later: embeddington releases add NAME"
USE_LABEL = "Use this folder"
USE_ANYWAY_LABEL = "Use it anyway"
_LEVEL_WORDS = {"ok": "OK", "warn": "WARN", "refuse": "REFUSE"}
_LINE_LIMIT = 100
SUGGESTION_CELLS = 31  # what the button row has left in a window 80 columns wide


def _suggestion_label(folder: str) -> Text:
    """``Use <folder>`` as plain text, losing the start of a folder too long for the button."""
    shown = one_line(folder, limit=max(len(folder), 1))
    room = SUGGESTION_CELLS - len("Use ")
    if cell_len(shown) > room:
        while cell_len(f"…{shown}") > room:
            shown = shown[1:]
        shown = f"…{shown}"
    return Text(f"Use {shown}")


class SafeDirectoryTree(DirectoryTree):
    """A folder tree that lists directories only and never raises on an unreadable one.

    A folder that can't be listed gets one child, ``(can't read)``, which can't be opened
    or picked.
    """

    def filter_paths(self, paths):
        """Keep directories, and the ``(can't read)`` placeholder.

        Args:
            paths: Entries of one folder.

        Returns:
            The directories among them.
        """
        return [p for p in paths if self._safe_is_dir(p) or self.is_placeholder(p)]

    @staticmethod
    def is_placeholder(path: Path) -> bool:
        """Whether ``path`` is the ``(can't read)`` placeholder (it names nothing real)."""
        if path.name != CANT_READ:
            return False
        try:
            return not path.exists()
        except OSError:  # inside a folder we can't enter, so it can't be real
            return True

    def _directory_content(self, location: Path, worker):
        """List a folder; an unreadable one yields only the placeholder."""
        try:
            entries = list(location.iterdir())
        except OSError:
            yield location / CANT_READ
            return
        for entry in entries:
            if worker.is_cancelled:
                break
            yield entry


class FolderPicker(ModalScreen["str | None"]):
    """Pick the install folder: type it or choose it; the engine says whether it will do.

    Dismisses with the path as typed, or None on Escape.
    """

    BINDINGS = [Binding("escape", "close", "Close")]
    DEBOUNCE = DEBOUNCE_SECONDS

    def __init__(self, bridge, start: str, root: str | Path | None = None) -> None:
        """Start with ``start`` typed in.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            start: The folder now chosen, as the plan has it.
            root: The folder the tree starts from (the home folder when None).
        """
        super().__init__()
        self.bridge = bridge
        self.start = start
        self.tree_root = Path(root) if root is not None else Path.home()
        self._debounce: Timer | None = None
        self._seen = start
        self._warned = False
        self._suggestion: str | None = None

    def compose(self) -> ComposeResult:
        """The typed path, the tree, the checks and the buttons."""
        with Vertical(id="folder-picker", classes="picker-box"):
            yield Static("Where should embeddington live?", classes="picker-title", markup=False)
            yield Input(value=self.start, id="folder-input", select_on_focus=False)
            yield SafeDirectoryTree(self.tree_root, id="folder-tree")
            yield Vertical(id="folder-checks")
            with Horizontal(classes="picker-buttons"):
                yield Button(USE_LABEL, id="use-folder", variant="primary", disabled=True)
                yield Button("Cancel", id="cancel-folder")
                # Last, so that no button moves under the pointer when a click hides it.
                offer = Button("", id="use-suggestion")
                offer.display = False
                yield offer

    def on_mount(self) -> None:
        """Check the starting folder at once, and give the typing field the keyboard."""
        self.query_one(Input).focus()
        self._start_check()

    # ---- debounced check ----------------------------------------------------------

    def on_input_changed(self, event: Input.Changed) -> None:
        """Typing restarts the 300 ms wait; the button stays off until the answer is in."""
        event.stop()
        if event.value == self._seen:
            return
        self._seen = event.value
        self.query_one("#use-folder", Button).disabled = True
        self._offer(None)
        if self._debounce is not None:
            self._debounce.stop()
        self._debounce = self.set_timer(self.DEBOUNCE, self._start_check)

    def _start_check(self) -> None:
        """Ask the engine about the path now typed (timer and mount callback; sync)."""
        if not still_here(self):
            return
        self._check(self.query_one(Input).value)

    @work(thread=True, exclusive=True, group="folder-check")
    def _check(self, path: str) -> None:
        """Run `bridge.check_dir` off the event loop and hand the answer back."""
        try:
            checks = self.bridge.check_dir(path)
        except BridgeError as err:
            self.app.call_from_thread(self._show_card, path, err.card)
            return
        self.app.call_from_thread(self._show_checks, path, checks)

    def _current(self, path: str) -> bool:
        """Whether an answer for ``path`` is still the one wanted."""
        return still_here(self) and self.query_one(Input).value == path

    def _show_card(self, path: str, card: dict) -> None:
        if not self._current(path):
            return
        box = self.query_one("#folder-checks")
        box.remove_children()
        box.mount(CardView(card))
        self.query_one("#use-folder", Button).disabled = True
        self._offer(None)

    def _show_checks(self, path: str, checks: list) -> None:
        if not self._current(path):
            return  # the text moved on, or the person left
        box = self.query_one("#folder-checks")
        box.remove_children()
        rows = []
        for check in checks:
            word = _LEVEL_WORDS.get(check.level, one_line(check.level, limit=13).upper())
            rows.append(
                Horizontal(
                    StateWord(word),
                    Static(Text(one_line(check.message, limit=_LINE_LIMIT)), markup=False),
                    classes="check-row",
                )
            )
        if rows:
            box.mount_all(rows)
        levels = {c.level for c in checks}
        use = self.query_one("#use-folder", Button)
        use.disabled = "refuse" in levels or not path.strip()
        use.label = USE_ANYWAY_LABEL if "warn" in levels else USE_LABEL
        suggestions = (c.suggestion for c in checks if c.suggestion and path.strip())
        self._offer(next(suggestions, None))

    def _offer(self, folder: str | None) -> None:
        """Show the button for the suggested ``folder``; hide it when there is none."""
        self._suggestion = folder
        offer = self.query_one("#use-suggestion", Button)
        if folder:
            offer.label = _suggestion_label(folder)
        offer.display = bool(folder)

    # ---- choosing -----------------------------------------------------------------

    def on_directory_tree_directory_selected(self, event: DirectoryTree.DirectorySelected) -> None:
        """Choosing a folder in the tree types its path (which then gets checked)."""
        event.stop()
        if SafeDirectoryTree.is_placeholder(event.path):
            return
        self.query_one(Input).value = str(event.path)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Use hands back the typed path; the suggestion is typed for you; Cancel closes."""
        event.stop()
        if event.button.id == "use-folder" and not event.button.disabled:
            self.dismiss(self.query_one(Input).value)
        elif event.button.id == "use-suggestion" and self._suggestion:
            field = self.query_one(Input)
            field.focus()  # the button is about to go
            field.value = self._suggestion
            field.cursor_position = len(field.value)
        elif event.button.id == "cancel-folder":
            self.dismiss(None)

    def action_close(self) -> None:
        """Escape changes nothing."""
        self.dismiss(None)


def _evidence_line(evidence) -> str:
    """The option's evidence as ``key: value, key: value`` ('' when it has none)."""
    if not isinstance(evidence, dict):
        return ""
    parts = [f"{one_line(k, limit=30)}: {one_line(v, limit=40)}" for k, v in evidence.items()]
    return ", ".join(parts)


class RuntimePicker(ModalScreen["str | None"]):
    """Pick the container runtime: the plan's options, then **Other…**.

    Dismisses with the option's value, the text typed for Other… (unchanged), or None.
    """

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, options: list[dict], current: str | None = None) -> None:
        """Keep the options.

        Args:
            options: The ``runtime`` question's options, the recommended one first.
            current: The answer now, to start on its row.
        """
        super().__init__()
        self.options = [o for o in options or [] if isinstance(o, dict)]
        self.current = current

    def compose(self) -> ComposeResult:
        """One row per option, the Other… row, and the hidden text field for it."""
        with Vertical(id="runtime-picker", classes="picker-box"):
            yield Static(
                "Which container runtime should run the stack?",
                classes="picker-title",
                markup=False,
            )
            yield OptionList(*self._rows(), id="runtime-options")
            yield Input(
                placeholder="A Docker context name or a socket path",
                id="other-input",
            )

    def _rows(self) -> list[Option]:
        rows = []
        for n, option in enumerate(self.options):
            label = one_line(option.get("label") or option.get("value") or "", limit=70)
            head = Text(label, style="bold")
            if n == 0:
                head.append(" (Recommended)")
            body = Text()
            for line in (
                one_line(option.get("reason") or "", limit=120),
                _evidence_line(option.get("evidence")),
            ):
                if line:
                    body.append("\n  " + line, style="dim")
            rows.append(Option(Text.assemble(head, body)))
        rows.append(
            Option(Text.assemble(("Other…", "bold"), "\n  a Docker context name or socket path"))
        )
        return rows

    def on_mount(self) -> None:
        """Hide the text field, start on the current answer, give the list the keyboard."""
        self.query_one("#other-input").display = False
        options = self.query_one(OptionList)
        values = [str(o.get("value", "")) for o in self.options]
        if self.current in values:
            options.highlighted = values.index(self.current)
        options.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """A runtime row answers; Other… opens the text field."""
        event.stop()
        if event.option_index < len(self.options):
            self.dismiss(str(self.options[event.option_index].get("value", "")))
            return
        other = self.query_one("#other-input", Input)
        other.display = True
        other.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter in the Other… field answers with what was typed, unchanged."""
        event.stop()
        if event.value:
            self.dismiss(event.value)

    def action_close(self) -> None:
        """Escape changes nothing."""
        self.dismiss(None)


class TickList(SelectionList[str]):
    """A checklist whose unticked boxes are empty."""

    def render_line(self, y: int) -> Strip:
        """Draw one line, without the X when its option isn't ticked.

        Args:
            y: The line, from the top of what is shown.

        Returns:
            The line.
        """
        strip = super().render_line(y)
        try:
            option = self.get_option_at_index(self.scroll_offset.y + y)
        except OptionDoesNotExist:
            return strip
        box = list(strip)[:3]
        if option.value in self.selected or "".join(s.text for s in box) != "▐X▌":
            return strip
        left, mark, right = box
        return Strip([left, Segment(" ", mark.style), right, *list(strip)[3:]])


class Choice(RadioButton):
    """A radio button whose circle is empty while it isn't chosen."""

    @property
    def BUTTON_INNER(self) -> str:
        """The mark inside the button, which Textual reads each time it draws it."""
        return "●" if self.value else "○"


def _count_words(n: int) -> str:
    return f"{n} release" if n == 1 else f"{n} releases"


class ReleasePicker(ModalScreen["str | None"]):
    """Pick the releases: all (the default) or a ticked subset.

    Dismisses with ``all``, the ticked names joined by commas, or None on Escape.
    """

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, options: list[dict], offered: list) -> None:
        """Keep what is offered.

        Args:
            options: The ``releases`` question's options (the ``all`` one's words are shown).
            offered: The `Offered` releases, in index order.
        """
        super().__init__()
        self.options = [o for o in options or [] if isinstance(o, dict)]
        self.offered = list(offered or [])
        self._bytes = {o.name: o.baseline_size_bytes for o in self.offered}
        self._ticked: set[str] = {o.name for o in self.offered}

    def compose(self) -> ComposeResult:
        """The two choices, the checklist, the running total and the buttons."""
        all_option = next((o for o in self.options if o.get("value") == "all"), {})
        with Vertical(id="release-picker", classes="picker-box"):
            yield Static(
                "Which ServiceNow releases should this install hold?",
                classes="picker-title",
                markup=False,
            )
            with RadioSet(id="release-mode"):
                yield Choice("All releases", value=True, id="all-releases")
                yield Choice("Pick…", id="pick-releases")
            yield Static(
                Text(one_line(all_option.get("label") or "", limit=_LINE_LIMIT)),
                id="release-all-words",
                markup=False,
            )
            yield TickList(*self._items(), id="release-checklist")
            yield Static("", id="release-total", markup=False)
            yield Static(ADD_LATER, id="release-later", markup=False)
            yield Static("", id="release-note", markup=False)
            with Horizontal(classes="picker-buttons"):
                yield Button("Use this", id="use-releases", variant="primary")
                yield Button("Cancel", id="cancel-releases")

    def _items(self) -> list[tuple[Text, str, bool]]:
        items = []
        for o in self.offered:
            words = (
                f"{one_line(o.label or o.name, limit=30)}  {one_line(status_words(o), limit=30)}"
                f"  {human_size(o.baseline_size_bytes)}"
            )
            items.append((Text(words), o.name, True))
        return items

    def on_mount(self) -> None:
        """Start on All releases: the checklist waits until Pick… is chosen."""
        self.query_one(SelectionList).display = False
        self.query_one("#release-total").display = False
        self.query_one("#release-later").display = False
        self.query_one("#release-mode").focus()

    @property
    def picking(self) -> bool:
        """Whether Pick… (not All releases) is chosen."""
        return bool(self.query_one("#pick-releases", RadioButton).value)

    def on_radio_set_changed(self, event: RadioSet.Changed) -> None:
        """Show the checklist and total for Pick…, the all-releases words otherwise."""
        event.stop()
        picking = self.picking
        self.query_one(SelectionList).display = picking
        self.query_one("#release-total").display = picking
        self.query_one("#release-later").display = picking
        self.query_one("#release-all-words").display = not picking
        if picking:
            self._refresh_total()

    def on_selection_list_selected_changed(self, event: SelectionList.SelectedChanged) -> None:
        """Track the ticks; refuse to leave none."""
        event.stop()
        now = {str(v) for v in event.selection_list.selected}
        if now == self._ticked:
            return  # our own put-back arriving, or nothing new
        if not now:
            (last,) = self._ticked
            self.query_one("#release-note", Static).update(KEEP_ONE)
            event.selection_list.select(last)
            return
        self._ticked = now
        self.query_one("#release-note", Static).update("")
        self._refresh_total()

    def _refresh_total(self) -> None:
        total = sum(self._bytes.get(n, 0) for n in self._ticked)
        self.query_one("#release-total", Static).update(
            f"Picked: {_count_words(len(self._ticked))} · {human_size(total)} to download"
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Use answers; Cancel closes."""
        event.stop()
        if event.button.id == "use-releases":
            if not self.picking:
                self.dismiss("all")
            else:
                names = [o.name for o in self.offered if o.name in self._ticked]
                if names:
                    self.dismiss(",".join(names))
        elif event.button.id == "cancel-releases":
            self.dismiss(None)

    def action_close(self) -> None:
        """Escape changes nothing."""
        self.dismiss(None)
