"""The Pending queue: propose, list, reject, and person-only approve, plus their verbs."""

import dataclasses
import io
import json
import re
import sys
from argparse import Namespace
from datetime import timedelta

import pytest

from installer import command, path_shim
from installer.engine import cards, changes, jsonout, pending, verbs
from installer.engine.appliers import PathEntry
from installer.engine.context import EngineContext
from installer.errors import SetupError
from tests.installer.engine.conftest import FIXED_NOW

BLOCK_B = f"{path_shim.PROFILE_MARKER}\n{path_shim.PROFILE_EXPORT}\n".encode()
STAMP = "20261205120000"
AT = FIXED_NOW.isoformat(timespec="seconds")
MOVED = "Things changed since this was proposed. Here is the change as it stands now:"


def approve(pid):
    """The command by its full path: nothing here has `embeddington` on its PATH."""
    return path_shim.own_command("approve", pid)


def refusal(pid):
    return f"A person needs to approve this. Run `{approve(pid)}` in your own terminal."


def never(*_a):
    raise AssertionError("must not prompt")


def answers(*replies):
    it = iter(replies)
    return lambda *_a: next(it)


def entry_file(ctx, pid):
    return ctx.state_dir() / "pending" / f"{pid}.json"


# --- propose --------------------------------------------------------------------------


def test_propose_records_who_why_and_preview(ctx_factory):
    ctx = ctx_factory(env={"CLAUDECODE": "1"})
    p = pending.propose(ctx, "path-entry", {}, why="so the command works anywhere")
    assert re.fullmatch(r"path-entry-[0-9a-f]{6}", p.id)
    assert (p.kind, p.params, p.why) == ("path-entry", {}, "so the command works anywhere")
    assert p.proposed_by == "Claude Code" and p.proposed_at == AT
    preview = PathEntry().preview(ctx, {})
    assert p.preview == preview.to_dict()
    assert p.fingerprint == changes.fingerprint(preview)
    assert (p.status, p.resolved_at, p.result) == ("pending", None, None)
    path = entry_file(ctx, p.id)
    assert path.stat().st_mode & 0o777 == 0o600
    stored = json.loads(path.read_text())
    assert set(stored) == {
        "id",
        "kind",
        "params",
        "proposed_by",
        "proposed_at",
        "why",
        "preview",
        "fingerprint",
        "status",
        "resolved_at",
        "result",
    }
    assert stored == dataclasses.asdict(p)
    assert pending.get(ctx, p.id) == p
    assert sorted(x.name for x in path.parent.iterdir()) == [f"{p.id}.json"]  # no temp files


def test_propose_names_an_unattended_run(ctx_factory):
    assert pending.propose(ctx_factory(), "path-entry", {}, why="").proposed_by == (
        "an unattended run"
    )


def test_propose_same_change_twice_returns_the_first(ctx_factory, fake):
    first = pending.propose(ctx_factory(), "path-entry", {}, why="night one")
    second = pending.propose(ctx_factory(), "path-entry", {}, why="night two")
    assert second.id == first.id and second.why == "night one"
    assert len(list((ctx_factory().state_dir() / "pending").iterdir())) == 1
    one = pending.propose(ctx_factory(), "fake-thing", {"n": "1"}, why="")
    assert pending.propose(ctx_factory(), "fake-thing", {"n": "1"}, why="").id == one.id
    other = pending.propose(ctx_factory(), "fake-thing", {"n": "2"}, why="")
    assert len({first.id, one.id, other.id}) == 3


def moved_to(fake, monkeypatch, before):
    """The machine is in another state now: the fake change previews that one."""

    def preview(_self, _ctx, _params):
        if before is None:
            raise SetupError("EMB-72", "It doesn't fit.", "Wait.")
        return changes.Preview(f"From {before}", [before], ["after"], ["step"], None, "undo it")

    monkeypatch.setattr(type(fake), "preview", preview)


def test_a_waiting_change_proposed_again_shows_the_machine_as_it_is_now(
    ctx_factory, fake, monkeypatch
):
    first = pending.propose(ctx_factory(), "fake-thing", {}, why="night one")
    seen = pending.prepare_approval(ctx_factory(interactive=True), first.id)
    moved_to(fake, monkeypatch, "two files")
    later = ctx_factory(now=FIXED_NOW + timedelta(days=1))
    again = pending.propose(later, "fake-thing", {}, why="night two", skip_if_rejected=True)
    (kept,) = pending.list_proposals(ctx_factory())
    assert kept == again
    assert (kept.id, kept.why, kept.proposed_at) == (first.id, "night one", AT)
    assert kept.preview["before"] == ["two files"] and kept.preview["title"] == "From two files"
    # A review of the older preview that is still open approves nothing.
    with pytest.raises(SetupError, match="changed while you were looking at it"):
        pending.apply_prepared(ctx_factory(interactive=True), seen)
    assert fake.applied == []
    now = pending.prepare_approval(ctx_factory(), first.id)
    assert now.fingerprint == kept.fingerprint


