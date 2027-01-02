"""Updates, moves, the status and the doctor look after Claude on Windows. Windows is played."""
# ruff: noqa: F811 (`clone` is a fixture from another file)

import io
import json
import os
import shlex
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from consumer import state_paths
from installer import cli, mcp_clients, path_shim, status, windows_claude, windows_side
from installer.claude_step import WiringResult
from installer.engine import bundle, context, levels, personal, progress
from installer.engine.context import EngineContext
from installer.errors import SetupError
from installer.runner import RunResult, TimeoutExpired
from installer.windows_claude import refresh
from tests.installer.test_cli import ALL_GOOD, Recorder, make_deps
from tests.installer.test_windows_claude import CANARY, NAME, PROFILE, keep
from tests.installer.test_windows_offer import (  # noqa: F401
    HERE,
    SHARE,
    Machine,
    _wsl2,
    clone,
    offered,
    theirs,
)
from tests.installer.test_windows_task import linux_user  # noqa: F401 (an autouse fixture)

GONE = "/home/me/old place/embeddington"
SEEN_AT = "2027-01-01T10:00:00+00:00"
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
SETTINGS = rf"{PROFILE}\.claude.json"
PROPOSE = "embeddington propose desktop-config"
CODE, DESKTOP = "Claude Code on Windows", "Claude Desktop on Windows"


def watched_by(monkeypatch, who):
    """Who started the runs from here on: a "person" at a terminal, the "app", "Claude Code".

    Or "a person, in the background", whose run has the app's mark and a progress file as well.
    """
    for name in ("CLAUDECODE", levels.ACTOR_VAR, progress.ENV_VAR):
        monkeypatch.delenv(name, raising=False)
    folder = {"app": "progress", "a person, in the background": "background"}.get(who)
    if folder:
        monkeypatch.setenv(levels.ACTOR_VAR, levels.ACTOR_APP)
        steps = state_paths.resolve_state_dir(os.environ, Path.home()) / folder / "progress.jsonl"
        monkeypatch.setenv(progress.ENV_VAR, str(steps))
    if who == "Claude Code":
        monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(levels, "is_interactive", lambda *_a: who == "person")


@pytest.fixture(autouse=True)
def a_person_watches(monkeypatch):
    watched_by(monkeypatch, "person")


def lost_fix():
    """What to do about an entry that a repair lost: connect it again, or leave it."""
    repair, leave = path_shim.setup_command("--repair"), path_shim.person_command("update")
    return (
        f"To connect {CODE} again, run in your Linux (WSL2) terminal: {repair} "
        f"(if you don't want that, run {leave} there once, and this red mark goes away)"
    )


def ours(folder):
    """The entry an install in ``folder`` has for this system and user."""
    command, *args = windows_claude.words(Path(folder), HERE)
    return {"type": "stdio", "command": command, "args": args, "env": {}}


def paper():
    return Console(file=io.StringIO(), width=100)


def real(run, clone):
    """The production step functions on this machine, which learn of WSL2 by themselves."""
    return cli._production_deps(clone, SimpleNamespace(yes=True), run)


def on_windows(run, clone):
    """The real steps of an update and a move that are about Claude on Windows."""
    steps = real(run, clone)
    return {name: steps[name] for name in ("refresh_windows_claude", "windows_claude_told")}


def update(run, clone, monkeypatch, **deps):
    """An update whose step for Windows is the real one: its exit code, its text, its receipt."""
    monkeypatch.setattr(cli, "_repo_root", lambda: clone)
    console, kept = paper(), []
    steps = make_deps(Recorder(state=ALL_GOOD))
    steps |= on_windows(run, clone)
    args = cli._build_parser().parse_args(["--update", "--yes"])
    code = cli._update_flow(
        console, {**steps, **deps}, args, lambda: pytest.fail("asked"), on_receipt=kept.extend
    )
    return code, console.file.getvalue(), kept


def moved(run, clone, monkeypatch, **deps):
    monkeypatch.setattr(cli, "_repo_root", lambda: clone)
    console = paper()
    steps = make_deps(Recorder(state=ALL_GOOD))
    steps |= on_windows(run, clone)
    code = cli._moved_flow(console, {**steps, **deps})
    return code, console.file.getvalue()


# --- refresh -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "entry, code, added",
    [
        (None, "absent", 0),
        (GONE, "refreshed", 1),
        ("right", "current", 0),
        ("Debian", "other", 0),
        ("anna", "other", 0),
        ("node", "other", 0),
    ],
)
def test_an_update_repairs_only_what_is_ours(tmp_path, clone, entry, code, added):
    entries = {
        "right": ours(clone),
        GONE: ours(GONE),
        "Debian": theirs("Debian", "tester", GONE),
        "anna": theirs("Ubuntu-24.04", "anna", GONE),
        "node": {"command": "node", "args": [CANARY]},
    }
    run = Machine(tmp_path, entries.get(entry))
    assert refresh(run, clone, platform="wsl2").code == code
    assert run.adds() == added and run.verbs() == ["remove", "add"] * added
    if entry:
        assert run.servers[NAME] == (ours(clone) if added else entries[entry])


