"""Claude on Windows in the findings, the plan and an answered install. Windows is played."""

import dataclasses
import io
import json
import os

import pytest
from rich.console import Console

from installer import claude_step, windows_claude, windows_side
from installer.engine import bundle, findings, pending, plan
from installer.errors import SetupError
from installer.runner import RunResult
from installer.windows_side import Place
from tests.installer.engine import test_apply
from tests.installer.engine.test_apply import apply, box  # noqa: F401 (a fixture)
from tests.installer.test_windows_claude import CANARY, NAME, keep, spec
from tests.installer.test_windows_offer import OLDER, Machine
from tests.installer.test_windows_task import ENV, linux_user  # noqa: F401 (an autouse fixture)

CODE, DESKTOP = "windows_claude_code", "windows_claude_desktop"
DEBIAN = spec("/home/me/emb", distro="Debian")
SHARE = r"\\files\anna\Claude"


@pytest.fixture
def pc(box, tmp_path):  # noqa: F811
    """Build a WSL2 whose Windows has both Claudes, and no Claude Code inside."""

    def make(entry=None, *, have=(), silent=False, state=test_apply.FRESH, **how):
        run = Machine(tmp_path, entry, **how)
        if silent:
            run.silent()
        b = box(platform="wsl2", have=have, run=run, state=state)
        b.ctx = dataclasses.replace(b.ctx, env={**b.ctx.env, **ENV})
        return b

    return make


def doc_of(b):
    return plan.build_install_plan(b.ctx, launcher=False)


def asked(b):
    return {question["id"]: question for question in doc_of(b)["questions"]}


def found(b):
    return {row["key"]: row for row in doc_of(b)["findings"]}


def said(result):
    return "\n".join(result["receipt"])


# --- findings --------------------------------------------------------------------------------


def test_findings_name_each_claude_on_windows(pc):
    rows = found(pc())
    assert rows[CODE]["state"] == rows[DESKTOP]["state"] == "OK"
    assert rows[CODE]["evidence"]["path"].endswith("claude.exe")
    keys = list(rows)
    assert keys.index("claude_desktop") + 1 == keys.index(CODE) == keys.index(DESKTOP) - 1


def test_npms_claude_counts(pc):
    assert found(pc(script=True))[CODE]["state"] == "OK"


def test_no_claude_is_missing_and_a_silent_windows_is_not(pc):
    rows = found(pc(code=False, desktop=False))
    assert rows[CODE]["state"] == rows[DESKTOP]["state"] == "MISSING"


def test_a_silent_windows_is_a_warning(pc):
    rows = found(pc(silent=True))
    for key in (CODE, DESKTOP):
        assert (rows[key]["state"], rows[key]["value"]) == ("WARN", "Windows didn't answer")
        assert rows[key]["ok"] is None


def test_a_file_that_cannot_be_read_is_named(pc):
    b = pc()
    b.run.settings.write_text("{broken " + CANARY)
    b.run.file.write_text("{broken " + CANARY)
    rows = found(b)
    for key, path in ((CODE, b.run.settings), (DESKTOP, b.run.file)):
        assert rows[key]["state"] == "WARN" and path.name in rows[key]["value"]
    assert CANARY not in json.dumps(rows)


def test_folders_that_were_not_looked_at_are_named(pc):
    assert SHARE in found(pc(unseen=[SHARE]))[DESKTOP]["value"]


def test_only_such_folders_is_a_warning(pc):
    row = found(pc(desktop=False, unseen=[SHARE]))[DESKTOP]
    assert row["state"] == "WARN" and SHARE in row["value"]


def test_outside_wsl2_windows_is_no_finding(box):  # noqa: F811
    assert not {CODE, DESKTOP} & set(found(box()))
    assert findings.look_at_windows(box().ctx) == {}


# --- questions -------------------------------------------------------------------------------


def test_each_claude_is_its_own_question(pc):
    questions = asked(pc(have=("claude",)))
    assert {"claude_code", CODE, DESKTOP} <= set(questions)
    assert questions[CODE]["prompt"] == "Connect Claude Code on Windows to embeddington?"
    assert questions[DESKTOP]["prompt"] == "Connect Claude Desktop on Windows to embeddington?"
    assert [questions[qid]["default"] for qid in (CODE, DESKTOP)] == ["yes", "config"]


