"""An uninstall in WSL2 takes our entries out of Claude on Windows. Windows is played."""
# ruff: noqa: F811 (`clone` is a fixture from another file)

import io
import json
import os
import tempfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from installer import cli, uninstall, windows_claude, windows_side
from installer.engine.context import EngineContext
from installer.runner import RunResult, TimeoutExpired
from installer.windows_side import Place
from tests.installer.test_windows_claude import CANARY, NAME, PROFILE, keep
from tests.installer.test_windows_offer import (  # noqa: F401
    DESKTOP_DIR,
    HERE,
    SHARE,
    Machine,
    _wsl2,
    theirs,
)
from tests.installer.test_windows_task import ENV, NO_POWERSHELL, linux_user  # noqa: F401
from tests.installer.uninstall_box import Box

CODE, DESKTOP = "windows-claude-code", "windows-claude-desktop"
ASK_CODE = "from Claude Code on Windows?"
ASK_DESKTOP = f"Take {NAME} out of Claude Desktop on Windows?"
REMOVE = f"claude mcp remove {NAME} -s user"
MAY = "Claude on Windows may still have"
GONE = "/home/me/old place/embeddington"
CLONE = "the clone"
FILE_THERE = rf"{DESKTOP_DIR}\claude_desktop_config.json"
UNREGISTER = "  wsl --unregister Ubuntu-24.04"
NOWHERE = "leads nowhere now"
TAKEN_OUT = "windows_claude_taken_out"

# The real steps of the commands. `nothing_real` refuses them from here on.
PRODUCTION = cli._production_deps
WITH_DATA = {
    "docker compose ps": RunResult(0, "qdrant\narango\nembed\n", ""),
    "docker compose down": RunResult(0, "", ""),
    "docker volume rm": RunResult(0, "", ""),
}

pytestmark = pytest.mark.usefixtures("nothing_real")


def ours(folder):
    """The entry of an install in ``folder``, for this system and user."""
    command, *args = windows_claude.words(Path(folder), HERE, env={}, home="/home/me")
    return {"type": "stdio", "command": command, "args": args, "env": {}}


class Pc(Box):
    """The made-up machine of the other uninstall tests, in a WSL2 with Windows around it.

    Attributes:
        windows: The `Machine` that plays Windows and its Claudes.
        linux: The `StrictRun` for everything else.
    """

    def __init__(self, folder, answers=None, **windows):
        super().__init__(folder / "box", WITH_DATA | (answers or {}))
        self.windows, self.linux = Machine(folder, **windows), self.run

        def run(cmd, **how):
            there = str(cmd[0]) == "wslpath" or str(cmd[0]).endswith(".exe")
            return (self.windows if there else self.linux)(cmd, **how)

        self.run = run

    def where(self, platform="wsl2"):
        where = super().where(platform)
        where["env"] |= ENV
        return where

    def survey(self):
        return uninstall.survey(self.run, self.repo, **self.where())

    def connect(self, code=True, desktop=True):
        """Put our entries into Windows, beside somebody else's."""
        if code:
            self.windows.write(
                {"mcpServers": {"other": {"command": CANARY}, NAME: ours(self.repo)}}
            )
        if desktop:
            keep(self.windows.file, ours(self.repo))
        return self

    def go(self, yes=(), *, unattended=False, really=False, meanwhile=None, platform="wsl2"):
        """An uninstall with a yes to the questions that have one of ``yes``. What it said.

        ``meanwhile`` is called while the first of those questions is open.
        """
        console, left = Console(file=io.StringIO(), width=300), [meanwhile]

        def read():
            asked = console.file.getvalue().splitlines()[-1]
            if "Delete the clone" in console.file.getvalue()[-400:] and CLONE in yes:
                return "delete"
            if not any(part in asked for part in yes):
                return "n"
            if left[0]:
                left.pop(0)()
                left.append(None)
            return "y"

        assert self.uninstall(console, unattended, really, read, platform) == 0
        assert self.linux.strangers == []
        said = console.file.getvalue() + "".join(f"{row}\n" for row in self.farewell)
        assert CANARY not in said
        return said