def test_an_entry_that_goes_before_the_repair_is_not_added(tmp_path, clone, monkeypatch):
    run, look = Machine(tmp_path, ours(GONE)), windows_claude.find

    def then_it_goes(*args, **how):
        found = look(*args, **how)
        run.write({"mcpServers": {}})
        return found

    monkeypatch.setattr(windows_claude, "find", then_it_goes)
    assert refresh(run, clone, platform="wsl2").code == "absent" and run.verbs() == []


def test_an_entry_of_a_claude_code_that_is_gone_is_left_alone(tmp_path, clone):
    run = Machine(tmp_path, ours(GONE), code=False)
    assert refresh(run, clone, platform="wsl2").code == "absent" and run.verbs() == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_nothing_is_asked_where_there_is_no_windows(clone, platform):
    done = refresh(lambda *_a, **_k: pytest.fail("ran something"), clone, platform=platform)
    assert (done.code, done.desktop) == ("absent", "absent")
    assert windows_claude.refresh_lines(done) == []


def test_an_update_reports_desktop_and_never_writes_its_file(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path)
    before = keep(run.file, ours(GONE))
    assert refresh(run, clone, platform="wsl2").desktop == "out-of-date"
    code, said, kept = update(run, clone, monkeypatch)
    assert code == 0 and run.file.read_bytes() == before
    assert list(run.file.parent.iterdir()) == [run.file]
    [line] = [line for line in kept if DESKTOP in line]
    assert "run in your Linux (WSL2) terminal: " in line and line.endswith(PROPOSE)
    assert line in said  # in one piece, to be copied


def test_an_old_desktop_entry_counts_beside_a_folder_without_one(tmp_path, clone):
    """Two kinds of Claude Desktop, and only one of them has our entry."""
    run = Machine(tmp_path)
    other, folder = rf"{PROFILE}\AppData\Local\Packages\Claude_x", tmp_path / "c" / "store"
    folder.mkdir()
    run.drives[other] = folder
    run.windows.facts += windows_line("desktop_dirs", other)
    keep(run.file, ours(GONE))
    assert refresh(run, clone, platform="wsl2").desktop == "out-of-date"
    assert state(run, clone)["desktop"] == "out of date"


def windows_line(name, value):
    return f"emb-{name} {windows_side.to_base64(value)}\r\n"


@pytest.mark.parametrize(
    "entry, came_to",
    [(None, "absent"), ("right", "current"), ("theirs", "other"), ("broken", "unreadable")],
)
def test_what_desktop_has(tmp_path, clone, monkeypatch, entry, came_to):
    run = Machine(tmp_path)
    if entry == "broken":
        run.file.write_text("{")
    else:
        keep(run.file, {"right": ours(clone), "theirs": theirs()}.get(entry))
    assert refresh(run, clone, platform="wsl2").desktop == came_to
    _code, said, _kept = update(run, clone, monkeypatch)
    assert (DESKTOP in said) is (entry == "broken") and PROPOSE not in said


# --- the update ----------------------------------------------------------------------------


def test_an_update_goes_on_when_windows_is_silent(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, ours(GONE)).silent()
    done = refresh(run, clone, platform="wsl2")
    assert (done.code, done.desktop) == ("unknown", "unknown")
    code, _said, kept = update(run, clone, monkeypatch)
    assert code == 0 and run.verbs() == []
    [line] = [line for line in kept if line.startswith("Windows:")]
    assert "Windows didn't answer, so I couldn't check" in line
    assert sum(cmd[0].endswith("powershell.exe") for cmd in run.ran) == 1  # waited for once


def test_a_wslpath_that_hangs_is_waited_for_once(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, ours(GONE))
    hung = []

    def hangs(cmd, **how):
        if cmd[0] == "wslpath":
            hung.append(cmd)
            raise TimeoutExpired("wslpath", 30)
        return run(cmd, **how)

    done = refresh(hangs, clone, platform="wsl2")
    assert (done.code, done.desktop) == ("unknown", "unknown") and len(hung) == 1
    assert run.verbs() == []


