"""Small widgets every screen shares: state words, meters, history squares, bar charts, cards.

Nothing here decides anything. The engine supplies the words and numbers; a widget only
lays them out. State is never colour alone: each widget prints a word or a distinct glyph,
and colours come from theme variables (``$success``, ``$warning``, ``$error``, ``$primary``)
in the widgets' CSS. All text from the engine is untrusted: it is cleaned with `one_line`
or `clean` and handed to Rich as plain `Text`, never parsed as markup.
"""

from __future__ import annotations

from collections.abc import Iterable

from rich.cells import cell_len
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widget import Widget
from textual.widgets import Collapsible, Footer, Static

from installer.tui.bridge import clean, copyable, one_line

STATE_WIDTH = 13  # len("NOT SUPPORTED"), the longest finding word.

# Every word the engine prints, mapped to its class. Unknown words fall back to "info".
STATE_CLASSES: dict[str, str] = {
    # findings
    "OK": "ok",
    "WARN": "warn",
    "MISSING": "bad",
    "NOT RUNNING": "bad",
    "NOT SUPPORTED": "bad",
    "REFUSE": "bad",
    # meters
    "HIGH": "warn",
    "FULL": "bad",
    # status values
    "running": "ok",
    "registered": "ok",
    "fresh": "ok",
    "applied": "ok",
    "done": "ok",
    "stale": "warn",
    "not wired": "warn",
    "held": "warn",
    "waiting": "warn",
    "pending": "warn",
    "down": "bad",
    "not registered": "bad",
    "failed": "bad",
    "overdue": "bad",
    "rejected": "info",
}
STATE_FALLBACK = "info"

METER_BAR = 8
HISTORY_MAX = 14
BAR_LABEL_LIMIT = 24


def state_class(word: str) -> str:
    """Return the CSS class for an engine state word.

    Args:
        word: A finding or status word, as the engine prints it.

    Returns:
        ``ok``, ``warn``, ``bad`` or ``info`` (for a word not in the table).
    """
    return STATE_CLASSES.get(word, STATE_FALLBACK)


def finding_class(ok: bool | None, word: str) -> str:
    """Return the CSS class for a finding's state word, by what the finding means.

    The word alone doesn't say: ``MISSING`` is trouble for something the install needs and
    says nothing bad about a first install that has no install yet.

    Args:
        ok: The finding's ``ok``: True when fine, False when it blocks or hurts, None when
            it is only a note.
        word: Its state word, as the engine prints it.

    Returns:
        ``ok``, ``bad``, ``warn`` for a note that is a warning, or ``note`` for the rest.
    """
    if ok is None:
        return "warn" if word == "WARN" else "note"
    return "ok" if ok else "bad"


class StateWord(Static):
    """An engine state word in a fixed 13-column field, coloured by its class."""

    DEFAULT_CSS = """
    StateWord { width: 13; height: 1; text-style: bold; }
    StateWord.ok { color: $success; }
    StateWord.warn { color: $warning; }
    StateWord.bad { color: $error; }
    StateWord.info { color: $primary; }
    StateWord.note { color: $text-muted; }
    """

    def __init__(self, word: str, *, tone: str | None = None, **kwargs) -> None:
        """Show ``word`` left-aligned in a 13-column field.

        Args:
            word: The engine's word, such as ``OK`` or ``NOT RUNNING``.
            tone: Its class, when the word alone doesn't say (see `finding_class`).
            **kwargs: Passed to `Static` (id, classes...).
        """
        shown = one_line(word, limit=STATE_WIDTH).ljust(STATE_WIDTH)
        super().__init__(Text(shown), markup=False, **kwargs)
        self.word = word
        self.add_class(tone or state_class(word))


def format_size(count: int) -> str:
    """Return a byte count as a short size such as ``1.9G`` or ``512M``.

    Args:
        count: Bytes.

    Returns:
        The size with one decimal when it isn't whole, in K, M, G or T.
    """
    value = float(count)
    for unit in ("B", "K", "M", "G"):
        if value < 1024:
            return f"{value:.1f}".rstrip("0").rstrip(".") + unit
        value /= 1024
    return f"{value:.1f}".rstrip("0").rstrip(".") + "T"


def meter_word(used: int | None, limit: int | None) -> str:
    """Return the meter's word: ``OK`` below 80%, ``HIGH`` from 80%, ``FULL`` from 95%.

    Args:
        used: How much is used, or None when unknown.
        limit: The limit, or None or 0 when there is none.

    Returns:
        The word, or ``—`` when the use or the limit is unknown.
    """
    if used is None or not limit:
        return "—"
    if used * 100 >= limit * 95:
        return "FULL"
    if used * 100 >= limit * 80:
        return "HIGH"
    return "OK"