def test_a_waiting_change_that_cannot_be_previewed_now_waits_as_it_was(
    ctx_factory, fake, monkeypatch
):
    first = pending.propose(ctx_factory(), "fake-thing", {}, why="w")
    moved_to(fake, monkeypatch, None)
    assert pending.propose(ctx_factory(), "fake-thing", {}, why="w") == first
    assert pending.list_proposals(ctx_factory()) == [first]


@pytest.mark.parametrize("unattended", [True, False])
def test_a_waiting_change_that_became_one_somebody_said_no_to(
    ctx_factory, fake, monkeypatch, unattended
):
    ctx = ctx_factory()
    no = pending.reject(ctx, pending.propose(ctx, "fake-thing", {}, why="").id)
    moved_to(fake, monkeypatch, "two files")
    asked = pending.propose(ctx, "fake-thing", {}, why="", skip_if_rejected=True)
    assert asked.status == "pending"
    moved_to(fake, monkeypatch, "before")
    got = pending.propose(ctx, "fake-thing", {}, why="", skip_if_rejected=unattended)
    if unattended:
        assert got == no and pending.list_proposals(ctx) == []
        old = pending.get(ctx, asked.id)
        assert (old.status, old.result) == ("withdrawn", f"withdrawn: {no.id} was rejected")
    else:
        assert (got.id, got.status) == (asked.id, "pending")


def test_withdraw_takes_back_what_waits_of_one_kind_and_is_no_no(ctx_factory, fake):
    ctx = ctx_factory()
    other = pending.propose(ctx, "path-entry", {}, why="")
    ones = [pending.propose(ctx, "fake-thing", {"n": n}, why="").id for n in "12"]
    pending.withdraw(ctx, "fake-thing", "the new code is here")
    assert pending.list_proposals(ctx) == [other]
    for one in ones:
        old = pending.get(ctx, one)
        assert (old.status, old.result) == ("withdrawn", "withdrawn: the new code is here")
        assert old.resolved_at == AT
    again = pending.propose(ctx, "fake-thing", {"n": "1"}, why="", skip_if_rejected=True)
    assert again.status == "pending" and again.id not in ones


def test_propose_when_already_done_writes_nothing(ctx_factory):
    ctx = ctx_factory()
    (ctx.home / ".zshrc").write_bytes(BLOCK_B)
    p = pending.propose(ctx, "path-entry", {}, why="w")
    assert (p.status, p.result, p.resolved_at) == ("applied", "already done", AT)
    assert not (ctx.state_dir() / "pending").exists()
    assert pending.list_proposals(ctx, include_resolved=True) == []


def test_unknown_kind_is_emb72(ctx_factory):
    with pytest.raises(SetupError) as exc:
        pending.propose(ctx_factory(), "teleport", {}, why="")
    assert exc.value.code == "EMB-72"
    assert "teleport" in exc.value.friendly and "path-entry" in exc.value.fix


# --- list / get / reject ---------------------------------------------------------------


def test_list_is_oldest_first_and_skips_unreadable_entries(ctx_factory, fake):
    later = pending.propose(
        ctx_factory(now=FIXED_NOW + timedelta(hours=1)), "fake-thing", {"n": "2"}, why=""
    )
    earlier = pending.propose(ctx_factory(), "fake-thing", {"n": "1"}, why="")
    ctx = ctx_factory()
    (ctx.state_dir() / "pending" / "junk-abcdef.json").write_text("{not json")
    assert [p.id for p in pending.list_proposals(ctx)] == [earlier.id, later.id]


def test_reject_marks_rejected_and_pending_hides_it(ctx_factory):
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why="w")
    got = pending.reject(ctx, p.id)
    assert (got.status, got.resolved_at) == ("rejected", AT)
    assert pending.get(ctx, p.id) == got
    assert pending.list_proposals(ctx) == []
    assert [x.status for x in pending.list_proposals(ctx, include_resolved=True)] == ["rejected"]
    assert not (ctx.home / ".zshrc").exists()
    again = pending.propose(ctx, "path-entry", {}, why="w")  # a fresh entry, not the old one
    assert again.id != p.id and again.status == "pending"