@pytest.mark.parametrize("nth", range(1, 8))
@pytest.mark.parametrize("flow", [update, moved])
def test_a_wslpath_that_hangs_during_the_repair(tmp_path, clone, monkeypatch, nth, flow):
    """Before anything was changed, it is a Windows that didn't answer."""
    run, asked = Machine(tmp_path, ours(GONE)), []

    def hangs(cmd, **how):
        if cmd[0] == "wslpath":
            asked.append(cmd)
            if len(asked) == nth:
                raise TimeoutExpired(["wslpath"], 30)
        return run(cmd, **how)

    code, said, *_kept = flow(hangs, clone, monkeypatch)
    if run.verbs():
        # The entry was there before, so this one is right or the person gets the lines.
        fine = f"✓ {CODE}" in said or "I repaired it" in said
        assert fine is not ("In Windows, open Command Prompt" in said)
    else:
        assert code == 0 and "Windows didn't answer, so I couldn't check" in said
        assert "Command Prompt" not in said and "✗" not in said


def test_an_update_says_what_it_repaired(tmp_path, clone, monkeypatch):
    code, said, kept = update(Machine(tmp_path, ours(GONE)), clone, monkeypatch)
    assert code == 0 and "Windows:  Claude Code's entry was out of date. I repaired it." in said
    assert [line for line in kept if "Windows" in line] == [
        "Windows:  Claude Code's entry was out of date. I repaired it."
    ]


def test_an_update_with_nothing_to_repair_says_nothing_of_windows(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, ours(clone))
    keep(run.file, ours(clone))
    assert "Windows" not in update(run, clone, monkeypatch)[1]


def test_an_update_gives_npm_users_the_command(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, ours(GONE), script=True)
    assert refresh(run, clone, platform="wsl2").code == "by-hand"
    code, said, kept = update(run, clone, monkeypatch)
    assert code == 0 and "In Windows, open Command Prompt and run:" in said
    for line in windows_claude.by_hand(clone, HERE):
        assert f"{line}\n" in said and line in kept


def test_a_failed_repair_prints_the_command(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, ours(GONE), broken=9)
    code, said, kept = update(run, clone, monkeypatch)
    assert code == 0 and NAME not in run.servers
    remove, add = windows_claude.by_hand(clone, HERE)
    assert add in kept and remove not in kept and "is gone: I removed it" in said
    # The next update doesn't add one by itself.
    run.broken = 0
    windows_side.forget()
    assert refresh(run, clone, platform="wsl2").code == "absent" and NAME not in run.servers


def test_settings_that_cannot_be_read_are_said_by_an_update(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path)
    run.settings.write_text("{")
    code, said, _kept = update(run, clone, monkeypatch)
    assert code == 0 and f"{CODE}: {SETTINGS} can't be read" in said
    assert run.settings.read_text() == "{"


@pytest.mark.parametrize(
    "verify, asks",
    [("verified", True), ("stack", True), ("deps", False), ("unknown", False), ("not-run", False)],
)
@pytest.mark.parametrize("flow", [update, moved])
def test_windows_is_looked_at_only_with_a_server_that_works(
    tmp_path, clone, monkeypatch, verify, asks, flow
):  # fmt: skip
    run = Machine(tmp_path, ours(GONE))
    wiring = WiringResult("present", verify, "absent")
    flow(run, clone, monkeypatch, ensure_claude_wiring=lambda _c: wiring)
    assert bool(run.ran) is asks and run.adds() == asks


# --- an entry that a repair took out and couldn't add ----------------------------------------


@pytest.fixture
def add_line(clone):
    return windows_claude.by_hand(clone, HERE)[1]


def no_repair(tmp_path):
    """A Windows where the old entry goes and the new one doesn't come."""
    return Machine(tmp_path, ours(GONE), broken=9)


def raises(error):
    def step(*_args, **_how):
        raise error

    return step


def run_out(run, clone, monkeypatch, **deps):
    """An update that a step ends: what is on the screen, and what a program gets."""
    monkeypatch.setattr(cli, "_repo_root", lambda: clone)
    console, kept = paper(), []
    steps = {**make_deps(Recorder(state=ALL_GOOD)), **on_windows(run, clone), **deps}
    args = cli._build_parser().parse_args(["--update", "--yes"])
    with pytest.raises((SetupError, KeyboardInterrupt)):
        cli._update_flow(console, steps, args, None, on_receipt=kept.extend)
    return console.file.getvalue(), kept


def test_a_lost_entry_is_said_once_in_an_update_that_ends_well(
    tmp_path, clone, monkeypatch, add_line
):
    run = no_repair(tmp_path)
    _code, said, kept = update(run, clone, monkeypatch)
    assert said.count(add_line) == kept.count(add_line) == 1
    assert said.index(add_line) < said.index("─ Receipt ─")  # at once
    assert "Windows" not in update(run, clone, monkeypatch)[1]  # told


def test_a_lost_entry_is_said_when_a_later_step_fails(tmp_path, clone, monkeypatch, add_line):
    run = no_repair(tmp_path)
    stop = raises(SetupError("EMB-51", "It broke.", "Mend it."))
    said, kept = run_out(run, clone, monkeypatch, record_install_path=stop)
    assert said.count(add_line) == kept.count(add_line) == 1
    assert "Windows" not in update(run, clone, monkeypatch)[1]  # told


