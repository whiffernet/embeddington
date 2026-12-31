"""Saying what the installer waits for: live on a terminal, as lines everywhere else."""

import io

import pytest
from rich.console import Console

from installer import waiting as waiting_mod
from installer.waiting import REPEAT_SECONDS, Waiting, elapsed_text
from tests.installer.passing_time import PassingTime

SLOW = [
    "This takes longer than the estimate, as it does on a slower computer or connection.",
    "It is still working on it.",
]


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


# --- the phases of an add ---


def test_a_long_phase_says_every_half_minute_that_it_still_runs():
    time, lines = PassingTime(), []
    with time.phases(lines.append) as phases:
        phases.start("Restoring the graph...", "restoring the graph")
        time.passes(120)
    assert lines == [
        "Restoring the graph...",
        "Still restoring the graph: 30s so far.",
        "Still restoring the graph: 1m 00s so far.",
        "Still restoring the graph: 1m 30s so far.",
        "Still restoring the graph: 2m 00s so far.",
    ]


def test_a_phase_under_half_a_minute_says_its_line_only():
    time, lines = PassingTime(), []
    with time.phases(lines.append) as phases:
        phases.start("Unpacking...", "unpacking")
        time.passes(29)
    assert lines == ["Unpacking..."]


def test_the_next_phase_ends_the_repeats_of_the_one_before_and_starts_at_zero():
    time, lines = PassingTime(), []
    with time.phases(lines.append) as phases:
        phases.start("One...", "doing one")
        time.passes(50)
        phases.start("Two...", "doing two")
        time.passes(29)
        assert lines == ["One...", "Still doing one: 30s so far.", "Two..."]
        time.passes(1)
    assert lines[3:] == ["Still doing two: 30s so far."]


def test_a_phase_can_change_without_a_line_and_stop():
    time, lines = PassingTime(), []
    with time.phases(lines.append) as phases:
        phases.start("One...", "doing one")
        phases.now("finishing")
        time.passes(30)
        phases.now(None)
        time.passes(300)
    assert lines == ["One...", "Still finishing: 30s so far."]


def test_nothing_is_said_before_the_first_phase():
    time, lines = PassingTime(), []
    with time.phases(lines.append, estimate=1):
        time.passes(300)
    assert lines == []


@pytest.mark.parametrize("error", [None, ValueError("broken"), KeyboardInterrupt()])
@pytest.mark.parametrize("never_says_ended", [False, True])
def test_however_the_add_ends_its_repeats_end_and_the_thread_is_gone(error, never_says_ended):
    """Also when the thread's pause ran out at the moment the add ended."""
    time, lines = PassingTime(), []
    time.never_says_ended = never_says_ended

    def add():
        with time.phases(lines.append) as phases:
            phases.start("One...", "doing one")
            time.passes(45)
            time.now += 100
            if error is not None:
                raise error

    if error is None:
        add()
    else:
        with pytest.raises(type(error)) as raised:
            add()
        assert raised.value is error
    assert lines == ["One...", "Still doing one: 30s so far."]
    [thread] = time.threads
    assert thread.daemon and not thread.is_alive()


def test_a_phase_that_starts_as_the_thread_wakes_is_never_followed_by_the_old_one():
    time, lines = PassingTime(), []
    with time.phases(lines.append) as phases:
        phases.start("One...", "doing one")
        time.on_wake = lambda: phases.start("Two...", "doing two")
        time.passes(30)
        time.on_wake = lambda: None
    assert lines == ["One...", "Two..."]


def test_speaking_and_changing_the_phase_share_one_lock():
    time, held = PassingTime(), []
    with time.phases(lambda line: held.append((line, phases._lock.locked()))) as phases:
        phases.start("One...", "doing one")
        time.passes(30)
    assert held == [("One...", True), ("Still doing one: 30s so far.", True)]


@pytest.fixture
def tracebacks(monkeypatch):
    """What Python would print about a thread that ended with an exception."""
    printed = []
    monkeypatch.setattr(waiting_mod.threading, "excepthook", printed.append)
    return printed


def test_a_repeat_that_cant_be_said_makes_the_thread_quiet_and_the_next_start_raises(tracebacks):
    time, said, broken = PassingTime(), [], OSError("the log's disk is full")

    def say(line):
        said.append(line)
        if len(said) > 1:
            raise broken

    with pytest.raises(OSError) as raised:
        with time.phases(say) as phases:
            phases.start("One...", "doing one")
            time.passes_until_the_thread_ends()
            phases.start("Two...", "doing two")
    assert raised.value is broken
    assert said == ["One...", "Still doing one: 30s so far.", "Two..."]
    assert tracebacks == []


def test_a_repeat_that_failed_once_does_not_change_how_the_add_ends():
    time, lines = PassingTime(), []

    def say(line):
        if line.startswith("Still"):
            raise RuntimeError("the app is closing")
        lines.append(line)

    with time.phases(say) as phases:
        phases.start("One...", "doing one")
        time.passes_until_the_thread_ends()
        phases.start("Two...", "doing two")
    assert lines == ["One...", "Two..."]