def test_unknown_id_is_emb81(ctx_factory):
    ctx = ctx_factory(interactive=True, input_fn=never)
    for bad in ("path-entry-000000", "../../etc/passwd", "", "path-entry-ABCDEF"):
        with pytest.raises(SetupError) as exc:
            pending.get(ctx, bad)
        assert exc.value.code == "EMB-81"
    for act in (pending.reject, pending.approve):
        with pytest.raises(SetupError) as exc:
            act(ctx, "path-entry-000000")
        assert exc.value.code == "EMB-81"
    p = pending.propose(ctx, "path-entry", {}, why="w")
    pending.reject(ctx, p.id)
    for act in (pending.reject, pending.approve):  # resolved: no longer waiting
        with pytest.raises(SetupError) as exc:
            act(ctx, p.id)
        assert exc.value.code == "EMB-81" and "rejected" in exc.value.friendly


# --- approve ---------------------------------------------------------------------------


def test_approve_without_a_terminal_is_refused(ctx_factory, capsys):
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why="w")
    claude = ctx_factory(env={"CLAUDECODE": "1"}, input_fn=never)
    assert verbs.approve_verb(Namespace(id=p.id), claude) == jsonout.EXIT_WAITING == 3
    captured = capsys.readouterr()
    assert refusal(p.id) in captured.err.splitlines()
    assert refusal(p.id) not in captured.out
    assert pending.get(ctx, p.id).status == "pending"
    assert not (ctx.home / ".zshrc").exists()
    with pytest.raises(pending.NeedsPerson) as exc:
        pending.approve(claude, p.id)
    assert exc.value.id == p.id and str(exc.value) == refusal(p.id)


def test_approve_command_refuses_without_a_terminal(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))  # the real check: no TTY on stdin
    monkeypatch.setenv("PATH", "/nowhere")  # with the command on it, the text has its short name
    assert command.main(["approve", "path-entry-abcdef"]) == 3
    assert refusal("path-entry-abcdef") in capsys.readouterr().err


def test_approve_yes_applies_rechecks_and_keeps_an_undo_note(ctx_factory):
    ctx = ctx_factory()
    profile = ctx.home / ".zshrc"
    profile.write_bytes(b"export A=1\n")
    p = pending.propose(ctx, "path-entry", {}, why="w")
    person = ctx_factory(interactive=True, input_fn=answers("y"))
    got = pending.approve(person, p.id)
    backup = f"{profile}.embeddington-bak-{STAMP}"
    assert (got.status, got.resolved_at) == ("applied", AT)
    assert backup in got.result
    assert profile.read_bytes() == b"export A=1\n" + BLOCK_B
    assert pending.get(ctx, p.id) == got
    assert backup in got.preview["undo"]
    out = person.console.file.getvalue()
    assert MOVED not in out
    assert out.index(p.preview["title"]) < out.index("Apply this change?")
    log = (ctx.state_dir() / "run.log").read_text()
    assert p.id in log and "applied" in log
    assert pending.list_proposals(ctx) == []
    assert [x.id for x in pending.list_proposals(ctx, include_resolved=True)] == [p.id]


def test_approve_when_already_done_edits_nothing(ctx_factory):
    ctx = ctx_factory()
    profile = ctx.home / ".zshrc"
    profile.write_bytes(b"export A=1\n")
    p = pending.propose(ctx, "path-entry", {}, why="w")
    profile.write_bytes(b"export A=1\n" + BLOCK_B)  # the person did it by hand meanwhile
    got = pending.approve(ctx_factory(interactive=True, input_fn=never), p.id)
    assert (got.status, got.result, got.resolved_at) == ("applied", "already done", AT)
    assert profile.read_bytes() == b"export A=1\n" + BLOCK_B
    assert list(ctx.home.glob("*.embeddington-bak-*")) == []
    assert pending.get(ctx, p.id).status == "applied"


def test_approve_shows_the_new_preview_when_the_world_moved(ctx_factory):
    ctx = ctx_factory()
    profile = ctx.home / ".zshrc"
    profile.write_bytes(b"export A=1\n")
    p = pending.propose(ctx, "path-entry", {}, why="w")
    profile.write_bytes(b"export A=1\nalias x=y\n")  # edited after the proposal
    person = ctx_factory(interactive=True, input_fn=answers("n"))
    pending.approve(person, p.id)
    out = person.console.file.getvalue()
    now_line = f"{profile} has 2 lines and no embeddington PATH lines."
    assert out.index(MOVED) < out.index(now_line) < out.index("Apply this change?")