def test_a_lost_entry_is_said_when_somebody_stops_the_run(tmp_path, clone, monkeypatch, add_line):
    """The app's Stop gives a program no document, so the status and the next run say it too."""
    run = no_repair(tmp_path)
    stop = raises(KeyboardInterrupt())
    said, kept = run_out(run, clone, monkeypatch, record_install_path=stop)
    assert said.count(add_line) == 1 and kept == []
    doc = document(run, clone)
    assert doc["claude"]["windows"]["code"] == "not registered"
    gone = "an update took the old entry out and couldn't add the new one"
    assert shown(doc)[CODE] == f"✗ not registered: {gone}"
    [fix] = [line for line in doc["fix"] if CODE in line]
    assert fix == lost_fix()
    assert update(run, clone, monkeypatch)[2].count(add_line) == 1 and run.adds() == 2
    assert "Windows" not in update(run, clone, monkeypatch)[1]
    assert shown(document(run, clone))[CODE] == "– not registered (optional)"


def test_a_lost_entry_is_said_when_the_repair_itself_is_stopped(
    tmp_path, clone, monkeypatch, add_line
):
    run = Machine(tmp_path, ours(GONE))
    run.before_add = raises(KeyboardInterrupt())
    said, _kept = run_out(run, clone, monkeypatch)
    assert NAME not in run.servers and said.count(add_line) == 1
    assert update(run, clone, monkeypatch)[2].count(add_line) == 1


def is_red(run, clone, monkeypatch):
    """Whether the status and the doctor both show the lost entry, with the way out."""
    doc = document(run, clone)
    red = shown(doc)[CODE].startswith("✗ not registered: ")
    assert any(lost_fix() in line for line in doc["fix"]) is red
    ok, said = checked(run, clone, monkeypatch)[0][CODE]
    assert (ok is False and lost_fix() in said) is red
    return red


@pytest.mark.parametrize("watching", ["person", "app"])
def test_an_entry_that_the_nightly_lost_stays_red_until_somebody_was_told(
    tmp_path, clone, monkeypatch, add_line, watching
):
    run = no_repair(tmp_path)
    watched_by(monkeypatch, "nobody")
    for _night in range(2):
        code, _said, kept = update(run, clone, monkeypatch)
        assert code == 0 and kept.count(add_line) == 1  # its log has them
        assert is_red(run, clone, monkeypatch)
    watched_by(monkeypatch, watching)
    assert update(run, clone, monkeypatch)[2].count(add_line) == 1
    assert not is_red(run, clone, monkeypatch)
    assert shown(document(run, clone))[CODE] == "– not registered (optional)"
    assert "Windows" not in update(run, clone, monkeypatch)[1]
    assert run.adds() == 2  # both in the first night: nothing connects by itself after that


@pytest.mark.parametrize("who", ["nobody", "Claude Code", "a person, in the background"])
@pytest.mark.parametrize("how", ["ends well", "a later step fails", "a move"])
def test_a_run_that_no_person_watches_tells_nobody(tmp_path, clone, monkeypatch, who, how):
    run = no_repair(tmp_path)
    watched_by(monkeypatch, who)
    if how == "a later step fails":
        stop = raises(SetupError("EMB-51", "It broke.", "Mend it."))
        run_out(run, clone, monkeypatch, record_install_path=stop)
    else:
        (moved if how == "a move" else update)(run, clone, monkeypatch)
    assert is_red(run, clone, monkeypatch)


def test_a_move_that_a_person_watches_has_told_them(tmp_path, clone, monkeypatch):
    run = no_repair(tmp_path)
    moved(run, clone, monkeypatch)
    assert not is_red(run, clone, monkeypatch)


def lost_at_night(run, clone, monkeypatch):
    """The nightly update loses the entry. After it a person is at the terminal."""
    watched_by(monkeypatch, "nobody")
    update(run, clone, monkeypatch)
    watched_by(monkeypatch, "person")
    assert is_red(run, clone, monkeypatch)


@pytest.mark.parametrize("how", ["silent", "broken settings"])
@pytest.mark.parametrize("flow", [update, moved])
def test_a_watched_run_that_did_not_print_the_lines_tells_nobody(
    tmp_path, clone, monkeypatch, add_line, flow, how
):
    run = no_repair(tmp_path)
    lost_at_night(run, clone, monkeypatch)
    windows_side.forget()
    with monkeypatch.context() as now:
        if how == "silent":
            now.setattr(run.windows, "answer", TimeoutExpired(["powershell.exe"], 30))
        else:
            now.setattr(windows_claude, "code_entry", unreadable)
        assert add_line not in flow(run, clone, monkeypatch)[1]
    windows_side.forget()
    assert is_red(run, clone, monkeypatch)


