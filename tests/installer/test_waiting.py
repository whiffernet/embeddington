"""Saying what the installer waits for: live on a terminal, as lines everywhere else."""

import io

import pytest
from rich.console import Console

from installer.waiting import REPEAT_SECONDS, Waiting, elapsed_text


def console(terminal):
    return Console(file=io.StringIO(), force_terminal=terminal, width=100)


def said(con):
    return [line for line in con.file.getvalue().splitlines() if line.strip()]


def test_a_log_gets_the_first_line_once_and_then_the_time():
    con = console(False)
    with Waiting(con, "Waiting for the tea.", "the tea") as waiting:
        assert said(con) == []  # it may be ready already: nothing to say yet
        for seconds in range(0, 2 * REPEAT_SECONDS + 1, 5):
            waiting.tick(seconds)
    assert said(con) == [
        "Waiting for the tea.",
        "Still waiting for the tea: 30s so far.",
        "Still waiting for the tea: 1m 00s so far.",
    ]


def test_a_log_line_is_never_cut_in_two():
    """Through a pipe Rich takes the width for 80; a log's reader does its own wrapping."""
    con = Console(file=io.StringIO(), force_terminal=False, width=20)
    with Waiting(con, "Waiting for the tea to be ready.", "the tea") as waiting:
        waiting.tick(0)
    assert said(con) == ["Waiting for the tea to be ready."]


def test_slow_checks_do_not_make_it_catch_up():
    con = console(False)
    with Waiting(con, "Waiting for the tea.", "the tea") as waiting:
        for seconds in (0, 95, 100, 126):
            waiting.tick(seconds)
    assert said(con)[1:] == [
        "Still waiting for the tea: 1m 35s so far.",
        "Still waiting for the tea: 2m 06s so far.",
    ]


def test_a_terminal_gets_the_live_line_and_no_log():
    con = console(True)
    with Waiting(con, "Waiting for the tea.", "the tea") as waiting:
        waiting.tick(0)
        waiting.tick(95)
        assert waiting.live == "Waiting for the tea. 1m 35s"
    assert "Still waiting" not in con.file.getvalue()


def test_words_with_brackets_are_not_markup():
    con = console(False)
    with Waiting(con, "Waiting for [bold]x[/].", "[red]y") as waiting:
        waiting.tick(0)
        waiting.tick(30)
    assert said(con) == ["Waiting for [bold]x[/].", "Still waiting for [red]y: 30s so far."]


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0s"), (59.9, "59s"), (60, "1m 00s"), (190, "3m 10s"), (3720, "1h 02m"), (-1, "0s")],
)
def test_elapsed_text(seconds, text):
    assert elapsed_text(seconds) == text
