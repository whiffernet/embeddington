"""Tests for change levels and routing."""

import io

import pytest

from installer.engine.levels import Level, Route, actor, is_interactive, route


@pytest.mark.parametrize(
    "level,interactive,yes,override,expected",
    [
        (Level.JUST_DO_IT, False, True, False, Route.APPLY),
        (Level.PREVIEW_FIRST, True, False, False, Route.CONFIRM),
        (Level.PREVIEW_FIRST, True, True, False, Route.QUEUE),
        (Level.PREVIEW_FIRST, False, False, False, Route.QUEUE),
        (Level.TYPE_TO_CONFIRM, True, False, False, Route.TYPED),
        (Level.TYPE_TO_CONFIRM, False, True, False, Route.REFUSE),
        (Level.TYPE_TO_CONFIRM, False, True, True, Route.APPLY),
        (Level.TYPE_TO_CONFIRM, False, False, True, Route.REFUSE),
    ],
)
def test_route_table(level, interactive, yes, override, expected):
    assert route(level, interactive=interactive, assume_yes=yes, override=override) is expected


def test_level_values_are_the_spec_words():
    assert [lv.value for lv in Level] == ["just-do-it", "preview-first", "type-to-confirm"]


def test_actor_names_claude_code_from_its_shell_marker():
    assert actor({"CLAUDECODE": "1"}, interactive=True) == "Claude Code"
    assert actor({}, interactive=True) == "you"
    assert actor({}, interactive=False) == "an unattended run"


def test_actor_names_the_person_behind_a_run_the_app_started():
    # The app starts a run with no terminal; somebody pressed the button all the same.
    assert actor({"EMBEDDINGTON_ACTOR": "app"}, interactive=False) == "you"
    assert actor({"EMBEDDINGTON_ACTOR": "app", "CLAUDECODE": "1"}, interactive=False) == (
        "Claude Code"
    )
    assert actor({"EMBEDDINGTON_ACTOR": "cron"}, interactive=False) == "an unattended run"


class _Tty(io.StringIO):
    def isatty(self):
        return True


def test_is_interactive_needs_both_streams_to_be_terminals():
    assert is_interactive(_Tty(), _Tty()) is True
    assert is_interactive(_Tty(), io.StringIO()) is False
    assert is_interactive(io.StringIO(), _Tty()) is False