def unreadable(*_args, **_where):
    return windows_claude.Entry(windows_claude.UNREADABLE, False, "a file can't be read")


@pytest.mark.parametrize("answer", ["n", "y"])
@pytest.mark.parametrize("repaired", [True, False])
def test_an_answer_to_the_installers_question_clears_the_mark(
    tmp_path, clone, monkeypatch, answer, repaired
):
    run = no_repair(tmp_path)
    lost_at_night(run, clone, monkeypatch)
    run.broken = 0 if repaired else 9
    _got, said = offered(run, clone, answer, "n")
    connected = answer == "y" and repaired
    assert (NAME in run.servers) is connected
    assert ("Command Prompt" in said) is (answer == "y" and not repaired)
    run.write({"mcpServers": {}})  # a person takes it out themselves, before any update
    assert not is_red(run, clone, monkeypatch)


def test_a_question_that_is_stopped_leaves_the_mark(tmp_path, clone, monkeypatch):
    run = no_repair(tmp_path)
    lost_at_night(run, clone, monkeypatch)
    how = {"platform": "wsl2", "now": NOW, "input_fn": raises(KeyboardInterrupt())}
    with pytest.raises(KeyboardInterrupt):
        windows_claude.offer(paper(), run, clone, **how)
    assert is_red(run, clone, monkeypatch)


def test_an_entry_that_was_repaired_is_not_called_lost_later(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, ours(GONE))
    watched_by(monkeypatch, "nobody")
    update(run, clone, monkeypatch)
    assert run.servers[NAME] == ours(clone)
    run.write({"mcpServers": {}})  # a person takes it out themselves, before any other run
    assert not is_red(run, clone, monkeypatch)


def test_an_entry_that_the_nightly_lost_and_that_is_back_is_not_red(tmp_path, clone, monkeypatch):
    run = no_repair(tmp_path)
    watched_by(monkeypatch, "nobody")
    update(run, clone, monkeypatch)
    run.write({"mcpServers": {NAME: ours(clone)}})
    assert shown(document(run, clone))[CODE] == "✓ registered"
    update(run, clone, monkeypatch)
    run.write({"mcpServers": {}})
    assert not is_red(run, clone, monkeypatch)


def test_an_entry_that_came_back_is_not_called_lost(tmp_path, clone, monkeypatch):
    run = no_repair(tmp_path)
    run_out(run, clone, monkeypatch, record_install_path=raises(KeyboardInterrupt()))
    run.write({"mcpServers": {NAME: ours(clone)}})
    assert shown(document(run, clone))[CODE] == "✓ registered"
    assert "Windows" not in update(run, clone, monkeypatch)[1]
    run.write({"mcpServers": {}})  # and a person takes it out themselves
    assert "Windows" not in update(run, clone, monkeypatch)[1]


def test_a_move_that_is_stopped_has_said_what_is_lost(tmp_path, clone, monkeypatch, add_line):
    monkeypatch.setattr(cli, "_repo_root", lambda: clone)
    run, console = no_repair(tmp_path), paper()
    steps = {**make_deps(Recorder(state=ALL_GOOD)), **on_windows(run, clone)}
    with pytest.raises(KeyboardInterrupt):
        cli._moved_flow(console, {**steps, "write_shim": raises(KeyboardInterrupt())})
    assert console.file.getvalue().count(add_line) == 1


# --- what an update doesn't repeat every night -----------------------------------------------


def test_only_a_move_says_that_windows_cannot_be_asked(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, ours(GONE))
    run.windows.answer = RunResult(127, "", "command not found")
    assert "Windows" not in update(run, clone, monkeypatch)[1]
    code, said = moved(run, clone, monkeypatch)
    assert code == 0 and "Linux can't start Windows programs here, so I couldn't check" in said


def test_only_a_move_names_a_folder_that_was_not_looked_at(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, desktop=False, unseen=[SHARE])
    assert SHARE not in update(run, clone, monkeypatch)[1]
    code, said = moved(run, clone, monkeypatch)
    line = f"{DESKTOP}: {SHARE} isn't on a drive of this PC, so I didn't look there.\n"
    assert code == 0 and said.count(line) == 1


# --- a move --------------------------------------------------------------------------------


def no_claude_inside(_console):
    return WiringResult("present", "verified", "absent")


def test_a_move_repairs_claude_on_windows(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, ours(GONE))
    before = keep(run.file, ours(GONE))
    code, said = moved(run, clone, monkeypatch, ensure_claude_wiring=no_claude_inside)
    assert code == 0 and run.servers[NAME] == ours(clone)
    assert f"✓ {CODE} uses the new folder" in said and "✓ Claude Code uses" not in said
    command = shlex.quote(str(clone / ".venv" / "bin" / "embeddington"))
    assert f"terminal: {command} propose desktop-config\n" in said
    assert run.file.read_bytes() == before


