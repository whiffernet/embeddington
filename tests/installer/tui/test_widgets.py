"""The shared widgets: state words, meters, history squares, bar charts, error cards."""

from textual.app import App
from textual.widgets import Collapsible, Static

from installer.tui.bridge import make_card
from installer.tui.widgets import (
    STATE_CLASSES,
    BarChart,
    CardView,
    HistorySquares,
    Meter,
    StateWord,
    bar_chart_lines,
    finding_class,
    meter_text,
    meter_word,
    state_class,
)
from tests.installer.tui.conftest import run_app

ENGINE_WORDS = {
    "OK": "ok",
    "WARN": "warn",
    "MISSING": "bad",
    "NOT RUNNING": "bad",
    "NOT SUPPORTED": "bad",
    "HIGH": "warn",
    "FULL": "bad",
    "running": "ok",
    "down": "bad",
    "not registered": "bad",
}


def host(*widgets):
    class Host(App):
        def compose(self):
            yield from widgets

    return Host()


def test_state_word_classes():
    for word, cls in ENGINE_WORDS.items():
        assert state_class(word) == cls, word
    assert state_class("SOMETHING NEW") == "info"
    assert {"ok", "warn", "bad"} <= set(STATE_CLASSES.values())

    words = [StateWord(w) for w in ("OK", "NOT SUPPORTED", "mystery")]

    async def scenario(pilot):
        ok, bad, odd = words
        assert ok.has_class("ok") and bad.has_class("bad") and odd.has_class("info")
        assert all(w.size.width == 13 for w in words)

    run_app(host(*words), scenario)


def test_a_note_has_no_colour_of_its_own():
    """MISSING is red for what the install needs, and only a word for what it doesn't."""
    assert finding_class(True, "OK") == "ok"
    assert finding_class(False, "MISSING") == "bad"
    assert finding_class(False, "WARN") == "bad"
    assert finding_class(None, "WARN") == "warn"
    for word in ("MISSING", "NOT RUNNING", "NOT SUPPORTED"):
        assert finding_class(None, word) == "note"

    word = StateWord("MISSING", tone="note")

    async def scenario(pilot):
        assert word.has_class("note") and not word.has_class("bad")

    run_app(host(word), scenario)


def test_state_word_is_markup_safe():
    word = StateWord("[bold]x")

    async def scenario(pilot):
        assert word.has_class("info")

    run_app(host(word), scenario)


def test_meter_words_at_thresholds():
    g = 1024**3
    assert meter_word(79, 100) == "OK"
    assert meter_word(80, 100) == "HIGH"
    assert meter_word(94, 100) == "HIGH"
    assert meter_word(95, 100) == "FULL"
    assert meter_word(g, None) == "—"
    assert meter_word(None, g) == "—"
    assert meter_word(5, 0) == "—"
    line = meter_text("memory", int(1.9 * g), 4 * g)
    assert line.startswith("memory ████") and line.endswith("1.9G/4G OK")
    assert meter_text("disk", None, None) == "disk —"


def test_a_meter_with_no_limit_draws_no_bar():
    """An empty bar next to "no limit" would look like a reading of zero."""
    assert meter_text("memory", 200 * 1024**2, None) == "memory 200M, no limit"
    assert meter_text("memory", 200 * 1024**2, 0) == "memory 200M, no limit"
    assert meter_text("memory", None, 4 * 1024**3) == "memory —"


def test_meter_widget_carries_the_word_and_a_class():
    g = 1024**3
    meters = [Meter("a", g * 9 // 10, g), Meter("b", 1, g), Meter("c", None, None)]

    async def scenario(pilot):
        full, ok, unknown = meters
        assert "HIGH" in full.text and full.has_class("warn")
        assert ok.text.endswith("OK") and ok.has_class("ok")
        assert unknown.text.endswith("—") and unknown.has_class("info")

    run_app(host(*meters), scenario)


def test_history_glyphs_not_colour_only():
    runs = [
        {"ok": True, "code": None, "waiting": False},
        {"ok": False, "code": "EMB-41", "waiting": False},
        {"ok": True, "code": None, "waiting": True},
        {"ok": True, "code": None},  # no ``waiting`` key reads as False
    ]
    widget = HistorySquares(runs)
    # newest first in, newest on the right out
    assert widget.text == "■◆✕■"
    assert {"■", "✕", "◆"} <= set(widget.text)
    assert HistorySquares([{"ok": False, "waiting": True}]).text == "✕"
    assert HistorySquares([{"ok": False, "code": None, "stopped": True}]).text == "□"


def test_history_shows_only_the_last_fourteen_newest_right():
    runs = [{"ok": i != 0} for i in range(20)]  # index 0 is the newest, and it failed
    text = HistorySquares(runs).text
    assert len(text) == 14 and text.endswith("✕") and text.count("✕") == 1


def test_bar_chart_scales_and_escapes():
    lines = bar_chart_lines([("[bold]x", 1234567), ("other", 617283)], width=10)
    assert lines[0].startswith("[bold]x")
    assert "█" * 10 in lines[0] and lines[0].endswith("1,234,567")
    assert lines[1].count("█") == 5 and lines[1].startswith("other ")
    assert lines[0].index("█") == lines[1].index("█")  # labels padded to the widest
    assert len(bar_chart_lines([("tiny", 1), ("big", 1000)], width=10)[0].split("█")) == 2

    chart = BarChart([("[bold]x", 3)], width=6)

    async def scenario(pilot):
        assert "[bold]x" in str(chart.render())

    run_app(host(chart), scenario)


def test_bar_chart_cleans_and_caps_labels():
    lines = bar_chart_lines([("a\nb" + "z" * 40, 2)], width=4)
    assert "\n" not in lines[0] and "…" in lines[0]
    assert bar_chart_lines([], width=5) == []
    assert "█" not in bar_chart_lines([("zero", 0)], width=5)[0]


def test_card_view_shows_fix_command_and_collapsed_evidence():
    card = make_card(
        "EMB-41",
        "The [bold]download[/] failed.",
        "Check your connection.",
        fix_command="embeddington update",
        evidence=None,
    )
    card["evidence"] = {"command": "curl [x]", "exit_code": 22, "output_tail": "boom\n[/link]"}
    view = CardView(card)

    async def scenario(pilot):
        texts = [str(s.render()) for s in view.query(Static)]
        joined = "\n".join(texts)
        assert "EMB-41" in joined and "The [bold]download[/] failed." in joined
        assert "Fix: Check your connection." in joined and "embeddington update" in joined
        assert "curl [x]" in joined and "Exit code: 22" in joined and "[/link]" in joined
        details = view.query_one(Collapsible)
        assert details.collapsed and details.title == "Details"

    run_app(host(view), scenario)


def test_card_view_offers_no_command_it_would_change():
    card = {"code": "EMB-82", "summary": "Oops", "fix": "Try again"}
    broken = CardView({**card, "fix_command": "embeddington propose x 'file=/a\nb'"})
    whole = CardView({**card, "fix_command": "embeddington propose x 'file=/a  [b]'"})

    async def scenario(pilot):
        assert len(broken.query(".card-command")) == 0
        shown = whole.query_one(".card-command", Static)
        assert str(shown.render()) == "embeddington propose x 'file=/a  [b]'"

    run_app(host(broken, whole), scenario)


def test_card_view_without_fix_command_or_evidence():
    view = CardView({"code": "EMB-99", "summary": "Oops", "fix": "Try again", "fix_command": None})

    async def scenario(pilot):
        assert not view.query(Collapsible)
        assert len(view.query(".card-command")) == 0

    run_app(host(view), scenario)