def test_approve_no_keeps_it_pending(ctx_factory):
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why="w")
    stored = entry_file(ctx, p.id).read_bytes()
    for reply in ("n", ""):  # an empty answer is a no
        got = pending.approve(ctx_factory(interactive=True, input_fn=answers(reply)), p.id)
        assert got.status == "pending"
    assert entry_file(ctx, p.id).read_bytes() == stored
    assert not (ctx.home / ".zshrc").exists()
    assert [x.id for x in pending.list_proposals(ctx)] == [p.id]


def test_approve_ignores_yes_and_still_asks(ctx_factory):
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why="w")
    asked = []
    person = ctx_factory(
        interactive=True, assume_yes=True, input_fn=lambda *_a: asked.append(1) or ""
    )
    assert pending.approve(person, p.id).status == "pending"
    assert asked == [1]
    assert not (ctx.home / ".zshrc").exists()


def test_failed_apply_is_marked_failed_with_emb82_naming_the_backup(ctx_factory, monkeypatch):
    ctx = ctx_factory()
    profile = ctx.home / ".zshrc"
    profile.write_text("x\n")
    p = pending.propose(ctx, "path-entry", {}, why="w")
    backup = profile.with_name(f".zshrc.embeddington-bak-{STAMP}")

    def half_done(prof, *, now=None):
        backup.write_text("x\n")
        raise path_shim.ProfileEditError(PermissionError("Permission denied"), backup)

    monkeypatch.setattr(path_shim, "add_profile_block", half_done)
    with pytest.raises(SetupError) as exc:
        pending.approve(ctx_factory(interactive=True, input_fn=answers("y")), p.id)
    assert exc.value.code == "EMB-82"
    assert str(backup) in exc.value.friendly + exc.value.fix
    stored = pending.get(ctx, p.id)
    assert (stored.status, stored.resolved_at) == ("failed", AT)
    assert str(backup) in stored.result
    assert pending.list_proposals(ctx) == []
    assert p.id in (ctx.state_dir() / "run.log").read_text()


def test_apply_that_does_not_take_is_failed_with_emb82(ctx_factory, monkeypatch):
    ctx = ctx_factory()
    profile = ctx.home / ".zshrc"
    profile.write_text("x\n")
    p = pending.propose(ctx, "path-entry", {}, why="w")
    # Backs the profile up and reports success, but never appends: the re-check catches it.
    monkeypatch.setattr(
        path_shim, "add_profile_block", lambda prof, *, now=None: path_shim._backup(prof, now)
    )
    with pytest.raises(SetupError) as exc:
        pending.approve(ctx_factory(interactive=True, input_fn=answers("y")), p.id)
    backup = f"{profile}.embeddington-bak-{STAMP}"
    assert exc.value.code == "EMB-82"
    assert backup in exc.value.friendly + exc.value.fix
    stored = pending.get(ctx, p.id)
    assert stored.status == "failed" and backup in stored.result


def test_an_applier_that_crashes_marks_the_entry_failed_with_emb99(ctx_factory, fake, capsys):
    """An applier bug (any exception, not only a SetupError) must not leave the entry
    waiting as if nothing happened: it is marked failed and shown as EMB-99."""
    ctx = ctx_factory()
    p = pending.propose(ctx, "fake-thing", {"n": "1"}, why="")

    def boom(_ctx, _params):
        raise KeyError("CANARY-detail")

    fake.apply = boom
    person = ctx_factory(interactive=True, input_fn=answers("y"))
    with pytest.raises(SetupError) as exc:
        pending.approve(person, p.id)
    assert exc.value.code == "EMB-99" and "KeyError" in exc.value.friendly
    stored = pending.get(ctx, p.id)
    assert (stored.status, stored.resolved_at) == ("failed", AT)
    assert stored.result.startswith("EMB-99 ") and "CANARY-detail" not in stored.result
    assert pending.list_proposals(ctx) == []
    assert verbs.approve_verb(Namespace(id=p.id), person) == 1  # no longer waiting
    capsys.readouterr()


def test_the_approve_verb_shows_an_applier_crash_as_an_emb99_card(ctx_factory, fake, capsys):
    ctx = ctx_factory()
    p = pending.propose(ctx, "fake-thing", {}, why="")

    def boom(_ctx, _params):
        raise RuntimeError("bug")

    fake.apply = boom
    person = ctx_factory(interactive=True, input_fn=answers("y"))
    assert verbs.approve_verb(Namespace(id=p.id), person) == 1
    assert "EMB-99" in person.console.file.getvalue()
    assert pending.get(ctx, p.id).status == "failed"
    capsys.readouterr()


