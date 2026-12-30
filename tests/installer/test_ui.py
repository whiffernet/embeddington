"""UI helper tests — Rich console writes to a buffer; input is injected."""

import io

import pytest
from rich.console import Console

from installer import errors, ui


def buffer_console():
    return Console(file=io.StringIO(), force_terminal=False, width=100)


def out(console):
    return console.file.getvalue()


def test_banner_prints_the_name_and_a_quote():
    # The figlet art alone contains no greppable literal name — show_banner also
    # prints a plain-text tagline line, and that is what this pins.
    console = buffer_console()
    ui.show_banner(console)
    text = out(console)
    assert "embeddington" in text.lower()
    assert any(q in text for q in ui.QUOTES)


def test_show_error_prints_code_fix_and_anchor():
    console = buffer_console()
    ui.show_error(console, errors.SetupError("EMB-21", "Daemon down.", "colima start"))
    text = out(console)
    assert "EMB-21" in text
    assert "colima start" in text
    assert "#emb-21" in text


# Longer than a terminal is wide, and with what Rich would read as markup and as an emoji.
_COMMAND = (
    "'/Users/you/code/[old] my :bug: clones/[bold]embeddington/.venv/bin/embeddington' "
    "approve company-certificate-e31366"
)


def _card(command, *, fix=None):
    err = errors.SetupError("EMB-36", "It [red]waits[/red].", fix or "Do it.", fix_command=command)
    console = Console(file=io.StringIO(), force_terminal=False, width=60)
    ui.show_error(console, err)
    return out(console).splitlines()


def test_a_cards_command_can_be_copied_whole():
    """In the box it is broken over rows, with the box's own border in between."""
    lines = _card(_COMMAND, fix=f"Run `{_COMMAND}` in your own terminal.")
    assert lines.count(_COMMAND) == 1
    assert lines.index(_COMMAND) > lines.index(next(row for row in lines if row[0] == "╰"))


def test_a_card_without_a_command_ends_with_its_box():
    assert _card(None)[-1].startswith("╰")


@pytest.mark.parametrize("odd", ["\n", "\t", "\x1b[2K", "\u202e", "\u200d"])
def test_a_command_the_screen_would_change_is_not_offered(odd):
    """What a person copied would be another command."""
    assert _card(f"embeddington propose x 'file=/a{odd}b'") == _card(None)


def test_a_card_shows_its_text_as_it_is():
    """An error can quote a folder's name, and `[...]` in one is not markup."""
    lines = _card(None, fix="Look in /srv/[old]/[/x]/:bug:.")
    shown = " ".join(row.strip("│ ") for row in lines)
    assert "It [red]waits[/red]." in shown and "Fix: Look in /srv/[old]/[/x]/:bug:." in shown


def test_confirm_default_no_on_enter():
    console = buffer_console()
    assert ui.confirm(console, "Delete?", input_fn=lambda: "") is False


def test_confirm_renders_the_choice_hint():
    # Rich parses a bare "[y/N]" as a markup tag and silently swallows it (verified
    # against rich 15) — the suffix must be escaped so the user actually sees it.
    console = buffer_console()
    ui.confirm(console, "Delete?", input_fn=lambda: "")
    assert "[y/N]" in out(console)


def test_confirm_yes_variants():
    console = buffer_console()
    for answer in ("y", "Y", "yes"):
        assert ui.confirm(console, "Go?", input_fn=lambda a=answer: a) is True


def test_confirm_assume_yes_never_reads_input():
    console = buffer_console()

    def explode():
        raise AssertionError("input read under assume_yes")

    assert ui.confirm(console, "Go?", assume_yes=True, default=True, input_fn=explode) is True


def test_typed_confirm_rejects_y_and_requires_the_word():
    console = buffer_console()
    assert ui.typed_confirm(console, "Really?", input_fn=lambda: "y") is False
    assert ui.typed_confirm(console, "Really?", input_fn=lambda: "delete") is True


def test_typed_confirm_has_no_assume_yes_bypass():
    import inspect

    assert "assume_yes" not in inspect.signature(ui.typed_confirm).parameters


def test_choose_returns_default_on_enter_and_key_on_input():
    console = buffer_console()
    options = [("o", "OrbStack"), ("c", "Colima"), ("n", "None")]
    assert ui.choose(console, "Runtime?", options, default_key="o", input_fn=lambda: "") == "o"
    assert ui.choose(console, "Runtime?", options, default_key="o", input_fn=lambda: "c") == "c"


def test_choose_reprompts_on_garbage():
    console = buffer_console()
    answers = iter(["zzz", "c"])
    got = ui.choose(
        console,
        "Runtime?",
        [("o", "O"), ("c", "C")],
        default_key="o",
        input_fn=lambda: next(answers),
    )
    assert got == "c"


def test_banner_is_silent_when_the_bootstrap_already_showed_it(monkeypatch):
    """install.sh prints the banner first so a piped install is not silent while the
    prereq checks run; the wizard it execs must not print it a second time."""
    monkeypatch.setenv("EMBEDDINGTON_BANNER_SHOWN", "1")
    con = Console(record=True, width=100)
    ui.show_banner(con)
    assert con.export_text().strip() == ""


def test_banner_prints_when_the_wizard_is_run_on_its_own(monkeypatch):
    monkeypatch.delenv("EMBEDDINGTON_BANNER_SHOWN", raising=False)
    con = Console(record=True, width=100)
    ui.show_banner(con)
    assert "embeddington" in con.export_text()