@pytest.fixture
def pc(tmp_path):
    return Pc(tmp_path).connect()


def line(said, start):
    return next(row for row in said.splitlines() if row.strip().startswith(start))


def keys(found):
    return [item.key for item in found.items]


def backups(pc):
    return list(pc.windows.file.parent.glob("*.embeddington-backup-*"))


# --- the list and the questions ------------------------------------------------------------


def test_both_entries_are_listed_and_go_after_a_yes(pc):
    before = pc.windows.file.read_bytes()
    said = pc.go([ASK_CODE, ASK_DESKTOP])
    assert NAME not in pc.windows.servers and "other" in pc.windows.servers
    assert pc.windows.desktop_entry() is None
    assert "other" in json.loads(pc.windows.file.read_text())["mcpServers"]
    [backup] = backups(pc)
    assert backup.read_bytes() == before and rf"{DESKTOP_DIR}\{backup.name}" in said
    assert "If Claude Desktop is open, quit it completely" in said
    removed = line(said, "Removed:")
    assert CODE in removed and DESKTOP in removed and "still has" not in said
    listed = said.split("Remove the")[0]
    assert f"{NAME} in Claude Code on Windows  (Ubuntu-24.04, user tester, {pc.repo})" in listed
    assert FILE_THERE in listed and str(pc.windows.file) not in said


def test_they_come_right_after_the_registration_in_linux(tmp_path):
    pc = Pc(tmp_path, {"claude mcp get": RunResult(0, "here", "")}).connect()
    found = pc.survey()
    at = keys(found).index("mcp-registration")
    assert keys(found)[at + 1 : at + 3] == [CODE, DESKTOP]
    assert [item.kind for item in found.items[at + 1 : at + 3]] == ["safe", "safe"]
    said = pc.go()
    questions = ["Claude MCP registration (embeddington-local)?", ASK_CODE, ASK_DESKTOP, "Stop and"]
    places = [said.index(question) for question in questions]
    assert places == sorted(places)


def test_enter_and_no_change_nothing(pc):
    files = pc.windows.settings.read_bytes(), pc.windows.file.read_bytes()
    said = pc.go()
    assert (pc.windows.settings.read_bytes(), pc.windows.file.read_bytes()) == files
    assert pc.windows.verbs() == [] and backups(pc) == []
    assert CODE in line(said, "Kept:") and DESKTOP in line(said, "Kept:")
    assert "[y/N]" in line(said, "Remove the embeddington-local entry (Ubuntu")


def test_the_file_is_named_before_the_question_about_it(pc):
    said = pc.go()
    before = said.split(ASK_DESKTOP)[0].split(ASK_CODE)[1]
    assert FILE_THERE in before and "copy" in before


def test_an_entry_whose_folder_is_gone_is_ours_too(tmp_path):
    pc = Pc(tmp_path, entry=ours(GONE))
    keep(pc.windows.file, ours(GONE))
    assert {CODE, DESKTOP} <= set(keys(pc.survey()))


def test_unattended_removes_claude_codes_entry_and_prints_desktops_steps(pc):
    before = pc.windows.file.read_bytes()
    said = pc.go(unattended=True)
    assert NAME not in pc.windows.servers and CODE in line(said, "Removed:")
    assert pc.windows.file.read_bytes() == before and backups(pc) == []
    assert DESKTOP in line(said, "Kept:")
    steps = said.split("Claude Desktop on Windows still has embeddington.")[1]
    assert rf"{DESKTOP_DIR}\claude_desktop_config.json" in steps
    assert f'"{NAME}"' in steps and "mcpServers" in steps