def test_the_refusal_never_echoes_control_characters_from_the_id(ctx_factory, capsys):
    """The id comes from the command line; the refusal on stderr must not replay an
    escape sequence (or a line break) it carries."""
    claude = ctx_factory(env={"CLAUDECODE": "1"}, input_fn=never)
    pid = "path-entry-\x1b[31mabc\x1b]0;title\x07\nfake"
    assert verbs.approve_verb(Namespace(id=pid), claude) == jsonout.EXIT_WAITING
    err = capsys.readouterr().err
    assert "\x1b" not in err and "\x07" not in err
    assert err.count("\n") == 1  # the one refusal line, the id's break shown as ⏎
    with pytest.raises(pending.NeedsPerson) as exc:
        pending.approve(claude, pid)
    assert exc.value.id == pid  # the raw id stays available to code
    assert "\x1b" not in str(exc.value)


def test_approve_of_a_fake_change_applies_its_params(ctx_factory, fake):
    p = pending.propose(ctx_factory(), "fake-thing", {"n": "1"}, why="")
    got = pending.approve(ctx_factory(interactive=True, input_fn=answers("yes")), p.id)
    assert (got.status, got.result) == ("applied", "did it")
    assert fake.applied == [{"n": "1"}]


# --- verbs -----------------------------------------------------------------------------


def test_pending_json_shape(ctx_factory, capsys):
    ctx = ctx_factory(env={"CLAUDECODE": "1"})
    p = pending.propose(ctx, "path-entry", {}, why="w")
    assert verbs.pending_verb(Namespace(all=False, json=True), ctx) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc == {
        "schema": 1,
        "kind": "pending",
        "pending": [
            {
                "id": p.id,
                "kind": "path-entry",
                "params": {},
                "proposed_by": "Claude Code",
                "proposed_at": AT,
                "why": "w",
                "preview": p.preview,
                "status": "pending",
                "approve_with": approve(p.id),
            }
        ],
    }


def test_pending_all_includes_resolved_entries(ctx_factory, capsys):
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why="w")
    pending.reject(ctx, p.id)
    verbs.pending_verb(Namespace(all=False, json=True), ctx)
    assert json.loads(capsys.readouterr().out)["pending"] == []
    verbs.pending_verb(Namespace(all=True, json=True), ctx)
    assert [e["status"] for e in json.loads(capsys.readouterr().out)["pending"]] == ["rejected"]


def test_pending_human_lists_one_line_per_entry(ctx_factory):
    ctx = ctx_factory()
    assert verbs.pending_verb(Namespace(all=False, json=False), ctx) == 0
    assert "Nothing is waiting" in ctx.console.file.getvalue()
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why="w")
    assert verbs.pending_verb(Namespace(all=False, json=False), ctx) == 0
    lines = ctx.console.file.getvalue().strip().splitlines()
    assert len(lines) == 1
    for part in (p.id, "path-entry", "an unattended run", AT, p.preview["title"]):
        assert part in lines[0]


def test_propose_verb_waits_for_a_person(ctx_factory):
    ctx = ctx_factory()
    args = Namespace(kind="path-entry", params=[], why="w", json=False)
    assert verbs.propose_verb(args, ctx) == jsonout.EXIT_WAITING
    (p,) = pending.list_proposals(ctx)
    assert f"waiting for you: {approve(p.id)}" in ctx.console.file.getvalue()


def test_propose_verb_json(ctx_factory, capsys):
    ctx = ctx_factory()
    args = Namespace(kind="path-entry", params=[], why="w", json=True)
    assert verbs.propose_verb(args, ctx) == 3
    doc = json.loads(capsys.readouterr().out)
    (p,) = pending.list_proposals(ctx)
    assert doc["schema"] == 1 and doc["kind"] == "propose"
    assert doc["proposal"]["id"] == p.id and doc["proposal"]["status"] == "pending"


def test_propose_verb_already_done_exits_0(ctx_factory, capsys):
    ctx = ctx_factory()
    (ctx.home / ".zshrc").write_bytes(BLOCK_B)
    args = Namespace(kind="path-entry", params=[], why="", json=False)
    assert verbs.propose_verb(args, ctx) == 0
    assert "Already done" in ctx.console.file.getvalue()


def test_propose_verb_passes_key_value_params(ctx_factory, fake):
    ctx = ctx_factory()
    args = Namespace(kind="fake-thing", params=["n=1", "label=a=b"], why="", json=False)
    assert verbs.propose_verb(args, ctx) == 3
    assert pending.list_proposals(ctx)[0].params == {"n": "1", "label": "a=b"}