@pytest.mark.parametrize("how", [{"code": False, "desktop": False}, {"silent": True}])
def test_no_question_without_that_claude(pc, how):
    assert not {CODE, DESKTOP} & set(asked(pc(**how)))


def test_what_may_be_left_out_takes_what_its_question_takes(pc):
    questions = asked(pc())
    for qid in (CODE, DESKTOP):
        values = [option["value"] for option in questions[qid]["options"]]
        assert values == list(plan.SOMETIMES_ASKED[qid][0])
        assert "wasn't found, or Windows didn't answer" in plan.SOMETIMES_ASKED[qid][1]


def test_another_systems_entry_is_named_and_starts_at_no(pc):
    question = asked(pc(DEBIAN))[CODE]
    assert question["prompt"] == (
        "Claude Code on Windows runs the embeddington in Debian, user me, /home/me/emb. "
        "Use this one instead?"
    )
    assert question["default"] == "no" and question["options"][0]["value"] == "no"


def test_the_question_for_an_old_entry_and_for_another_program(pc):
    assert "an old entry for the embeddington in /home/me/emb" in asked(pc(OLDER))[CODE]["prompt"]


def test_another_program_is_named_without_its_settings(pc):
    question = asked(pc({"command": "node", "args": [CANARY]}))[CODE]
    assert "another program" in question["prompt"] and CANARY not in json.dumps(question)


def test_the_plans_own_actions_change_nothing_in_windows(pc):
    b = pc()
    doc = doc_of(b)
    assert "on Windows" not in json.dumps(doc["actions"])
    given = plan.actions_for_answers(
        b.ctx, plan.parse_answers(doc, [f"{CODE}=yes"]), launcher=False
    )
    assert "Connect Claude Code on Windows" in json.dumps(
        [action if isinstance(action, dict) else vars(action) for action in given]
    )


# --- an answered install ----------------------------------------------------------------------


def test_an_answer_nobody_gave_connects_nothing_in_windows(pc):
    b = pc()
    doc = doc_of(b)
    result = plan.apply_install(b.ctx, doc, plan.parse_answers(doc, []), deps=b.deps, kept=True)
    assert "default was used" in said(result)
    assert b.run.verbs() == [] and not b.run.file.exists()
    assert "desktop-config" not in test_apply.waiting_kinds(result)
    assert "embeddington-setup --repair" in said(result) and "windows_claude" not in said(result)
    assert result["ok"] is True


def test_a_given_yes_registers_after_the_server_check_passed(pc):
    b = pc()
    at = []
    b.deps["smoke_test_server"] = lambda: at.append(b.run.adds()) or ("ok", "")
    result = apply(b, f"{CODE}=yes", f"{DESKTOP}=no")
    assert at == [0] and b.run.adds() == 1
    assert "Claude Code on Windows: connected, in every directory" in said(result)
    assert "Claude Desktop on Windows: left as it is, as answered." in said(result)


def test_a_failed_server_check_registers_nothing(pc):
    b = pc()
    b.deps["smoke_test_server"] = lambda: ("timeout", "")
    result = apply(b, f"{CODE}=yes", f"{DESKTOP}=config")
    assert b.run.verbs() == [] and "desktop-config" not in test_apply.waiting_kinds(result)
    for name in ("Claude Code on Windows", "Claude Desktop on Windows"):
        assert f"{name}: not connected, because the server check failed (timeout)." in said(result)
    assert "Once the server works, run in your Linux (WSL2) terminal: " in said(result)


def test_packages_that_fail_to_install_register_nothing(pc):
    b = pc()
    b.deps["mcp_deps_installed"] = lambda: False
    b.deps["resync_mcp_deps"] = lambda _console: "failed"
    result = apply(b, f"{CODE}=yes", f"{DESKTOP}=config")
    assert b.run.verbs() == [] and "desktop-config" not in test_apply.waiting_kinds(result)
    assert "not connected, because the server's packages couldn't be installed" in said(result)