def test_unattended_with_the_data_says_it_before_the_clone_goes(pc):
    said = pc.go(unattended=True, really=True)
    assert str(pc.repo) in pc.deleted
    assert said.index("Claude Desktop on Windows still has") < said.index("Handing off to")


@pytest.mark.parametrize("system", [("Debian", "tester"), ("Ubuntu-24.04", "anna")])
@pytest.mark.parametrize("where", ["here", GONE])
def test_another_systems_entries_are_not_listed(tmp_path, system, where):
    pc = Pc(tmp_path)
    entry = theirs(*system, pc.repo if where == "here" else where)
    pc.windows.write({"mcpServers": {NAME: entry}})
    before = keep(pc.windows.file, entry)
    assert not any(key.startswith("windows") for key in keys(pc.survey()))
    said = pc.go(unattended=True)
    assert pc.windows.servers == {NAME: entry} and pc.windows.file.read_bytes() == before
    assert "on Windows" not in said and pc.windows.verbs() == []


def test_an_entry_that_changes_while_the_question_is_open_stays(pc):
    other = theirs("Debian")

    def changes():
        pc.windows.write({"mcpServers": {NAME: other}})
        keep(pc.windows.file, other)

    said = pc.go([ASK_CODE, ASK_DESKTOP], meanwhile=changes)
    assert pc.windows.servers == {NAME: other} and pc.windows.desktop_entry() == other
    assert pc.windows.verbs() == [] and backups(pc) == []
    assert said.count("has changed meanwhile, so I left it alone") == 2
    assert CODE in line(said, "Kept:") and DESKTOP in line(said, "Kept:")
    assert "windows" not in line(said, "Removed:")


def test_a_file_that_wasnt_shown_stays(tmp_path):
    """Our entry came to a second file while the question was open."""
    store = rf"{PROFILE}\AppData\Local\Packages\Claude_x\LocalCache\Roaming\Claude"
    pc = Pc(tmp_path, code=False)
    folder = tmp_path / "c" / "store"
    folder.mkdir()
    pc.windows.drives[store] = folder
    both = windows_side_facts(desktop_dirs=[DESKTOP_DIR, store])
    pc.windows.windows.facts = both
    pc.connect(code=False)
    second = folder / pc.windows.file.name
    said = pc.go([ASK_DESKTOP], meanwhile=lambda: keep(second, ours(pc.repo)))
    assert pc.windows.desktop_entry() is None
    assert NAME in json.loads(second.read_text())["mcpServers"] and str(second) not in said


def windows_side_facts(**facts):
    """The lines that Windows answers with, for a PC with these facts."""
    from tests.installer.test_windows_side import windows

    return windows(profile=PROFILE, **facts).facts


# --- what couldn't be looked at ------------------------------------------------------------


def not_seen(pc, why):
    if why == "silent":
        pc.windows.silent()
    elif why == "no-windows":
        pc.windows.windows.answer = NO_POWERSHELL
    else:
        pc.windows.settings.write_text("{broken")
        pc.windows.file.write_text("{broken")


@pytest.mark.parametrize(
    "why, reasons",
    [
        ("silent", ["Windows didn't answer"]),
        ("no-windows", ["Linux can't start Windows programs here"]),
        (
            "unreadable",
            [r".claude.json can't be read", DESKTOP_DIR + r"\claude_desktop_config.json "],
        ),
    ],
)
def test_what_could_not_be_looked_at_is_said_with_the_reason(pc, why, reasons):
    not_seen(pc, why)
    lines = [text for text in pc.survey().unseen if MAY in text]
    assert len(lines) == len(reasons)
    for text, reason in zip(lines, reasons, strict=True):
        assert reason in text and NAME in text and HERE.distro in text
    said = pc.go(unattended=True)
    assert all(text in said for text in lines)  # whole, so that the command can be copied
    assert "containers" in line(said, "Removed:") and "windows" not in line(said, "Removed:")


