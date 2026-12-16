"""Tests for the front-end chooser."""

import pytest

from installer.tui import choose_front_end


@pytest.mark.parametrize("stdin_tty,stdout_tty", [(False, True), (True, False), (False, False)])
def test_no_terminal_means_status(stdin_tty, stdout_tty):
    assert (
        choose_front_end(
            plain_flag=False,
            env={"TERM": "xterm-256color"},
            stdin_tty=stdin_tty,
            stdout_tty=stdout_tty,
            textual_ok=True,
        )
        == "status"
    )


@pytest.mark.parametrize(
    "env,flag,ok",
    [
        ({"TERM": "dumb"}, False, True),
        ({"TERM": ""}, False, True),
        ({}, False, True),
        ({"TERM": "xterm"}, True, True),
        ({"TERM": "xterm", "EMBEDDINGTON_PLAIN": "1"}, False, True),
        ({"TERM": "xterm"}, False, False),
    ],
)
def test_plain_cases(env, flag, ok):
    assert (
        choose_front_end(plain_flag=flag, env=env, stdin_tty=True, stdout_tty=True, textual_ok=ok)
        == "plain"
    )


def test_tui_when_everything_fits():
    assert (
        choose_front_end(
            plain_flag=False,
            env={"TERM": "xterm-256color"},
            stdin_tty=True,
            stdout_tty=True,
            textual_ok=True,
        )
        == "tui"
    )


def test_no_color_alone_still_gets_the_app():
    assert (
        choose_front_end(
            plain_flag=False,
            env={"TERM": "xterm", "NO_COLOR": "1"},
            stdin_tty=True,
            stdout_tty=True,
            textual_ok=True,
        )
        == "tui"
    )


def test_status_beats_plain_flag():
    assert (
        choose_front_end(
            plain_flag=True, env={}, stdin_tty=False, stdout_tty=False, textual_ok=False
        )
        == "status"
    )


def test_textual_available_is_bool():
    from installer.tui import textual_available

    assert isinstance(textual_available(), bool)


def test_textual_available_false_when_import_fails(monkeypatch):
    import sys

    from installer.tui import textual_available

    monkeypatch.setitem(sys.modules, "textual", None)
    assert textual_available() is False