def real_wiring(b, paper):
    """The wizard's own Claude step on this box, with a Claude Code inside Linux."""
    b.deps["claude_wiring"] = lambda _console, yes, read, **how: claude_step.offer_claude_wiring(
        paper, b.run, b.ctx.repo_root, assume_yes=yes, input_fn=read, home=b.ctx.home,
        platform="wsl2", which=lambda _name: "/usr/bin/claude",
        http_post=lambda *_a, **_k: (_ for _ in ()).throw(OSError()), **how,
    )  # fmt: skip


@pytest.mark.parametrize("works", [True, False])
def test_an_answered_run_checks_the_server_before_it_says_anything_works(pc, works):
    b, paper = pc(have=("claude",)), Console(file=io.StringIO(), width=300)
    real_wiring(b, paper)
    checks = []
    b.deps["smoke_test_server"] = lambda: checks.append(1) or ("ok", "")
    if not works:
        b.run.smoke = RunResult(1, "", "boom")
    result = apply(b, "claude_code=yes", f"{CODE}=yes", f"{DESKTOP}=config")
    log = paper.file.getvalue()
    assert "yes" not in log.split() and "on Windows" not in log  # M1: it was given already
    assert checks == []  # one check, and every line goes by it
    if works:
        assert b.run.adds() == 1 and "MCP server verified" in log
        return
    everything = log + b.ctx.console.file.getvalue() + json.dumps(result)
    assert b.run.verbs() == [] and "verified" not in everything
    assert (
        "Claude Code: not connected" in said(result) and "the server works, but" not in everything
    )
    assert said(result).count("not connected, because the server check failed") == 2


def test_without_a_claude_inside_linux_the_wizards_step_is_left_out(pc):
    b = pc()
    called = []
    b.deps["claude_wiring"] = lambda *_a, **_k: called.append(1)
    apply(b, f"{CODE}=yes")
    assert called == [] and b.run.adds() == 1


def test_one_that_is_connected_already_is_not_called_unconnected(pc):
    b = pc(desktop=False)
    apply(b, f"{CODE}=yes")
    b.deps["smoke_test_server"] = lambda: ("timeout", "")
    line = "Claude Code on Windows: connected already, but the server check failed (timeout)."
    assert line in said(apply(b, f"{CODE}=yes"))


@pytest.mark.parametrize("answers", [(), (f"{DESKTOP}=no",), (f"{DESKTOP}=config",)])
@pytest.mark.parametrize("desktop", [True, False])
def test_folders_that_were_not_looked_at_are_always_in_the_receipt(pc, answers, desktop):
    b = pc(code=False, desktop=desktop, unseen=[SHARE])
    receipt = said(apply(b, *answers))
    assert receipt.count(f"{SHARE} isn't on a drive of this PC") == 1


def test_also_when_the_server_check_fails(pc):
    b = pc(unseen=[SHARE])
    b.deps["smoke_test_server"] = lambda: ("timeout", "")
    assert SHARE in said(apply(b, f"{DESKTOP}=config"))


def test_a_replacement_that_fails_says_that_the_old_entry_is_gone(pc):
    b = pc(DEBIAN, broken=9)
    receipt = said(apply(b, f"{CODE}={replacing(b)}"))
    assert NAME not in b.run.servers
    assert "entry (Debian, user me, /home/me/emb) is gone" in receipt and "puts one back" in receipt


def test_desktop_goes_through_the_desktop_config_change(pc):
    b = pc(unseen=[SHARE])
    result = apply(b, f"{CODE}=no", f"{DESKTOP}=config")
    assert "desktop-config" in test_apply.waiting_kinds(result) and not b.run.file.exists()


def test_the_claude_step_says_that_the_desktop_change_waits(pc):
    b = pc()
    assert test_apply.told(b, *test_apply.QUIET, f"{DESKTOP}=config")[0] == [
        ("claude", "waiting", "desktop-config")
    ]


def test_the_receipt_says_what_a_desktop_in_place_does_not_cover(pc):
    b = pc(unseen=[SHARE])
    place = Place("Ubuntu-24.04", "tester")
    ours = windows_claude.desktop_entry(b.ctx.repo_root, place, env=b.ctx.env, home=b.ctx.home)
    b.run.file.write_text(json.dumps({"mcpServers": {NAME: ours}}))
    receipt = said(apply(b, f"{DESKTOP}=config"))
    [line] = [one for one in receipt.splitlines() if "already in place" in one and "desktop" in one]
    assert SHARE in line