def test_a_windows_that_goes_silent_while_the_files_are_read_is_no_broken_file(pc):
    there = pc.run

    def run(cmd, **how):
        if cmd[:2] == ["wslpath", "-u"]:
            raise TimeoutExpired(cmd, 30)
        return there(cmd, **how)

    pc.run = run
    [text] = [text for text in pc.survey().unseen if MAY in text]
    assert "Windows didn't answer" in text and "can't be read" not in text


def test_a_silent_windows_is_waited_for_once(pc):
    pc.windows.silent()
    pc.survey()
    assert len(pc.windows.windows.calls) == 1


def test_it_comes_before_what_is_said_of_the_task(pc):
    pc.windows.silent()
    first, last = pc.survey().unseen
    assert MAY in first and "Task Scheduler" in last


def test_a_folder_that_isnt_on_a_drive_is_said_with_what_to_do(tmp_path):
    pc = Pc(tmp_path, unseen=[SHARE]).connect()
    [text] = pc.survey().unseen
    assert MAY in text and SHARE in text and windows_side.NOT_ON_A_DRIVE in text
    assert "claude_desktop_config.json" in text and HERE.distro in text
    assert {CODE, DESKTOP} <= set(keys(pc.survey()))


def test_the_nightly_update_is_gone_though_claude_wasnt_seen(tmp_path, monkeypatch):
    """What is known of the schedule doesn't depend on Claude's settings."""
    pc = Pc(tmp_path, {"docker volume ls -q": RunResult(1, "", "off")})
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # the new crontab is written there
    cron = "0 6 * * * /emb/.venv/bin/embeddington-setup --update --yes\n"
    pc.linux.answers["crontab -l"] = RunResult(0, cron, "")
    pc.linux.answers["crontab "] = RunResult(0, "", "")
    pc.windows.settings.write_text("{broken")
    said = pc.go(unattended=True, really=True)
    assert MAY in said and "cron" in line(said, "Removed:")
    assert "The nightly update is removed." in said


def test_claude_code_on_windows_is_named_when_the_data_keeps_everything(tmp_path):
    pc = Pc(tmp_path, {"docker volume ls -q": RunResult(1, "", "off")}).connect()
    said = pc.go(unattended=True, really=True)
    assert "Claude Code's connection on Windows is removed." in said
    went = uninstall._went(["task", "mcp-registration", CODE], [], False)
    assert went == (
        "The nightly update, Claude Code's connection and Claude Code's connection on Windows "
        "are removed."
    )


# --- what it can't do itself ---------------------------------------------------------------


@pytest.mark.parametrize("how", [{"script": True}, {"code": False}], ids=["npm", "not found"])
@pytest.mark.parametrize("unattended", [True, False])
def test_npm_users_get_the_line_to_remove_it(tmp_path, how, unattended):
    pc = Pc(tmp_path, desktop=False, **how).connect(desktop=False)
    [item] = [item for item in pc.survey().items if item.key == CODE]
    assert item.kind == "info" and "at the end" in item.detail
    said = pc.go([ASK_CODE], unattended=unattended)
    assert ASK_CODE not in said and NAME in pc.windows.servers
    end = said.split("Deliberately not touched")[1]
    assert "Claude Code on Windows still has embeddington." in end and f"  {REMOVE}\n" in end
    assert "Command Prompt" in end
    assert ("isn't on this PC any more" in end) is ("code" in how)
    assert "windows" not in line(said, "Removed:")


@pytest.mark.parametrize("unattended", [True, False])
def test_a_removal_that_fails_ends_in_the_line_to_run(pc, unattended):
    pc.windows.ends = RunResult(1, "", "no")
    said = pc.go([ASK_CODE], unattended=unattended)
    assert CODE in line(said, "FAILED") and NAME in pc.windows.servers
    assert f"  {REMOVE}\n" in said.split("Deliberately not touched")[1]
    assert "containers" in line(said, "Removed:" if unattended else "Kept:")