def test_a_console_that_ends_the_program_in_the_thread_ends_it_at_the_next_start():
    """On a closed pipe Rich mutes the console and raises SystemExit. In a thread that would
    be lost, and the add would go on where today it stops at its next line."""
    time, closed = PassingTime(), SystemExit(1)

    def say(line):
        if line.startswith("Still"):
            raise closed

    with pytest.raises(SystemExit) as raised:
        with time.phases(say) as phases:
            phases.start("One...", "doing one")
            time.passes_until_the_thread_ends()
            phases.start("Two...", "doing two")
    assert raised.value is closed


@pytest.mark.parametrize("go_on", [lambda p: p.begin(estimate=5), lambda p: p.check()])
def test_a_kept_exit_is_raised_before_anything_else_begins(go_on):
    time, closed, reached = PassingTime(), SystemExit(1), []

    def say(line):
        if line.startswith("Still"):
            raise closed

    with pytest.raises(SystemExit) as raised:
        with time.phases(say) as phases:
            go_on(phases)  # nothing is kept yet
            phases.start("One...", "doing one")
            time.passes_until_the_thread_ends()
            go_on(phases)
            reached.append(True)
    assert raised.value is closed and reached == []


def test_the_exit_is_kept_before_the_lock_is_free_and_looked_at_only_under_it():
    """The work may be waiting for the lock when the repeat fails: it must find the exit then."""
    time, closed, seen = PassingTime(), SystemExit(1), []

    def say(line):
        if line.startswith("Still"):
            raise closed

    class Watched:
        def __init__(self, lock):
            self.lock = lock

        def __enter__(self):
            self.lock.acquire()

        def __exit__(self, *exc):
            seen.append(phases._exit)
            self.lock.release()

    phases = time.phases(say)
    phases._lock = Watched(phases._lock)
    with phases:
        phases.start("One...", "doing one")
        seen.clear()
        time.passes_until_the_thread_ends()
        assert seen == [closed]
        seen.clear()
        with pytest.raises(SystemExit):
            phases.check()
        assert seen == [closed]


def test_two_adds_in_a_row_each_start_at_zero():
    time, lines = PassingTime(), []
    for name in ("a", "b"):
        with time.phases(lines.append, estimate=20) as phases:
            phases.start(f"Adding {name}...", f"adding {name}")
            time.passes(45)
    assert lines == [
        "Adding a...",
        "Still adding a: 30s so far.",
        "Adding b...",
        "Still adding b: 30s so far.",
    ]


def test_begin_starts_another_add_at_zero_with_its_own_estimate():
    time, lines = PassingTime(), []
    with time.phases(lines.append, estimate=70) as phases:
        phases.start("a...", "adding a")
        time.passes(150)
        phases.begin(estimate=80)
        time.passes(60)  # what is between two adds is no phase of the first
        phases.begin(estimate=80)
        phases.start("b...", "adding b")
        time.passes(180)
    second = lines.index("b...")
    assert lines[second - 3 : second] == ["Still adding a: 2m 30s so far.", *SLOW]
    assert lines[second + 1] == "Still adding b: 30s so far."
    assert lines[-3:] == ["Still adding b: 3m 00s so far.", *SLOW]
    assert lines.count(SLOW[0]) == 2


def test_past_twice_the_estimate_it_says_once_that_this_computer_is_slower():
    """The estimate is the whole add's, so the phases before count too."""
    time, lines = PassingTime(), []
    with time.phases(lines.append, estimate=100) as phases:
        phases.start("One...", "doing one")
        time.passes(50)
        phases.start("Two...", "doing two")
        time.passes(150)
        assert SLOW[0] not in lines  # 200 s is twice the estimate, not more
        time.passes(30)
        assert lines[-3:] == ["Still doing two: 3m 00s so far.", *SLOW]
        phases.start("Three...", "doing three")
        time.passes(600)
    assert [lines.count(line) for line in SLOW] == [1, 1]


def test_a_small_add_is_not_called_slow_within_two_minutes():
    """Its estimate is a few seconds, but what was announced is "under a minute"."""
    time, lines = PassingTime(), []
    with time.phases(lines.append, estimate=5) as phases:
        phases.start("One...", "doing one")
        time.passes(120)
        assert SLOW[0] not in lines
        time.passes(30)
    assert lines[-3:] == ["Still doing one: 2m 30s so far.", *SLOW]


def test_without_an_estimate_it_never_compares():
    time, lines = PassingTime(), []
    with time.phases(lines.append) as phases:
        phases.start("One...", "doing one")
        time.passes(3600)
    assert SLOW[0] not in lines and lines[-1] == "Still doing one: 1h 00m so far."


def test_a_computer_that_starts_no_thread_still_adds(monkeypatch):
    def no_thread(_self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(waiting_mod.threading.Thread, "start", no_thread)
    lines = []
    with waiting_mod.Phases(lines.append) as phases:
        phases.start("One...", "doing one")
    assert lines == ["One..."]


def test_with_the_real_clock_a_fast_add_ends_at_once():
    lines = []
    with waiting_mod.Phases(lines.append) as phases:
        phases.start("One...", "doing one")
        thread = phases._thread
    assert lines == ["One..."] and not thread.is_alive()