@pytest.mark.parametrize("bad", ["oops", "=1"])
def test_propose_verb_rejects_a_malformed_param(ctx_factory, capsys, bad):
    ctx = ctx_factory()
    args = Namespace(kind="path-entry", params=[bad], why="", json=True)
    assert verbs.propose_verb(args, ctx) == jsonout.EXIT_USAGE
    captured = capsys.readouterr()
    assert "key=value" in captured.err and captured.out == ""
    assert pending.list_proposals(ctx) == []


def test_propose_verb_errors_are_recorded_cards(ctx_factory, capsys):
    ctx = ctx_factory()
    args = Namespace(kind="teleport", params=[], why="", json=True)
    assert verbs.propose_verb(args, ctx) == jsonout.EXIT_FAILED
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema"] == 1 and doc["kind"] == "propose"
    assert doc["error"]["code"] == "EMB-72"
    assert cards.recent_cards(ctx.state_dir())[0]["code"] == "EMB-72"


def test_reject_verb_json(ctx_factory, capsys):
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why="w")
    assert verbs.reject_verb(Namespace(id=p.id, json=True), ctx) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema"] == 1 and doc["kind"] == "reject"
    assert doc["proposal"]["id"] == p.id and doc["proposal"]["status"] == "rejected"


def test_reject_verb_unknown_id_is_a_card(ctx_factory):
    ctx = ctx_factory()
    assert verbs.reject_verb(Namespace(id="path-entry-000000", json=False), ctx) == 1
    assert "EMB-81" in ctx.console.file.getvalue()


def test_approve_verb_exit_codes(ctx_factory, monkeypatch):
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why="w")
    declined = ctx_factory(interactive=True, input_fn=answers("n"))
    assert verbs.approve_verb(Namespace(id=p.id), declined) == 3  # still waiting
    person = ctx_factory(interactive=True, input_fn=answers("y"))
    assert verbs.approve_verb(Namespace(id=p.id), person) == 0
    assert verbs.approve_verb(Namespace(id=p.id), person) == 1  # no longer waiting: EMB-81
    assert "EMB-81" in person.console.file.getvalue()
    assert cards.recent_cards(ctx.state_dir())[0]["code"] == "EMB-81"