def test_a_file_that_cannot_be_written_is_shown_and_the_rest_goes_on(pc, monkeypatch):
    real = os.replace

    def in_use(src, dst):
        if Path(dst) == pc.windows.file:
            raise PermissionError("in use")
        real(src, dst)

    monkeypatch.setattr(os, "replace", in_use)
    said = pc.go([ASK_DESKTOP, "Stop and remove"])
    assert "EMB-82" in said and DESKTOP in line(said, "FAILED")
    assert "containers" in line(said, "Removed:") and pc.windows.desktop_entry()
    end = said.split("Deliberately not touched")[1]
    assert rf"{DESKTOP_DIR}\claude_desktop_config.json" in end and "--yes" not in end


def test_a_file_that_cannot_be_read_any_more_is_no_success(pc):
    said = pc.go([ASK_DESKTOP], meanwhile=lambda: pc.windows.file.write_text("{broken"))
    assert DESKTOP in line(said, "FAILED") and pc.windows.file.read_text() == "{broken"
    assert "may still have" in said.split("Deliberately not touched")[1]


@pytest.mark.parametrize("how", ["a path of Linux", "no system named"])
def test_an_entry_made_by_hand_for_this_folder_is_named_and_stays(tmp_path, how):
    pc = Pc(tmp_path)
    server = str(pc.repo / "mcp" / "server.py")
    entry = {"command": str(pc.repo / ".mcp-venv/bin/python"), "args": [server]}
    if how == "no system named":
        entry = {"command": "wsl.exe", "args": [entry["command"], server]}
    pc.windows.write({"mcpServers": {NAME: entry}})
    before = keep(pc.windows.file, entry)
    listed = [item for item in pc.survey().items if item.key.startswith("windows")]
    assert [item.kind for item in listed] == ["info", "info"]
    assert all("by hand" in item.label and "stays" in item.detail for item in listed)
    said = pc.go([ASK_CODE, ASK_DESKTOP])
    assert ASK_CODE not in said and ASK_DESKTOP not in said
    assert pc.windows.servers == {NAME: entry} and pc.windows.file.read_bytes() == before
    end = said.split("Deliberately not touched")[1]
    assert f"  {REMOVE}\n" in end and rf"{DESKTOP_DIR}\claude_desktop_config.json" in end


@pytest.mark.parametrize("folder", [GONE, "another"])
def test_one_made_by_hand_for_another_folder_isnt_named(tmp_path, folder):
    pc = Pc(tmp_path)
    (tmp_path / "another").mkdir()
    root = Path(GONE) if folder == GONE else tmp_path / folder
    entry = {"command": "/usr/bin/python3", "args": [str(root / "mcp" / "server.py")]}
    pc.windows.write({"mcpServers": {NAME: entry}})
    assert not any(key.startswith("windows") for key in keys(pc.survey()))


def test_brackets_in_a_name_are_shown_as_they_are(tmp_path):
    folder = "/home/me/[red]x"
    entry = ours(folder + "\x1b[2J")
    pc = Pc(tmp_path, entry=entry, desktop=False)
    said = pc.go()
    assert "\x1b" not in said
    assert folder in said.split("Remove the")[0] and folder in line(said, "Remove the emb")


# --- the note of an entry that a repair lost -----------------------------------------------


def lost(pc):
    note = pc.state / TAKEN_OUT
    note.write_text("Ubuntu-24.04, user tester, /old")
    return note


def test_the_note_goes_with_the_entry(pc):
    note = lost(pc)
    pc.go([ASK_CODE])
    assert not note.exists()


def test_the_note_is_gone_also_when_the_uninstall_stops_right_after(pc):
    from installer import windows_uninstall

    note = lost(pc)
    console = Console(file=io.StringIO())
    assert windows_uninstall.OnWindows(pc.run, pc.repo, **pc.where()).take_code(console) is True
    assert not note.exists()