def meter_text(label: str, used: int | None, limit: int | None) -> str:
    """Return a meter line such as ``memory ████░░░░ 1.9G/4G OK``.

    Args:
        label: What is measured.
        used: Bytes used, or None.
        limit: The limit in bytes, or None or 0 when there is none.

    Returns:
        The line. Without a limit there is no bar to draw, so it says how much is used and
        ``no limit``; an unknown use is ``—``.
    """
    name = one_line(label, limit=24)
    if used is None:
        return f"{name} —"
    if not limit:
        return f"{name} {format_size(used)}, no limit"
    word = meter_word(used, limit)
    filled = min(METER_BAR, round(used * METER_BAR / limit))
    bar = "█" * filled + "░" * (METER_BAR - filled)
    return f"{name} {bar} {format_size(used)}/{format_size(limit)} {word}"


class Meter(Static):
    """A labelled bar with the used/limit sizes and a word (OK, HIGH, FULL or —)."""

    DEFAULT_CSS = """
    Meter { height: 1; }
    Meter.ok { color: $success; }
    Meter.warn { color: $warning; }
    Meter.bad { color: $error; }
    Meter.info { color: $foreground; }
    """

    def __init__(self, label: str, used: int | None, limit: int | None, **kwargs) -> None:
        """Draw the meter.

        Args:
            label: What is measured.
            used: Bytes used, or None when unknown.
            limit: The limit in bytes, or None when there is none.
            **kwargs: Passed to `Static`.
        """
        self.text = meter_text(label, used, limit)
        super().__init__(Text(self.text), markup=False, **kwargs)
        self.add_class(state_class(meter_word(used, limit)))


def history_glyph(run: dict) -> str:
    """Return the glyph for one run: ``■`` ok, ``✕`` failed, ``◆`` paused for a person, ``□``
    stopped by one.

    Args:
        run: A history entry with ``ok`` and, optionally, ``waiting`` and ``stopped`` (missing
            reads False).

    Returns:
        One character.
    """
    if run.get("ok") is not True:
        return "□" if run.get("stopped") else "✕"
    return "◆" if run.get("waiting") else "■"


def history_text(runs: list[dict]) -> str:
    """Return the squares for ``runs`` (newest first), oldest on the left, at most 14.

    Args:
        runs: History entries, newest first, as `Bridge.history` returns them.

    Returns:
        The glyphs with the newest run last (on the right).
    """
    return "".join(history_glyph(run) for run in reversed(runs[:HISTORY_MAX]))


class HistorySquares(Static):
    """The last runs as glyphs, newest on the right; a glyph, never colour alone."""

    DEFAULT_CSS = "HistorySquares { height: 1; color: $primary; }"

    def __init__(self, runs: list[dict], **kwargs) -> None:
        """Draw the squares.

        Args:
            runs: History entries, newest first.
            **kwargs: Passed to `Static`.
        """
        self.text = history_text(runs)
        super().__init__(Text(self.text), markup=False, **kwargs)


def bar_chart_lines(rows: list[tuple[str, int]], *, width: int) -> list[str]:
    """Lay out ``rows`` as ``label  ████  1,234`` lines.

    Args:
        rows: ``(label, count)`` pairs.
        width: The most columns a bar may take (the largest count gets all of them).

    Returns:
        One line per row; labels padded to the widest, bars scaled to the largest count
        (a non-zero count always shows at least one block).
    """
    labels = [one_line(label, limit=BAR_LABEL_LIMIT) for label, _ in rows]
    pad = max((len(label) for label in labels), default=0)
    top = max((count for _, count in rows), default=0)
    lines = []
    for label, (_, count) in zip(labels, rows, strict=True):
        blocks = 0 if top <= 0 or count <= 0 else max(1, round(count * width / top))
        lines.append(f"{label.ljust(pad)}  {'█' * blocks}{' ' * (width - blocks)}  {count:,}")
    return lines


class BarChart(Static):
    """Horizontal bars with the counts printed beside them."""

    DEFAULT_CSS = "BarChart { height: auto; color: $primary; }"

    def __init__(self, rows: list[tuple[str, int]], *, width: int, **kwargs) -> None:
        """Draw the chart.

        Args:
            rows: ``(label, count)`` pairs.
            width: The longest bar's width in columns.
            **kwargs: Passed to `Static`.
        """
        self.lines = bar_chart_lines(rows, width=width)
        super().__init__(Text("\n".join(self.lines)), markup=False, **kwargs)