def test_command_routes_the_pending_verbs(ctx_factory, monkeypatch, capsys):
    ctx = ctx_factory()
    seen = []

    def production(cls, repo_root, **kw):
        seen.append(kw)
        return ctx

    monkeypatch.setattr(EngineContext, "production", classmethod(production))
    assert command.main(["propose", "path-entry", "--why", "w", "--json"]) == 3
    pid = json.loads(capsys.readouterr().out)["proposal"]["id"]
    assert command.main(["pending", "--json"]) == 0
    assert [e["id"] for e in json.loads(capsys.readouterr().out)["pending"]] == [pid]
    assert command.main(["approve", pid]) == 3  # this context has no terminal
    assert refusal(pid) in capsys.readouterr().err
    assert command.main(["reject", pid, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["proposal"]["status"] == "rejected"
    assert command.main(["pending", "--all"]) == 0
    assert [kw.get("json_mode") for kw in seen] == [True, True, False, True, False]


def test_a_failed_entry_names_its_error_code(ctx_factory, monkeypatch):
    ctx = ctx_factory()
    (ctx.home / ".zshrc").write_text("x\n")
    p = pending.propose(ctx, "path-entry", {}, why="w")

    def refused(prof, *, now=None):
        raise path_shim.ProfileEditError(PermissionError("Permission denied"), None)

    monkeypatch.setattr(path_shim, "add_profile_block", refused)
    with pytest.raises(SetupError):
        pending.approve(ctx_factory(interactive=True, input_fn=answers("y")), p.id)
    assert pending.get(ctx, p.id).result.startswith("EMB-82 ")


# --- a pending file is bound to its id and type-checked (review fix round 1) ----------


def rewrite(ctx, pid, **fields):
    """Hand-edit one pending file, as a person or a buggy tool could."""
    path = entry_file(ctx, pid)
    data = json.loads(path.read_text())
    data.update(fields)
    path.write_text(json.dumps(data))


def test_a_file_holding_another_id_is_ignored_and_overwrites_nothing(ctx_factory, fake):
    ctx = ctx_factory()
    a = pending.propose(ctx, "fake-thing", {"n": "1"}, why="a's reason")
    b = pending.propose(ctx, "fake-thing", {"n": "2"}, why="b's reason")
    rewrite(ctx, a.id, id=b.id)  # A.json now claims to be B
    a_bytes, b_bytes = entry_file(ctx, a.id).read_bytes(), entry_file(ctx, b.id).read_bytes()
    person = ctx_factory(interactive=True, input_fn=answers("y"))
    for act in (pending.reject, pending.approve, pending.get):
        with pytest.raises(SetupError) as exc:
            act(person, a.id)
        assert exc.value.code == "EMB-81"
    assert entry_file(ctx, a.id).read_bytes() == a_bytes
    assert entry_file(ctx, b.id).read_bytes() == b_bytes
    assert fake.applied == []
    assert [p.id for p in pending.list_proposals(ctx)] == [b.id]  # listed ids load as listed


def test_a_traversal_id_inside_a_file_never_writes_outside_pending(ctx_factory, tmp_path):
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why="w")
    rewrite(ctx, p.id, id="../../outside")
    with pytest.raises(SetupError) as exc:
        pending.reject(ctx, p.id)
    assert exc.value.code == "EMB-81"
    assert not (tmp_path / "outside.json").exists()
    assert not (ctx.state_dir() / "outside.json").exists()
    assert sorted(x.name for x in tmp_path.rglob("*.json")) == [f"{p.id}.json"]


MALFORMED = {
    "null proposed_at": {"proposed_at": None},
    "preview not a dict": {"preview": "a string"},
    "params value not a string": {"params": {"n": 1}},
    "params not a dict": {"params": ["n=1"]},
    "why not a string": {"why": 5},
    "status not a string": {"status": None},
    "result not a string or null": {"result": ["x"]},
    "not an object": None,
}


@pytest.mark.parametrize("case", sorted(MALFORMED))
def test_a_malformed_sibling_does_not_stop_propose_or_pending(ctx_factory, fake, capsys, case):
    ctx = ctx_factory()
    bad = pending.propose(ctx, "fake-thing", {"n": "9"}, why="w")
    if MALFORMED[case] is None:
        entry_file(ctx, bad.id).write_text("[1, 2, 3]")
    else:
        rewrite(ctx, bad.id, **MALFORMED[case])
    with pytest.raises(SetupError) as exc:
        pending.get(ctx, bad.id)
    assert exc.value.code == "EMB-81"
    good = pending.propose(ctx, "path-entry", {}, why="w")  # sorts every pending entry
    assert good.status == "pending"
    assert [p.id for p in pending.list_proposals(ctx, include_resolved=True)] == [good.id]
    assert verbs.pending_verb(Namespace(all=True, json=False), ctx) == 0
    assert verbs.pending_verb(Namespace(all=True, json=True), ctx) == 0
    assert [e["id"] for e in json.loads(capsys.readouterr().out)["pending"]] == [good.id]


def test_propose_verb_survives_a_stored_preview_without_a_title(ctx_factory, fake):
    ctx = ctx_factory()
    p = pending.propose(ctx, "fake-thing", {"n": "1"}, why="w")
    rewrite(ctx, p.id, preview={})
    args = Namespace(kind="fake-thing", params=["n=1"], why="", json=False)
    assert verbs.propose_verb(args, ctx) == 3  # the waiting entry, found by kind and params
    assert f"waiting for you: {approve(p.id)}" in ctx.console.file.getvalue()


# --- one clock for preview and apply (review fix round 1) -----------------------------


def ticking(start=FIXED_NOW, step=timedelta(seconds=7)):
    """A clock that moves on every read, like a person taking time to answer."""
    state = {"t": start}

    def now():
        current = state["t"]
        state["t"] = current + step
        return current

    return now


def test_the_backup_named_in_the_preview_and_undo_note_is_the_one_made(ctx_factory):
    ctx = ctx_factory()
    profile = ctx.home / ".zshrc"
    profile.write_bytes(b"export A=1\n")
    p = pending.propose(ctx, "path-entry", {}, why="w")
    person = ctx_factory(interactive=True, input_fn=answers("y"), clock=ticking())
    got = pending.approve(person, p.id)
    (made,) = ctx.home.glob(".zshrc.embeddington-bak-*")
    assert got.preview["backup"] == str(made)
    assert str(made) in got.preview["undo"]
    assert str(made) in got.result
    assert f"  Backup: {made}" in person.console.file.getvalue()  # what the person saw
    undo_note = (ctx.state_dir() / "run.log").read_text().split("Undo:")[-1]
    assert str(made) in undo_note
    assert got.resolved_at is not None


def test_a_file_whose_name_is_not_an_id_is_ignored(ctx_factory):
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why="w")
    odd = dataclasses.replace(p, id="Not_An_Id")
    (ctx.state_dir() / "pending" / "Not_An_Id.json").write_text(json.dumps(dataclasses.asdict(odd)))
    assert [x.id for x in pending.list_proposals(ctx, include_resolved=True)] == [p.id]