def test_the_note_goes_when_there_is_no_entry_of_ours(tmp_path):
    pc = Pc(tmp_path)
    note = lost(pc)
    pc.go(["Stop and remove"])
    assert not note.exists()


def test_the_note_stays_when_nothing_was_removed(tmp_path):
    """Who says no to everything goes on with this install, and its status still has to say it."""
    pc = Pc(tmp_path)
    note = lost(pc)
    pc.go()
    assert note.exists()


@pytest.mark.parametrize("why", ["silent", "unreadable", "a no"])
def test_the_note_stays_when_the_entry_may_be_there(pc, why):
    note = lost(pc)
    if why != "a no":
        not_seen(pc, why)
    pc.go(["Stop and remove"])
    assert note.exists()


# --- WSL2 itself ---------------------------------------------------------------------------


def test_wsl2_and_linux_stay_and_it_says_how_to_remove_them(pc):
    said = pc.go()
    assert "WSL2 and Linux" in said.split("Deliberately not touched")[1]
    note = said[said.index("Most people leave") :]
    for part in (
        "deletes everything in this Linux",
        "what this uninstall kept",
        "nothing to do with embeddington",
        "Windows doesn't ask first",
        "can't be undone",
    ):
        assert part in note and note.index(part) < note.index(UNREGISTER)


@pytest.mark.parametrize(
    "how",
    ["--yes", "--yes with the data", "a person", "a deleted clone", "npm", "failed", "by hand"],
)
def test_the_way_to_remove_linux_is_the_very_last_thing(tmp_path, how):
    """Who goes from top to bottom would end this terminal before the steps are done."""
    pc = Pc(tmp_path, script=how == "npm").connect()
    if how == "failed":
        pc.windows.ends = RunResult(1, "", "no")
    if how == "by hand":
        entry = {"command": "/py", "args": [str(pc.repo / "mcp" / "server.py")]}
        pc.windows.write({"mcpServers": {NAME: entry}})
    said = pc.go(
        [ASK_CODE, CLONE] if how == "a deleted clone" else [ASK_CODE],
        unattended=how.startswith("--yes"),
        really=how.endswith("data"),
    )
    assert said.splitlines()[-1] == UNREGISTER and said.count("--unregister") == 1
    above, note = said.split("Most people leave")
    assert ("First do what is left to do above" in note) is (how != "a person")
    if how != "a person":
        assert "To take it out" in above or "remove it" in above or REMOVE in above
    assert "Clone kept" not in note and "Handing off" not in note


def test_what_wasnt_looked_at_comes_before_linux_too(pc):
    not_seen(pc, "unreadable")
    assert "First do what is left to do above" in pc.go()


def test_the_systems_name_is_known_though_windows_is_silent(pc):
    pc.windows.silent()
    assert pc.go().splitlines()[-1] == UNREGISTER


def test_without_a_name_there_is_no_command_to_copy(pc, monkeypatch):
    monkeypatch.setattr(pc, "where", lambda platform="wsl2": Box.where(pc, platform))
    pc.windows.silent()
    note = pc.go().split("Most people leave")[1]
    assert "<system>" not in note and not any(
        row.strip().startswith("wsl") for row in note.splitlines()
    )
    assert "echo $WSL_DISTRO_NAME" in note and "wrong name deletes another Linux" in note


# --- entries that were kept though the folder goes -----------------------------------------


def test_a_no_and_a_deleted_folder_end_in_how_to_take_the_entries_out(pc):
    said = pc.go([CLONE])
    assert pc.deleted == [str(pc.repo)] and pc.windows.verbs() == []
    end = said.split("Receipt")[1]
    assert end.count(NOWHERE) == 2 and "--yes" not in end
    assert f"  {REMOVE}\n" in end and FILE_THERE in end


def test_only_what_is_left_is_told(pc):
    end = pc.go([ASK_CODE, CLONE]).split("Receipt")[1]
    assert end.count(NOWHERE) == 1 and REMOVE not in end and FILE_THERE in end