class CardView(Vertical):
    """An error card: code, summary, the fix, the command to run, and evidence under Details."""

    DEFAULT_CSS = """
    CardView { height: auto; border: round $error; padding: 0 1; }
    CardView .card-code { color: $error; text-style: bold; }
    CardView.warning { border: round $warning; }
    CardView.warning .card-code { color: $warning; }
    CardView .card-fix { color: $foreground; }
    CardView .card-command { color: $primary; }
    """

    def __init__(self, card: dict, **kwargs) -> None:
        """Keep the card to show.

        Args:
            card: A card dict: ``code``, ``summary``, ``fix``, ``fix_command`` and
                ``evidence`` (``command``, ``exit_code``, ``output_tail``), as
                `BridgeError.card` has them.
            **kwargs: Passed to `Vertical`.
        """
        super().__init__(**kwargs)
        self.card = card

    def compose(self) -> ComposeResult:
        """The code, summary, fix, command line and collapsed evidence."""
        card = self.card
        yield Static(clean(card.get("code") or ""), classes="card-code", markup=False)
        yield Static(clean(card.get("summary") or ""), classes="card-summary", markup=False)
        if card.get("fix"):
            yield Static(f"Fix: {clean(card['fix'])}", classes="card-fix", markup=False)
        command = copyable(card.get("fix_command"))
        if command:  # one the screen would change isn't the command any more
            yield Static(command, classes="card-command", markup=False)
        evidence = card.get("evidence")
        if evidence:
            lines = [
                f"Command: {clean(evidence.get('command') or '')}",
                f"Exit code: {clean(evidence.get('exit_code'))}",
                "Output:",
                *(clean(line) for line in str(evidence.get("output_tail") or "").splitlines()),
            ]
            with Collapsible(title="Details", collapsed=True):
                yield Static(Text("\n".join(lines)), classes="card-evidence", markup=False)


def warning_views(doc: dict) -> list[CardView]:
    """The cards of what a run warned of, though it counts as done.

    Args:
        doc: An ``update-result`` or ``install-result`` document; an older one has none.

    Returns:
        One view for each card in its ``warnings``.
    """
    found = doc.get("warnings")
    cards = [c for c in found if isinstance(c, dict)] if isinstance(found, list) else []
    return [CardView(card, classes="warning") for card in cards]


# The scoreboard's marks and words for each step state (`installer.engine.progress.STATES`);
# None is a step that hasn't started. The install's frames and the update panel share them.
STEP_MARKS: dict[str | None, tuple[str, str]] = {
    None: ("·", ""),
    "start": ("●", "rolling"),
    "done": ("╳", "strike"),
    "skipped": ("/", "spare"),
    "failed": ("✕", "gutter"),
    "waiting": ("◆", "your turn"),
}


class KeyBar(Footer):
    """The key bar, with whole hints only: one that doesn't fit is left out, never cut.

    A key without a hint works as before, and the palette's list of keys still names it. A bar
    that holds anything but single hints (grouped keys, or what a later Textual puts there)
    stays as Textual makes it.
    """

    def __init__(self, *, first_out: tuple[str, ...] = ()) -> None:
        """Say which hints go when there is no room.

        Args:
            first_out: The actions whose hints are left out first, in that order. After
                them the others go, the last one first.
        """
        super().__init__()
        self.first_out = first_out

    def compose(self) -> ComposeResult:
        """The hints of the keys that work now, as far as they fit."""
        hints = []
        for hint in super().compose():  # one by one: Textual puts each into the group it is in
            hints.append(hint)
            yield hint
        self._leave_out(hints)

    def on_resize(self) -> None:
        """Another width has room for other hints."""
        self._leave_out(self.children)

    def _leave_out(self, hints: Iterable[Widget]) -> None:
        """Show every hint of ``hints`` that has room and hide the others."""
        hints = list(hints)
        needs = ("key_display", "description", "action")
        if not all(isinstance(getattr(hint, name, None), str) for hint in hints for name in needs):
            return
        room, keys = self.size.width, []
        for hint in hints:
            # A space on each side of the key and one after its words. The palette's hint stands
            # at the right edge with a line before it instead of the first space: as wide.
            width = cell_len(hint.key_display) + cell_len(hint.description) + 3
            if hint.has_class("-command-palette"):
                room -= width
            else:
                keys.append((hint, width))
        order = {action: place for place, action in enumerate(self.first_out)}
        leaving = sorted(reversed(keys), key=lambda k: order.get(k[0].action, len(order)))
        needed = sum(width for _hint, width in keys) - 1  # the last space may go
        for hint, width in leaving:
            hint.display = needed <= room
            if not hint.display:
                needed -= width