def test_a_move_with_a_claude_code_from_npm_shows_the_lines(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, ours(GONE), script=True)
    code, said = moved(run, clone, monkeypatch)
    assert code == 3 and f"✗ {CODE} couldn't be pointed at the new folder" in said
    for line in windows_claude.by_hand(clone, HERE):
        assert f"{line}\n" in said
    assert "To try again" not in said  # an update couldn't do it either


def test_a_move_with_a_silent_windows_says_so_and_is_no_failure(tmp_path, clone, monkeypatch):
    code, said = moved(Machine(tmp_path, ours(GONE)).silent(), clone, monkeypatch)
    assert code == 0 and "Windows didn't answer, so I couldn't check" in said and "✗" not in said
    command = shlex.quote(str(clone / ".venv" / "bin" / "embeddington"))
    later = "If you use Claude on Windows, run this later in your Linux (WSL2) terminal: "
    assert f"{later}{command} update\n" in said


def test_a_move_where_more_than_windows_failed_keeps_its_own_code(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, ours(GONE), script=True)
    code, said = moved(run, clone, monkeypatch, write_shim=lambda: "failed")
    assert code == 1 and "To try again, run: " in said


# --- the status ----------------------------------------------------------------------------


def document(run, clone):
    """The status document, as the command, the app and the bundle get it."""
    ctx = EngineContext.production(clone)
    assert ctx.platform == "wsl2"
    return bundle.status_document(with_run(ctx, run))


def with_run(ctx, run):
    return replace(ctx, run=run, env=dict(os.environ))


def state(run, clone):
    return document(run, clone)["claude"]["windows"]


def shown(doc, now=NOW):
    """What ``status`` prints about Claude on Windows, by its name."""
    console = Console(file=io.StringIO(), width=100)
    status.render_status(console, doc, now=now)
    lines = [line.strip() for line in console.file.getvalue().splitlines()]
    found = {}
    for name in (CODE, DESKTOP):
        said = [line for line in lines if line.startswith(f"{name}:")]
        if said:
            [line] = said
            found[name] = line.removeprefix(f"{name}: ")
    return found


def connects(folder, at=SEEN_AT):
    """Claude Desktop reached the server in ``folder``, as the server itself writes it down."""
    server = None if folder is None else str(folder)
    mcp_clients.record_client("claude-ai", "1", server=server, now=datetime.fromisoformat(at))


def test_the_status_document_has_the_windows_part(tmp_path, clone):
    run = Machine(tmp_path, ours(clone))
    keep(run.file, ours(clone))
    doc = document(run, clone)
    assert doc["claude"]["windows"]["code"] == "registered"
    assert doc["claude"]["windows"]["desktop"] == "registered"
    assert shown(doc)[CODE] == "✓ registered" and json.dumps(doc)
    assert not any("Windows" in line for line in doc["fix"]) and "unavailable" not in doc


def test_desktop_says_when_it_last_connected(tmp_path, clone):
    run = Machine(tmp_path)
    keep(run.file, ours(clone))
    assert shown(document(run, clone))[DESKTOP] == "✓ registered, never connected"
    connects(clone)
    doc = document(run, clone)
    assert doc["claude"]["windows"]["desktop"] == f"connected {SEEN_AT}"
    assert shown(doc)[DESKTOP] == "✓ connected 2 h ago"


def test_a_connection_without_a_server_in_the_record_is_not_claimed(tmp_path, clone):
    run = Machine(tmp_path)
    keep(run.file, ours(clone))
    connects(None)
    line = shown(document(run, clone))[DESKTOP]
    assert line == "✓ connected 2 h ago, but I can't tell to which embeddington"


def test_an_old_connection_doesnt_hide_an_entry_that_is_gone(tmp_path, clone):
    connects(clone)
    assert state(Machine(tmp_path), clone)["desktop"] == "not registered"


@pytest.mark.parametrize("which", ["code", "desktop"])
def test_settings_that_cannot_be_read_are_named(tmp_path, clone, which):
    run = Machine(tmp_path)
    path = run.settings if which == "code" else run.file
    path.write_text("{")
    doc = document(run, clone)
    assert doc["claude"]["windows"][which] == "can't be read"
    line = shown(doc)[CODE if which == "code" else DESKTOP]
    assert line.startswith("? ") and "can't be read" in line
    assert (SETTINGS if which == "code" else str(path)) in line


def test_not_registered_is_a_choice_not_a_fault(tmp_path, clone):
    doc = document(Machine(tmp_path), clone)
    assert doc["claude"]["windows"] == {"code": "not registered", "desktop": "not registered"}
    assert shown(doc) == dict.fromkeys((CODE, DESKTOP), "– not registered (optional)")
    fix = [line for line in doc["fix"] if "Windows" in line]
    assert len(fix) == 2 and all("run in your Linux (WSL2) terminal: " in line for line in fix)
    assert fix[0].endswith("embeddington-setup --repair")
    assert fix[1].endswith("embeddington-setup --desktop")