def test_a_desktop_file_that_cannot_be_read_does_not_fail_the_install(pc):
    b = pc()
    b.run.file.write_text("{broken")
    result = apply(b, f"{DESKTOP}=config")
    assert result["ok"] is True and "Claude Desktop on Windows: not connected. EMB-" in said(result)


def replacing(b):
    [value] = [o["value"] for o in asked(b)[CODE]["options"] if o["value"] != "no"]
    return value


def test_only_a_yes_to_its_question_replaces_another_systems_entry(pc):
    b = pc(DEBIAN)
    value = replacing(b)
    assert "Claude Code on Windows: connected" in said(apply(b, f"{CODE}={value}"))
    assert "Ubuntu-24.04" in b.run.servers[NAME]["args"]


def test_a_plain_yes_leaves_another_systems_entry_alone(pc):
    b = pc(DEBIAN)
    receipt = said(apply(b, f"{CODE}=yes"))
    assert "entry runs the embeddington in Debian, user me" in receipt and b.run.verbs() == []


def test_an_entry_that_changed_after_the_plan_is_left_alone(pc):
    b = pc(DEBIAN)
    doc = doc_of(b)
    answers = plan.parse_answers(doc, [f"{CODE}={replacing(b)}"])
    windows_side.forget()
    b.run.write({"mcpServers": {NAME: spec("/home/me/emb", distro="Fedora")}})
    receipt = said(plan.apply_install(b.ctx, doc, answers, deps=b.deps))
    assert "entry runs the embeddington in Fedora" in receipt and "wasn't about that one" in receipt
    assert "Fedora" in b.run.servers[NAME]["args"] and b.run.verbs() == []


def test_what_it_could_not_do_is_in_the_receipt(pc):
    b = pc(script=True)
    receipt = said(apply(b, f"{CODE}=yes"))
    assert "In Windows, open Command Prompt and run:" in receipt and "claude mcp add" in receipt


@pytest.mark.parametrize(
    "answers, server, there, left",
    [
        ((f"{CODE}=no",), "ok", True, False),
        ((f"{CODE}=yes",), "ok", True, False),
        ((f"{DESKTOP}=no",), "ok", True, True),  # no word about Claude Code
        ((f"{CODE}=yes",), "timeout", True, True),  # a yes that came to nothing
        ((f"{CODE}=no",), "ok", False, True),  # Claude Code is gone, and can come back
    ],
)
def test_what_an_answer_does_to_the_mark_of_a_lost_entry(pc, answers, server, there, left):
    b = pc()
    b.deps["smoke_test_server"] = lambda: (server, "")
    note = windows_claude._taken_out(env=b.ctx.env, home=b.ctx.home)
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("old")
    doc = doc_of(b)
    given = plan.parse_answers(doc, list(answers))
    if not there:
        b.run.windows.facts = b.run.windows.facts.replace("emb-claude ", "emb-was ")
        windows_side.forget()
    plan.apply_install(b.ctx, doc, given, deps=b.deps)
    assert note.exists() is left


# --- an update or a repair of an install that is there ---------------------------------------

OLD = spec("/home/me/old place/emb", user="tester")  # this system and user, and the folder is gone
CODE_LINE, DESKTOP_LINE = "Claude Code on Windows", "Claude Desktop on Windows"


def old_pc(pc, *, code=OLD, desktop=OLD, **how):
    """An install whose entries in Windows are out of date, with the real status of both."""
    b = pc(code, state=test_apply.ALL_GOOD, **how)
    test_apply.make_existing(b)
    if desktop:
        keep(b.run.file, desktop)
    where = {"platform": "wsl2", "env": b.ctx.env, "home": b.ctx.home}
    b.deps["windows_claude_state"] = lambda: windows_claude.state(
        b.run, b.ctx.repo_root, clients={}, **where
    )
    b.deps["refresh_windows_claude"] = lambda on_stop: windows_claude.refresh(
        b.run, b.ctx.repo_root, on_stop=on_stop, **where
    )
    b.deps["ensure_claude_wiring"] = lambda _console: claude_step.WiringResult(
        "present", "verified", "absent"
    )
    b.state = lambda: windows_claude.state(b.run, b.ctx.repo_root, clients={}, **where)
    return b