def test_save_refuses_an_id_that_is_not_one(ctx_factory, tmp_path):
    ctx = ctx_factory()
    p = pending.propose(ctx, "path-entry", {}, why="w")
    with pytest.raises(ValueError):
        pending._save(ctx, dataclasses.replace(p, id="../../outside"))
    assert not (tmp_path / "outside.json").exists()


# --- prepare / apply -------------------------------------------------------------------


def _fake_proposal(ctx_factory):
    ctx = ctx_factory()
    return ctx, pending.propose(ctx, "fake-thing", {"a": "1"}, why="w")


def test_prepare_applies_nothing(ctx_factory, fake):
    ctx, p = _fake_proposal(ctx_factory)
    prepared = pending.prepare_approval(ctx_factory(), p.id)
    assert fake.applied == []
    assert pending.get(ctx, p.id).status == "pending"
    assert prepared.proposal.id == p.id
    assert prepared.fingerprint == p.fingerprint
    assert prepared.pinned_now == FIXED_NOW
    assert prepared.preview.title == "Fake {'a': '1'}"


@pytest.mark.parametrize("how", ["applied", "already done"])
def test_a_kind_ends_the_kinds_it_names_whatever_their_params(ctx_factory, fake, monkeypatch, how):
    monkeypatch.setattr(type(fake), "ends", ("fake-older",), raising=False)
    for kind in ("fake-older", "fake-other"):
        waits = type(fake)()
        waits.kind = kind
        monkeypatch.setitem(changes.REGISTRY, kind, waits)
    ctx = ctx_factory(interactive=True, input_fn=lambda _p="": "y")
    ended = pending.propose(ctx, "fake-older", {}, why="w")
    kept = pending.propose(ctx, "fake-other", {}, why="w")
    p = pending.propose(ctx, "fake-thing", {"a": "1"}, why="w")
    fake.done = how == "already done"
    assert pending.approve(ctx, p.id).status == "applied"
    got = pending.get(ctx, ended.id)
    assert (got.status, got.result) == (
        "withdrawn",
        f"withdrawn: {p.id} (fake-thing of 1) was approved",
    )
    assert pending.get(ctx, kept.id).status == "pending"


def test_prepare_when_already_done_is_emb82(ctx_factory, fake):
    ctx, p = _fake_proposal(ctx_factory)
    fake.done = True
    with pytest.raises(SetupError) as err:
        pending.prepare_approval(ctx, p.id)
    assert err.value.code == "EMB-82"
    assert fake.applied == []


def test_apply_prepared_refuses_without_terminal(ctx_factory, fake):
    ctx, p = _fake_proposal(ctx_factory)
    prepared = pending.prepare_approval(ctx, p.id)
    with pytest.raises(pending.NeedsPerson):
        pending.apply_prepared(ctx, prepared)
    assert fake.applied == []


def test_apply_prepared_refuses_when_preview_changed(ctx_factory, fake, monkeypatch):
    ctx, p = _fake_proposal(ctx_factory)
    prepared = pending.prepare_approval(ctx, p.id)
    monkeypatch.setattr(
        type(fake),
        "preview",
        lambda self, c, params: changes.Preview("Moved", ["b"], ["a"], ["s"], None, "u"),
    )
    with pytest.raises(SetupError) as err:
        pending.apply_prepared(ctx_factory(interactive=True), prepared)
    assert err.value.code == "EMB-72"
    assert fake.applied == []
    assert pending.get(ctx, p.id).status == "pending"


def test_apply_prepared_applies_and_resolves(ctx_factory, fake, monkeypatch):
    monkeypatch.setattr(type(fake), "rivals", ("fake-rival",), raising=False)
    rival = type(fake)()
    rival.kind = "fake-rival"
    monkeypatch.setitem(changes.REGISTRY, "fake-rival", rival)
    ctx, p = _fake_proposal(ctx_factory)
    other = pending.propose(ctx, "fake-rival", {"a": "1"}, why="w")
    prepared = pending.prepare_approval(ctx, p.id)
    got = pending.apply_prepared(ctx_factory(interactive=True), prepared)
    assert (got.status, got.result) == ("applied", "did it")
    assert fake.applied == [{"a": "1"}]
    assert pending.get(ctx, other.id).status == "withdrawn"