def test_what_isnt_installed_has_no_line(tmp_path, clone):
    doc = document(Machine(tmp_path, code=False, desktop=False), clone)
    assert doc["claude"]["windows"] == {"code": "not installed", "desktop": "not installed"}
    assert shown(doc) == {} and not any("Windows" in line for line in doc["fix"])


def test_an_old_entry_of_ours_is_red_and_says_what_repairs_it(tmp_path, clone):
    run = Machine(tmp_path, ours(GONE))
    keep(run.file, ours(GONE))
    doc = document(run, clone)
    says = f"Ubuntu-24.04, user tester, {GONE}"
    assert shown(doc) == dict.fromkeys((CODE, DESKTOP), f"✗ out of date: it runs {says}")
    fix = [line for line in doc["fix"] if "Windows" in line]
    assert fix[0].endswith("embeddington update") and fix[1].endswith(PROPOSE)


def test_an_old_entry_that_only_a_person_can_repair(tmp_path, clone):
    """Claude Code from npm: an update would change nothing."""
    doc = document(Machine(tmp_path, ours(GONE), script=True), clone)
    [fix] = [line for line in doc["fix"] if CODE in line]
    assert "two lines" in fix and "run in your Linux (WSL2) terminal: " in fix
    assert fix.endswith("embeddington-setup --repair") and "update" not in fix


def test_another_install_is_named_and_is_no_fault(tmp_path, clone):
    run = Machine(tmp_path, theirs(folder="/home/me/[red]x"))
    keep(run.file, {"command": "node", "args": [CANARY]})
    doc = document(run, clone)
    assert doc["claude"]["windows"]["code"] == doc["claude"]["windows"]["desktop"]
    assert doc["claude"]["windows"]["code"] == "another install"
    assert shown(doc) == {
        CODE: "– another install: Ubuntu-22.04, user me, /home/me/[red]x",
        DESKTOP: f"– another program has the name {NAME}",
    }
    assert CANARY not in json.dumps(doc) and not any("Windows" in line for line in doc["fix"])


@pytest.mark.parametrize("how", ["hangs", "interop off"])
def test_status_says_unknown_and_why(tmp_path, clone, how):
    run = Machine(tmp_path, ours(clone))
    if how == "hangs":
        run.silent()
        word, why = "unknown", "Windows didn't answer"
    else:
        run.windows.answer = RunResult(127, "", "command not found")
        word = "can't be asked"
        why = "Linux can't start Windows programs here, or the Windows drive isn't at /mnt/c"
    doc = document(run, clone)
    windows = doc["claude"]["windows"]
    assert windows["code"] == windows["desktop"] == word
    assert shown(doc) == dict.fromkeys((CODE, DESKTOP), f"? {word}: {why}")
    if how == "hangs":
        card = doc["unavailable"]["updates"]
        assert card["summary"] == "Windows didn't answer within 30 seconds."
    assert sum(cmd[0].endswith("powershell.exe") for cmd in run.ran) <= 2


@pytest.mark.parametrize("desktop", [True, False])
def test_a_folder_that_was_not_looked_at_is_named(tmp_path, clone, desktop):
    run = Machine(tmp_path, desktop=desktop, unseen=[SHARE])
    doc = document(run, clone)
    windows = doc["claude"]["windows"]
    assert windows["desktop"] == ("not registered" if desktop else "unknown")
    assert windows["desktop_unseen"] == [
        f"{SHARE} isn't on a drive of this PC, so I didn't look there"
    ]
    console = Console(file=io.StringIO(), width=100)
    status.render_status(console, doc)
    assert f"{windows['desktop_unseen'][0]}.\n" in console.file.getvalue()
    assert shown(doc)[DESKTOP] == ("– not registered (optional)" if desktop else "? unknown")


def test_a_desktop_in_a_folder_nobody_looked_at_is_connected_when_it_connects(tmp_path, clone):
    connects(clone)
    doc = document(Machine(tmp_path, desktop=False, unseen=[SHARE]), clone)
    assert shown(doc)[DESKTOP] == "✓ connected 2 h ago"
    assert SHARE in doc["claude"]["windows"]["desktop_unseen"][0]


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_status_has_no_windows_part_on_linux_and_mac(tmp_path, clone, monkeypatch, platform):
    monkeypatch.setattr(context, "this_platform", lambda: platform)
    ctx = with_run(EngineContext.production(clone), Machine(tmp_path))
    doc = bundle.status_document(ctx)
    assert "windows" not in doc["claude"] and shown(doc) == {}