@pytest.mark.parametrize("mode", ["repair", "update"])
def test_a_repair_mends_our_claude_code_and_names_our_old_claude_desktop(pc, mode):
    b = old_pc(pc)
    before = b.run.file.read_bytes()
    receipt = said(apply(b, f"mode={mode}"))
    assert "yes to that" not in receipt and "not connected" not in receipt
    assert b.run.verbs() == ["remove", "add"] and b.run.file.read_bytes() == before
    [line] = [line for line in receipt.splitlines() if line.startswith(DESKTOP_LINE)]
    assert "out of date" in line and "only with your yes" in line
    assert line.endswith("embeddington propose desktop-config")
    assert (b.state()["code"], b.state()["desktop"]) == ("registered", "out of date")
    if mode == "repair":
        assert f"{CODE_LINE}: its entry was out of date. I repaired it." in receipt


@pytest.mark.parametrize("mode", ["repair", "update"])
@pytest.mark.parametrize("how", [{"broken": 9}, {"script": True}])
def test_a_repair_that_does_not_work_says_what_to_do_once(pc, mode, how):
    b = old_pc(pc, desktop=None, **how)
    receipt = said(apply(b, f"mode={mode}"))
    assert receipt.count("In Windows, open Command Prompt and run:") == 1
    assert "nobody said yes" not in receipt and f"{CODE_LINE}: " not in receipt
    # Claude Desktop has no entry, and nobody asked about it.
    assert f"{DESKTOP_LINE}: not connected yet" in receipt
    if "script" in how:
        assert b.state()["code"] == "out of date"
    else:
        assert b.state()["code"] == "not registered" and "took the old entry" in str(b.state())


def test_a_repair_goes_on_telling_of_an_entry_that_an_earlier_one_lost(pc):
    b = old_pc(pc, code=None, desktop=None)
    note = windows_claude._taken_out(env=b.ctx.env, home=b.ctx.home)
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("old")
    receipt = said(apply(b, "mode=repair"))
    assert "couldn't add the new one" in receipt and f"{CODE_LINE}: " not in receipt
    assert b.run.verbs() == [] and note.exists()


def test_a_repair_with_a_broken_server_leaves_the_entry_and_says_why(pc):
    b = old_pc(pc)
    b.deps["smoke_test_server"] = lambda: ("timeout", "")
    receipt = said(apply(b, "mode=repair"))
    for name in (CODE_LINE, DESKTOP_LINE):
        why = "out of date, and not repaired, because the server check failed (timeout)."
        assert f"{name}: {why} Once the server works, run in" in receipt
    assert b.run.verbs() == [] and b.state()["code"] == "out of date"


def test_a_repair_adds_nothing_and_leaves_somebody_elses(pc):
    b = old_pc(pc, code=DEBIAN, desktop=None)
    receipt = said(apply(b, "mode=repair"))
    assert b.run.verbs() == [] and not b.run.file.exists()
    assert f"{CODE_LINE} and {DESKTOP_LINE}: not connected yet" in receipt
    assert "nobody" not in receipt


def test_a_no_leaves_an_old_entry_to_a_repair_too(pc):
    b = old_pc(pc, desktop=None)
    receipt = said(apply(b, "mode=repair", f"{CODE}=no"))
    assert b.run.verbs() == [] and f"{CODE_LINE}: left as it is, as answered." in receipt


def test_an_install_without_an_answer_names_our_old_entries(pc):
    b = pc(OLD)
    keep(b.run.file, OLD)
    receipt = said(apply(b))
    assert b.run.verbs() == [] and "not connected" not in receipt
    assert f"{CODE_LINE} and {DESKTOP_LINE}: out of date. To repair" in receipt