def test_a_deleted_folder_says_nothing_of_somebody_elses_entry(pc):
    keep(pc.windows.file, theirs("Debian"))
    end = pc.go([CLONE]).split("Receipt")[1]
    assert pc.deleted == [str(pc.repo)] and end.count(NOWHERE) == 1
    assert "Claude Desktop" not in end and FILE_THERE not in end


def test_a_file_that_failed_is_told_once_when_the_folder_goes_too(pc, monkeypatch):
    real = os.replace

    def in_use(src, dst):
        if Path(dst) == pc.windows.file:
            raise PermissionError("in use")
        real(src, dst)

    monkeypatch.setattr(os, "replace", in_use)
    end = pc.go([ASK_CODE, ASK_DESKTOP, CLONE]).split("Receipt")[1]
    assert pc.deleted == [str(pc.repo)] and DESKTOP in line(end, "FAILED")
    assert end.count(FILE_THERE) == 1


def test_a_no_alone_needs_no_steps(pc):
    end = pc.go().split("Receipt")[1]
    assert NOWHERE not in end and REMOVE not in end


def test_the_steps_keep_the_file_whole(pc):
    """Without the last of several entries, the comma before it would break the file."""
    assert "comma" in pc.go(unattended=True).split("still has")[1]
    not_seen(pc, "unreadable")
    assert "comma" in pc.survey().unseen[-1]


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_elsewhere_windows_is_neither_asked_nor_named(pc, platform):
    said = pc.go(platform=platform)
    assert "Windows" not in said and "wsl" not in said and pc.windows.ran == []


# --- the ways that lead here ---------------------------------------------------------------


def test_the_command_finds_out_about_wsl2_by_itself(pc, monkeypatch):
    """`sys.platform` says "linux" there. The step is the one the command runs, on this machine."""
    seen = {}
    with monkeypatch.context() as only_here:
        only_here.setattr(uninstall, "run_uninstall", lambda *_a, **how: seen.update(how) or 0)
        steps = PRODUCTION(pc.repo, SimpleNamespace(yes=True), pc.run)
        steps["run_uninstall"](None, True, False, None)
    pc.go([ASK_CODE], platform=seen["platform"])
    assert NAME not in pc.windows.servers


def test_the_app_shows_both_in_the_same_order_and_words(pc):
    pytest.importorskip("textual")
    from installer.tui.bridge import Bridge

    here = {"run": pc.run, "env": pc.where()["env"], "home": pc.home}
    ctx = replace(EngineContext.production(pc.repo), **here)
    assert ctx.platform == "wsl2"
    listed, found = Bridge(ctx).uninstall_list(), pc.survey()
    assert [item["label"] for item in listed["items"]] == [item.label for item in found.items]
    shown = [item for item in listed["items"] if "on Windows" in item["label"]]
    assert [item["word"] for item in shown] == ["recoverable", "recoverable"]


def test_what_to_do_by_hand_is_in_the_docs():
    root = Path(uninstall.__file__).parents[1]
    docs = (root / "docs" / "troubleshooting.md").read_text("utf-8")
    section = docs.split('<a id="claude-on-windows-left"></a>')[1].split("<a id=")[0]
    [remove] = windows_claude.by_hand("/emb", Place("x", "y"), remove_only=True)
    assert "comma" in section
    assert remove in section and "claude_desktop_config.json" in section and NAME in section


def test_the_time_of_a_backup_is_the_runs(pc):
    from installer import windows_uninstall

    when = datetime(2027, 1, 2, tzinfo=timezone.utc)
    on_windows = windows_uninstall.OnWindows(pc.run, pc.repo, **pc.where())
    console = Console(file=io.StringIO(), width=300)
    assert on_windows.take_desktop(console, now=when) is True
    assert backups(pc)[0].name.endswith("20270102-000000")