def test_the_status_learns_of_wsl2_by_itself(tmp_path, clone):
    """A caller that names no platform: `sys.platform` says "linux" here."""
    run = Machine(tmp_path, ours(clone))
    doc = status.collect_status(make_deps(Recorder(state=ALL_GOOD)), run=run, repo_root=clone)
    assert doc["claude"]["windows"]["code"] == "registered"


def test_a_bundle_hides_who_the_entries_and_the_folder_name(tmp_path, clone):
    run = Machine(
        tmp_path,
        theirs(user="canaryanna", folder="/home/canaryanna/emb"),
        desktop=False,
        unseen=[r"\\canaryserver\canarybob\Claude", r"H:\canarybob\Claude"],
    )
    ctx = with_run(EngineContext.production(clone), run)
    assert "canaryanna" in json.dumps(bundle.status_document(ctx))
    out = bundle.build_bundle(ctx)
    assert "another install" in out and "isn't on a drive of this PC" in out
    assert "canary" not in out.replace(CANARY, "")
    who = personal.person(ctx)
    assert bundle._hide_person(out, who) == out


# --- the doctor ----------------------------------------------------------------------------


def checked(run, clone, monkeypatch):
    """The doctor's rows about Claude on Windows: ``{name: (ok, detail)}``, and its verdict."""
    monkeypatch.setattr(cli, "_repo_root", lambda: clone)
    steps = make_deps(Recorder(state=ALL_GOOD))
    steps["windows_claude_state"] = real(run, clone)["windows_claude_state"]
    _results, rows, healthy = cli._doctor_rows(steps)
    return {name: (ok, said) for name, ok, said in rows if "Windows" in name}, healthy


def test_the_doctor_marks_red_only_a_wrong_entry_of_ours(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, ours(GONE))
    keep(run.file, theirs())
    rows, healthy = checked(run, clone, monkeypatch)
    assert rows[CODE][0] is False and "embeddington update" in rows[CODE][1]
    assert rows[DESKTOP] == (True, "another install: Ubuntu-22.04, user me, /home/me/emb")
    assert healthy  # advisory, like every row about Claude


def test_the_doctor_calls_a_missing_entry_optional(tmp_path, clone, monkeypatch):
    rows, _ = checked(Machine(tmp_path, desktop=False), clone, monkeypatch)
    [(name, (ok, said))] = rows.items()
    assert name == CODE and ok is True and said.startswith("not registered (optional). To ")


def test_the_doctor_doesnt_know_what_windows_did_not_say(tmp_path, clone, monkeypatch):
    rows, healthy = checked(Machine(tmp_path).silent(), clone, monkeypatch)
    assert rows == dict.fromkeys((CODE, DESKTOP), (None, "unknown: Windows didn't answer"))
    assert healthy


def test_the_doctor_names_a_folder_it_did_not_look_at(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, code=False, desktop=False, unseen=[SHARE])
    rows, _ = checked(run, clone, monkeypatch)
    assert rows[DESKTOP][0] is None and SHARE in rows[DESKTOP][1]


def test_the_doctor_prints_brackets_as_they_are(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, theirs(folder="/home/me/[red]x"), desktop=False)
    monkeypatch.setattr(cli, "_repo_root", lambda: clone)
    steps = make_deps(Recorder(state=ALL_GOOD))
    steps["windows_claude_state"] = real(run, clone)["windows_claude_state"]
    console = Console(file=io.StringIO(), width=300)
    assert cli._doctor(console, steps) == 0
    assert "/home/me/[red]x" in console.file.getvalue()


def test_the_doctor_has_no_rows_on_linux(tmp_path, clone, monkeypatch):
    monkeypatch.setattr(context, "this_platform", lambda: "linux")
    assert checked(Machine(tmp_path, ours(GONE)), clone, monkeypatch)[0] == {}


def test_an_entry_that_waits_as_long_as_before_is_ours_but_old(tmp_path, clone, monkeypatch):
    """Claude Code's is repaired by an update, and Claude Desktop's only reported."""
    old = ours(clone)
    old["args"].remove("EMBEDDINGTON_STARTUP_DEADLINE=5")
    run = Machine(tmp_path, entry=old)
    run.file.write_text(json.dumps({"mcpServers": {NAME: old}}))
    before = run.file.read_bytes()
    found = windows_claude.find(run, windows_side.look(run, platform="wsl2"), clone)
    assert [(one.entry.whose, one.entry.right) for one in found] == [("ours", False)] * 2
    doc = state(run, clone)
    assert (doc["code"], doc["desktop"]) == ("out of date", "out of date")
    code, said, _kept = update(run, clone, monkeypatch)
    assert code == 0 and run.servers[NAME]["args"] == ours(clone)["args"]
    assert f"{DESKTOP} has an old {NAME} entry" in said and PROPOSE in said
    assert run.file.read_bytes() == before