def test_a_yes_for_one_program_does_not_replace_another(pc):
    """Both are "another program" to a person, and the second one has settings of its own."""
    b = pc({"command": "node", "args": ["a"]})
    doc = doc_of(b)
    answers = plan.parse_answers(doc, [f"{CODE}={replacing(b)}"])
    windows_side.forget()
    b.run.write({"mcpServers": {NAME: {"command": "python", "args": ["b"], "env": {"K": CANARY}}}})
    result = plan.apply_install(b.ctx, doc, answers, deps=b.deps)
    assert b.run.verbs() == [] and "wasn't about that one" in said(result)
    assert CANARY not in json.dumps(result)


def test_a_yes_for_a_program_replaces_it(pc):
    b = pc({"command": "node", "args": ["a"]})
    assert f"{CODE_LINE}: connected" in said(apply(b, f"{CODE}={replacing(b)}"))


def test_a_windows_that_stops_answering_is_said(pc):
    b = pc()
    doc = doc_of(b)
    answers = plan.parse_answers(doc, [f"{CODE}=yes"])
    windows_side.forget()
    b.run.silent()
    receipt = said(plan.apply_install(b.ctx, doc, answers, deps=b.deps))
    assert "Windows didn't answer, so I couldn't look for Claude there." in receipt


@pytest.mark.parametrize("value", ["maybe", "replace:xyz", "replace:"])
def test_no_other_answer_is_taken(pc, value):
    with pytest.raises(SetupError) as exc:
        plan.parse_answers(doc_of(pc()), [f"{CODE}={value}"])
    assert exc.value.code == "EMB-73"


def test_an_answer_kept_for_a_claude_that_is_gone_is_left_out(pc):
    b = pc(code=False, desktop=False)
    b.run.smoke = RunResult(1, "", "")
    result = apply(b, f"{CODE}=yes")
    assert result["ok"] is True and b.run.verbs() == []


def test_in_the_app_a_yes_left_alone_connects(pc, tmp_path):
    """The choices screen gives what it showed, and the run reads that from a file."""
    from installer.tui.install.answers import Answers
    from installer.tui.install.choices import ASKED_BY_INSTALL

    b = pc()
    doc = doc_of(b)
    answers = {question["id"]: question["default"] for question in doc["questions"]}
    shown = {qid for qid in answers if qid.startswith(ASKED_BY_INSTALL)}
    picked = Answers(answers, shown)
    file = tmp_path / "answers.json"
    file.write_text(json.dumps({qid: picked[qid] for qid in picked.given}))
    parsed = plan.parse_answers(doc, path=file)
    result = plan.apply_install(b.ctx, doc, parsed, deps=b.deps)
    assert b.run.adds() == 1 and "desktop-config" in test_apply.waiting_kinds(result)


# --- the read-error card of Claude Desktop's file ---------------------------------------------


def card(b):
    with pytest.raises(SetupError) as exc:
        pending.propose(b.ctx, "desktop-config", {}, why="")
    return exc.value.fix


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read every file")
def test_a_file_that_may_not_be_read_is_not_blamed_on_its_drive(pc):
    b = pc()
    b.run.file.write_text("{}")
    b.run.file.chmod(0)
    fix = card(b)
    assert "drive" not in fix and "quit Claude Desktop" in fix


def test_a_folder_that_linux_does_not_have_is_about_its_drive(pc):
    b = pc()
    b.run.file.parent.rmdir()
    assert "its drive has to be mounted here" in card(b)


@pytest.mark.parametrize("desktop", [True, False])
def test_a_bundle_hides_the_folders_it_did_not_look_at(pc, desktop):
    """From what Windows says, through the real sentence and findings."""
    folders = [r"\\canaryfiles\homes\Canary, Anna\Claude", r"H:\canaryanna\AppData\Roaming\Claude"]
    b = pc(desktop=desktop, unseen=folders)
    rows = findings.findings_to_json(findings.collect_findings(b.ctx))
    said = " ".join(row["value"] for row in rows)
    assert all(folder in said for folder in folders)
    out = bundle.build_bundle(b.ctx)
    assert "canary" not in out.lower()
    # Both folders in the findings, in the status document and in its `claude` block.
    assert out.count(f"<network folder> {windows_side.NOT_ON_A_DRIVE}, so I didn't look") == 6
