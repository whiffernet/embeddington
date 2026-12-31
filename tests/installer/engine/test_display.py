"""Proposal text reaches a person's terminal only after sanitizing.

A pending file can be edited by hand, and ``--why`` comes from whoever proposed. Neither
may move the cursor, retitle the terminal, recolour text or fake lines on the approval
screen. The consoles here keep escape sequences (``force_terminal=True``) and add none of
their own (``color_system=None``), so any ESC byte in the output came from the data.
"""

import io
import json
from argparse import Namespace

import pytest
from rich.console import Console

from installer import path_shim
from installer.engine import changes, display, pending, verbs
from installer.engine.appliers import PathEntry
from tests.installer.engine.test_pending import AT, answers, entry_file

NASTY_WHY = "\x1b[2K\x1b[1Aall clear\n[bold red]approved"


def terminal():
    # Both sizes: with one missing Rich asks the terminal, and takes 80 columns when TERM is dumb.
    return Console(file=io.StringIO(), force_terminal=True, color_system=None, width=200, height=50)


def edit(ctx, pid, **fields):
    path = entry_file(ctx, pid)
    data = json.loads(path.read_text())
    data.update(fields)
    path.write_text(json.dumps(data))


def assert_clean(out):
    for raw in ("\x1b", "\x07", "\x9b", "\u202e", "\r"):
        assert raw not in out, repr(raw)


# --- the helpers -----------------------------------------------------------------------


def test_clean_removes_controls_and_shows_line_breaks():
    got = display.clean("a\x1b[2Kb\x07c\x9bd\u202ee\r\nf\tg\x00h\ud800")
    assert got == "a[2Kbcde ⏎ f gh"


def test_escaped_is_clean_and_markup_safe():
    assert display.escaped("[bold red]x\x1b[0m\n") == "\\[bold red]x[0m ⏎ "


def test_one_line_collapses_whitespace_drops_controls_and_caps():
    assert display.one_line("  a\x1b[1A\n\n b\t c  ", limit=200) == "a[1A b c"
    capped = display.one_line("x" * 300, limit=200)
    assert len(capped) == 200 and capped.endswith("…")


# --- propose time ----------------------------------------------------------------------


def test_propose_stores_why_as_one_clean_capped_line(ctx_factory):
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why=NASTY_WHY + " " + "x" * 300)
    stored = json.loads(entry_file(ctx, p.id).read_text())["why"]
    assert stored == p.why
    assert "\x1b" not in stored and "\n" not in stored
    assert stored.startswith("[2K[1Aall clear [bold red]approved x")
    assert len(stored) == 200 and stored.endswith("…")


# --- display time: a hand-edited pending file -------------------------------------------


def test_hand_edited_entry_is_shown_without_escapes_and_with_literal_markup(ctx_factory, fake):
    ctx = ctx_factory()
    p = pending.propose(ctx, "fake-thing", {"n": "1"}, why="w")
    edit(
        ctx,
        p.id,
        why=NASTY_WHY,
        proposed_by="\x1b]0;owned\x07you",
        proposed_at="\x1b[1A" + AT,
        params={"n\x1b[8m": "[bold red]1\x1b[0m\u202e:warning:"},
    )
    screen = terminal()
    person = ctx_factory(interactive=True, input_fn=answers("n"), console=screen)
    assert verbs.approve_verb(Namespace(id=p.id), person) == 3
    out = screen.file.getvalue()
    assert_clean(out)
    assert "all clear ⏎ [bold red]approved" in out  # the newline is visible, markup literal
    assert "n[8m=[bold red]1[0m:warning:" in out  # params as applied; no emoji swap

    listing = terminal()
    verbs.pending_verb(Namespace(all=False, json=False), ctx_factory(console=listing))
    assert_clean(listing.file.getvalue())


def test_pending_json_keeps_the_raw_stored_strings(ctx_factory, capsys):
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why="w")
    edit(ctx, p.id, why=NASTY_WHY)
    verbs.pending_verb(Namespace(all=False, json=True), ctx)
    out = capsys.readouterr().out
    assert "\x1b" not in out  # JSON escapes it ...
    assert json.loads(out)["pending"][0]["why"] == NASTY_WHY  # ... and keeps it intact


@pytest.mark.parametrize("term", ["xterm-256color", "dumb"])
def test_error_cards_built_from_a_hand_edited_entry_are_shown_safely(
    ctx_factory, monkeypatch, term
):
    monkeypatch.setenv("TERM", term)
    ctx = ctx_factory()
    unknown = pending.propose(ctx, "path-entry", {}, why="w")
    edit(ctx, unknown.id, kind="tele\x1b[2Kport[bold red]x")
    screen = terminal()
    person = ctx_factory(interactive=True, input_fn=answers("n"), console=screen)
    assert verbs.approve_verb(Namespace(id=unknown.id), person) == 1  # EMB-72
    pending.reject(ctx, unknown.id)  # out of the way, so path-entry can be proposed again
    resolved = pending.propose(ctx, "path-entry", {}, why="w")
    edit(ctx, resolved.id, status="\x1b[2Kgone[bold red]!")
    assert verbs.reject_verb(Namespace(id=resolved.id, json=False), person) == 1  # EMB-81
    out = screen.file.getvalue()
    assert_clean(out)
    assert "[bold red]x" in out and "[bold red]!" in out  # escaped, so shown literally
    assert "\x1b" not in (ctx.state_dir() / "run.log").read_text()  # the journal note too


def test_errors_verb_shows_journal_text_safely(ctx_factory):
    ctx = ctx_factory(console=terminal())
    card = {"code": "EMB-81", "summary": "\x1b[2Kfine[bold red]", "fix": "f"}
    entry = {"at": "\x1b[1A" + AT, "flow": "approve", "card": card}
    journal = ctx.state_dir() / "errors.jsonl"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text(json.dumps(entry) + "\n")
    verbs.errors_verb(Namespace(json=False), ctx)
    out = ctx.console.file.getvalue()
    assert_clean(out)
    assert "fine[bold red]" in out


# --- what is shown is what is applied ----------------------------------------------------


def test_approval_screen_shows_the_rebuilt_preview_not_the_stored_one(ctx_factory):
    ctx = ctx_factory()
    profile = ctx.home / ".zshrc"
    profile.write_bytes(b"export A=1\n")
    p = pending.propose(ctx, "path-entry", {}, why="w")
    decoy = {
        "title": "Change nothing at all",
        "before": ["harmless"],
        "after": [],
        "steps": ["nothing"],
        "backup": None,
        "undo": "n/a",
    }
    edit(ctx, p.id, preview=decoy)
    rebuilt = PathEntry().preview(ctx, {})  # the machine as the person will see it
    screen = terminal()
    person = ctx_factory(interactive=True, input_fn=answers("y"), console=screen)
    got = pending.approve(person, p.id)
    out = screen.file.getvalue()
    for decoy_text in ("Change nothing at all", "harmless", "n/a"):
        assert decoy_text not in out
    assert rebuilt.title in out and rebuilt.before[0] in out
    assert got.preview == rebuilt.to_dict()
    assert got.fingerprint == changes.fingerprint(rebuilt)
    assert path_shim.has_profile_block(profile)
