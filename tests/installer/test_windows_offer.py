"""The installer in WSL2 offers to connect Claude on Windows. Windows and the server are played."""

import io
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from rich.console import Console

from installer import (
    claude_step,
    cli,
    desktop,
    mcp_env,
    path_shim,
    runner,
    windows_claude,
    windows_side,
)
from installer.engine import context, pending
from installer.runner import RunResult, TimeoutExpired
from installer.windows_side import Place
from tests.installer import test_desktop
from tests.installer.test_desktop import SMOKE_OK, Terminal
from tests.installer.test_windows_claude import CANARY, NAME, PROFILE, Pc, spec
from tests.installer.test_windows_side import windows
from tests.installer.test_windows_task import ENV, linux_user  # noqa: F401 (an autouse fixture)

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
HERE = Place("Ubuntu-24.04", "tester")
DESKTOP_DIR = rf"{PROFILE}\AppData\Roaming\Claude"
FILE = "claude_desktop_config.json"
SHARE = r"\\files\anna\Claude"
OLDER = {"type": "stdio", "command": "/home/me/emb/.mcp-venv/bin/python",
         "args": ["/home/me/emb/mcp/server.py"]}  # fmt: skip


class Machine(Pc):
    """A `run` for a whole WSL2: Windows with its Claudes, and the server's packages and check.

    Attributes:
        file: Claude Desktop's settings file, as Linux finds it.
        windows: The PowerShell, whose ``answer`` can be set.
        smoke: What the server's check comes to.
        before_add: Called before each `mcp add`, to change something under it.
    """

    def __init__(self, tmp_path, entry=None, *, code=True, desktop=True, unseen=(), **how):
        super().__init__(tmp_path, entry, **how)
        folder = tmp_path / "c" / "desktop"
        folder.mkdir()
        self.file = folder / FILE
        self.drives[DESKTOP_DIR] = folder
        self.smoke, self.before_add, self.ran = SMOKE_OK, None, []
        facts = self.seen.facts
        self.windows = windows(
            profile=PROFILE,
            roaming=facts.roaming,
            local=facts.local,
            claude=facts.claude if code else None,
            claude_script=facts.claude_script if code else None,
            desktop_dirs=[DESKTOP_DIR] if desktop else [],
            desktop_unseen=list(unseen),
        )

    def __call__(self, cmd, **how):
        cmd = [str(part) for part in cmd]
        self.ran.append(cmd)
        if cmd[0].endswith("powershell.exe"):
            return self.windows(cmd, **how)
        if cmd[0] == "wslpath" and cmd[1] == "-w":
            return self.windows(cmd, **how)
        if cmd[0] == "wslpath" or cmd[0].endswith("claude.exe"):
            if cmd[2] == "add" and self.before_add:
                self.before_add()
            return super().__call__(cmd, **how)
        if any(part.endswith("mcp_smoke.py") for part in cmd):
            return self.smoke
        return RunResult(0, "", "")

    def silent(self):
        self.windows.answer = TimeoutExpired(["powershell.exe"], 30)
        return self

    def adds(self):
        return self.verbs().count("add")

    def desktop_entry(self):
        """Our entry in Claude Desktop's file, or None."""
        if not self.file.exists():
            return None
        return json.loads(self.file.read_text("utf-8"))["mcpServers"].get(NAME)


@pytest.fixture(autouse=True)
def _wsl2(monkeypatch, tmp_path):
    """A WSL2 with a home of its own. As in production, `sys.platform` still says "linux"."""
    monkeypatch.setenv("WSL_DISTRO_NAME", ENV["WSL_DISTRO_NAME"])
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    monkeypatch.setattr(context, "is_interactive", lambda: True)


@pytest.fixture
def clone(tmp_path):
    folder = tmp_path / "my stuff" / "embeddington"
    folder.mkdir(parents=True)
    return folder


def keys(*answers):
    """A keyboard. One question too many is a test failure."""
    left = list(answers)

    def read(_prompt=""):
        assert left, "asked something unexpected"
        return left.pop(0)

    read.left = left
    return read


def paper():
    return Console(file=io.StringIO(), width=300)


def offered(run, clone, *answers):
    """`offer` with these answers: what it came to, and what it said."""
    console, read = paper(), keys(*answers)
    how = {"platform": "wsl2", "input_fn": read, "now": NOW}
    got = windows_claude.offer(console, run, clone, **how)
    assert read.left == [], "a question wasn't asked"
    return got, console.file.getvalue()


def theirs(distro="Ubuntu-22.04", user="me", folder="/home/me/emb"):
    return spec(folder, distro=distro, user=user)


# --- offer ---------------------------------------------------------------------------------


def test_enter_connects_claude_code_and_shows_first_what_it_runs(tmp_path, clone):
    run = Machine(tmp_path, desktop=False)
    got, said = offered(run, clone, "")
    assert (got.code, got.desktop) == ("registered", "not-offered") and run.adds() == 1
    runs = " ".join(windows_claude.words(clone, HERE))
    assert said.index(runs) < said.index("Connect Claude Code on Windows to embeddington? [Y/n]")


def test_a_no_changes_nothing(tmp_path, clone):
    run = Machine(tmp_path)
    got, _said = offered(run, clone, "n", "n")
    assert (got.code, got.desktop) == ("declined", "declined")
    assert run.verbs() == [] and not run.file.exists()


def test_what_is_right_is_not_asked_about(tmp_path, clone):
    run = Machine(tmp_path, desktop=False)
    offered(run, clone, "y")
    got, said = offered(run, clone)
    assert got.code == "current" and "already has embeddington" in said


def test_another_systems_entry_is_named_and_enter_keeps_it(tmp_path, clone):
    run = Machine(tmp_path, theirs(), desktop=False)
    got, said = offered(run, clone, "")
    assert "runs the embeddington in Ubuntu-22.04, user me, /home/me/emb. Use this one" in said
    assert "[y/N]" in said and got.code == "declined" and run.verbs() == []


def test_a_yes_to_the_named_entry_replaces_it(tmp_path, clone):
    run = Machine(tmp_path, theirs(), desktop=False)
    got, _said = offered(run, clone, "y")
    assert got.code == "registered" and "Ubuntu-24.04" in run.servers[NAME]["args"]


@pytest.mark.parametrize(
    "entry, words",
    [
        (OLDER, "an old entry for the embeddington in /home/me/emb. It can't work, because"),
        ({"command": "node", "args": [CANARY]}, f"another program under the name {NAME}"),
    ],
)
def test_the_question_fits_what_is_there(tmp_path, clone, entry, words):
    got, said = offered(Machine(tmp_path, entry, desktop=False), clone, "")
    assert words in said and CANARY not in said and got.code == "declined"


def test_an_old_entry_with_a_linux_path_is_somebody_elses(clone):
    entry = windows_claude.judge(OLDER, clone, HERE, env={}, home="/home/me")
    assert (entry.whose, entry.right) == (windows_claude.OTHER, False)
    assert "/home/me/emb" in entry.says


def test_brackets_in_a_name_are_shown_as_they_are(tmp_path, clone):
    run = Machine(tmp_path, theirs(folder="/home/me/[red]x"), desktop=False)
    _got, said = offered(run, clone, "")
    assert "/home/me/[red]x" in said


def test_an_entry_that_changed_after_the_yes_is_asked_about_again(tmp_path, clone):
    run = Machine(tmp_path, theirs(), desktop=False)
    console, answers = paper(), ["y", ""]

    def read(_prompt=""):
        if len(answers) == 2:  # while the question is open, somebody else changes it
            run.write({"mcpServers": {NAME: theirs("Debian")}})
        return answers.pop(0)

    got = windows_claude.offer(console, run, clone, platform="wsl2", input_fn=read, now=NOW)
    said = console.file.getvalue()
    assert got.code == "declined" and run.adds() == 0 and answers == []
    assert "has changed meanwhile, so I left it alone" in said and "in Debian, user me" in said


def test_one_that_appears_while_ours_is_added_is_somebody_elses(tmp_path, clone):
    run = Machine(tmp_path, desktop=False)
    run.before_add = lambda: run.write({"mcpServers": {NAME: theirs("Debian")}})
    got, said = offered(run, clone, "y", "")
    assert got.code == "declined" and "in Debian, user me" in said
    assert "Debian" in run.servers[NAME]["args"]


def test_what_did_not_work_is_shown_for_command_prompt(tmp_path, clone):
    got, said = offered(Machine(tmp_path, desktop=False, broken=9), clone, "y")
    assert got.code == "failed"
    assert "In Windows, open Command Prompt and run:" in said
    for line in windows_claude.by_hand(clone, HERE):
        assert f"  {line}\n" in said  # in one piece, to be copied


def test_a_replacement_that_fails_says_that_the_old_entry_is_gone(tmp_path, clone):
    run = Machine(tmp_path, theirs(), desktop=False, broken=9)
    got, said = offered(run, clone, "y")
    assert got.code == "failed" and NAME not in run.servers
    assert "entry (Ubuntu-22.04, user me, /home/me/emb) is gone" in said and "puts one back" in said


@pytest.mark.parametrize("script", [True, False])
def test_what_it_cannot_do_is_said_before_the_question(tmp_path, clone, script):
    run = Machine(tmp_path, desktop=False, script=script)
    if not script:
        run.settings.write_text("{broken")
    _got, said = offered(run, clone, "y")
    before, after = said.split("[Y/n]")
    words = "shows you two lines to run" if script else "only show you how to do it yourself"
    assert words in before and "would get" not in before and "I couldn't connect" not in after


def test_a_desktop_file_it_cannot_read_is_said_before_the_question(tmp_path, clone):
    run = Machine(tmp_path, code=False)
    run.file.write_text("{broken")
    _got, said = offered(run, clone, "y")
    assert "so the install can't change it, and shows you what to do" in said.split("[Y/n]")[0]


def test_where_linux_cannot_start_windows_programs_the_setting_is_named(tmp_path, clone):
    run = Machine(tmp_path)
    run.windows.answer = OSError(8, "Exec format error")
    got, said = offered(run, clone)
    assert got.unseen == "Linux can't start Windows programs here", got
    assert "/etc/wsl.conf" in said and "[interop]" in said and "restart Windows" in said
    came = claude_step.WiringResult("no-claude", "not-run", "not-offered", windows=got)
    shown = paper()
    shown.print(cli._claude_receipt(came))
    assert "[interop]" in shown.file.getvalue()


def test_the_command_has_its_full_path_until_the_shell_finds_it(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert windows_claude.later().endswith("/embeddington-setup --repair")
    assert "in your Linux (WSL2) terminal: /" in windows_claude.later()
    monkeypatch.setattr(path_shim, "_shell_finds_us", lambda _env: True)
    setup = tmp_path / "embeddington-setup"
    setup.write_text("#!/bin/sh\n")
    setup.chmod(0o755)
    assert windows_claude.later().endswith("terminal: embeddington-setup --repair")


def test_npms_claude_is_done_by_hand(tmp_path, clone):
    got, said = offered(Machine(tmp_path, desktop=False, script=True), clone, "y")
    assert got.code == "by-hand" and "In Windows, open Command Prompt and run:" in said


def test_by_hand_warns_when_what_is_there_could_not_be_read(tmp_path, clone):
    run = Machine(tmp_path, desktop=False)
    run.settings.write_text("{broken")
    got, said = offered(run, clone, "y")
    assert got.code == "failed"
    assert f"The first line removes whatever has the name {NAME}." in said


def test_claude_desktop_changes_only_by_its_own_approval(tmp_path, clone):
    run = Machine(tmp_path, code=False)
    got, said = offered(run, clone, "", "y")
    assert got.desktop == "config" and run.desktop_entry()["command"] == "wsl.exe"
    assert said.index("Connect Claude Desktop on Windows to") < said.index("Apply this change?")


def test_a_no_to_the_shown_change_leaves_it_waiting(tmp_path, clone):
    run = Machine(tmp_path, code=False)
    got, said = offered(run, clone, "y", "")
    assert got.desktop == "declined" and not run.file.exists() and "Left waiting." in said
    [only] = pending.list_proposals(context.EngineContext.production(clone))
    assert only.kind == "desktop-config"


def test_folders_that_were_not_looked_at_are_named(tmp_path, clone):
    share = r"\\files\anna\Claude"
    got, said = offered(Machine(tmp_path, code=False, desktop=False, unseen=[share]), clone)
    assert got.desktop == "not-offered" and share in said


def test_a_silent_windows_is_said_and_nothing_is_asked(tmp_path, clone):
    got, said = offered(Machine(tmp_path).silent(), clone)
    assert (got.code, got.desktop, got.unseen) == (
        "not-offered", "not-offered", "Windows didn't answer",
    )  # fmt: skip
    assert "Windows didn't answer" in said and "embeddington-setup --repair" in said


# --- the wizard ----------------------------------------------------------------------------


def wire(run, clone, tmp_path, *answers, inside=False, assume_yes=False):
    console, read = paper(), keys(*answers)
    got = claude_step.offer_claude_wiring(
        console, run, clone, assume_yes=assume_yes, input_fn=read, home=tmp_path / "home",
        which=lambda _name: "/usr/bin/claude" if inside else None, now=lambda: NOW,
    )  # fmt: skip
    assert read.left == []
    return got, console.file.getvalue()


def test_wiring_runs_with_claude_only_on_windows(tmp_path, clone):
    run = Machine(tmp_path, desktop=False)
    got, said = wire(run, clone, tmp_path, "y", "y")
    assert "Claude Code on Windows detected. Wire up" in said
    assert got.deps == "installed" and got.windows.code == "registered"
    check = next(n for n, cmd in enumerate(run.ran) if any("mcp_smoke" in part for part in cmd))
    add = next(n for n, cmd in enumerate(run.ran) if cmd[1:3] == ["mcp", "add"])
    assert check < add


def test_a_server_that_fails_its_check_is_not_offered(tmp_path, clone):
    run = Machine(tmp_path)
    run.smoke = RunResult(1, "", "boom")
    got, said = wire(run, clone, tmp_path, "y")
    assert run.verbs() == [] and not run.file.exists()
    receipt = cli._claude_receipt(got)
    assert "EMB-52" in said and "verified" not in said + receipt
    for name in ("Claude Code on Windows", "Claude Desktop on Windows"):
        assert f"{name}: not connected, because the server check failed, see EMB-52" in receipt
    assert "Once the server works, run in your Linux (WSL2) terminal: " in receipt


def test_nor_is_a_claude_code_inside_linux_then(tmp_path, clone):
    run = Machine(tmp_path)
    run.smoke = RunResult(1, "", "boom")
    got, said = wire(run, clone, tmp_path, "y", inside=True)
    assert "verified" not in said + cli._claude_receipt(got)
    assert not [cmd for cmd in run.ran if cmd[0] == "claude" and "add" in cmd]


@pytest.mark.parametrize("silent", [True, False])
@pytest.mark.parametrize("broken, why", [("server", "EMB-52"), ("packages", "EMB-51")])
def test_the_receipt_says_so_of_claude_code_inside_wsl2(tmp_path, clone, broken, why, silent):
    """With only Claude Desktop on Windows, `--desktop` would leave Claude Code inside out."""
    run = Broken(tmp_path, code=False)
    if silent:
        run.silent()
    run.fails = lambda cmd: (
        cmd[1:3] == ["mcp", "get"]
        or (any("mcp_smoke" in part for part in cmd) if broken == "server" else "venv" in cmd)
    )
    got, _said = wire(run, clone, tmp_path, "y", inside=True)
    receipt = cli._claude_receipt(got)
    (line,) = [line for line in receipt.splitlines() if "Claude Code inside WSL2" in line]
    assert "not connected, because the server" in line and f"see {why} above" in line
    assert line.endswith("embeddington-setup --repair") and "--desktop" not in receipt


@pytest.mark.parametrize("this_one", [True, False])
def test_one_inside_wsl2_that_is_registered_is_not_called_unconnected(tmp_path, clone, this_one):
    """An entry of our name can run the server of another folder, as after a move."""
    folder = clone if this_one else tmp_path / "older"
    env = "".join(f"    {name}={value}\n" for name, value in mcp_env.server_env().items())
    entry = (
        "embeddington-local:\n  Scope: User config (available in all your projects)\n"
        f"  Type: stdio\n  Command: {mcp_env.mcp_python(folder)}\n"
        f"  Args: {folder / 'mcp' / 'server.py'}\n  Environment:\n{env}"
    )

    class Registered(Machine):
        def __call__(self, cmd, **how):
            got = super().__call__(cmd, **how)
            return RunResult(0, entry, "") if cmd[:3] == ["claude", "mcp", "get"] else got

    run = Registered(tmp_path)
    run.smoke = RunResult(1, "", "boom")
    got, _said = wire(run, clone, tmp_path, "y", inside=True)
    receipt = cli._claude_receipt(got)
    (line,) = [line for line in receipt.splitlines() if "Claude Code inside WSL2" in line]
    if this_one:
        assert "connected already, but the server check failed, see EMB-52" in line
        return
    assert "connected already" not in line and "to another embeddington" in line
    assert "the server check failed, see EMB-52" in line and line.endswith("-setup --repair")


class Broken(Machine):
    """A machine on which the command that ``fails`` picks does."""

    fails = staticmethod(lambda _cmd: False)

    def __call__(self, cmd, **how):
        if self.fails([str(part) for part in cmd]):
            return RunResult(1, "", "boom")
        return super().__call__(cmd, **how)


@pytest.mark.parametrize(
    "fails, answer, why",
    [
        (lambda cmd: "import fastmcp" in cmd or "venv" in cmd, "y", "see EMB-51 above"),
        (lambda cmd: cmd[-1] == "mcp/server.py", "y", "the server check failed, see EMB-52 above"),
        (lambda _cmd: False, "n", "not connected, as you chose"),
    ],
)
def test_each_claude_gets_its_line_however_the_step_ends(tmp_path, clone, fails, answer, why):
    run = Broken(tmp_path, unseen=[SHARE])
    run.fails = fails
    got, _said = wire(run, clone, tmp_path, answer)
    receipt = cli._claude_receipt(got)
    lines = [line for line in receipt.splitlines() if "on Windows: not connected" in line]
    assert len(lines) == 2 and all(why in line for line in lines), receipt
    assert "verified" not in receipt and SHARE in receipt


def test_an_unattended_install_has_its_lines_too(tmp_path, clone):
    got, _said = wire(Machine(tmp_path), clone, tmp_path, assume_yes=True)
    receipt = cli._claude_receipt(got)
    assert receipt.count("on Windows: not connected, because that takes your yes.") == 2


@pytest.mark.parametrize("inside", [True, False])
def test_an_unattended_install_does_not_call_an_old_entry_unconnected(tmp_path, clone, inside):
    old = spec("/home/me/old place/emb", user="tester")
    run = Machine(tmp_path, old)
    run.file.write_text(json.dumps({"mcpServers": {NAME: old}}))
    got, said = wire(run, clone, tmp_path, assume_yes=True, inside=inside)
    receipt = cli._claude_receipt(got)
    both = "Claude Code on Windows and Claude Desktop on Windows"
    assert f"{both}: out of date. To repair them after your yes, run in" in said
    assert receipt.count("on Windows: out of date. To repair it after your yes, run in") == 2
    assert "not connected" not in receipt and "connected only" not in said and run.verbs() == []


@pytest.mark.parametrize("why, answer", [("the server check failed", "y"), ("as you chose", "n")])
def test_nor_does_a_step_that_ends_early(tmp_path, clone, why, answer):
    run = Machine(tmp_path, spec("/home/me/old place/emb", user="tester"), desktop=False)
    run.smoke = RunResult(1, "", "boom")
    got, _said = wire(run, clone, tmp_path, answer)
    line = cli._claude_receipt(got).splitlines()[-1]
    assert "out of date" in line and why in line and line.endswith("embeddington-setup --repair")


def test_a_program_that_came_during_the_question_is_asked_about(tmp_path, clone):
    run = Machine(tmp_path, {"command": "node", "args": ["a"]}, desktop=False)
    read = keys("y", "n")

    def another(prompt=""):
        if len(read.left) == 2:
            run.write({"mcpServers": {NAME: {"command": "python", "args": ["b"]}}})
        return read(prompt)

    how = {"platform": "wsl2", "input_fn": another, "now": NOW}
    got = windows_claude.offer(paper(), run, clone, **how)
    assert got.code == "declined" and run.verbs() == [] and read.left == []


@pytest.mark.parametrize("how", [{}, {"code": False, "desktop": False}])
def test_the_wizards_receipt_names_folders_it_did_not_look_at(tmp_path, clone, how):
    run = Machine(tmp_path, unseen=[SHARE], **how)
    got, said = wire(run, clone, tmp_path, *(["y", "n", "n"] if not how else []))
    assert SHARE in cli._claude_receipt(got) and "Neither" not in said


def test_the_real_desktop_only_dep_works_in_wsl2(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path)
    monkeypatch.setattr(cli.sys, "platform", "linux")
    deps = cli._production_deps(clone, SimpleNamespace(), run)
    console = paper()
    got = deps["desktop_only"](console, keys("n"))
    assert got.route == "skipped", console.file.getvalue()
    assert "Connect Claude Desktop on Windows" in console.file.getvalue()


@pytest.mark.parametrize("inside", [True, False])
def test_an_unattended_wiring_changes_nothing_in_windows(tmp_path, clone, inside):
    run = Machine(tmp_path)
    got, said = wire(run, clone, tmp_path, inside=inside, assume_yes=True)
    assert run.verbs() == [] and not run.file.exists()
    assert "Claude Code on Windows and Claude Desktop on Windows: connected only with" in said
    assert "in your Linux (WSL2) terminal: " in said
    assert "embeddington-setup --repair" in said


@pytest.mark.parametrize("assume_yes", [True, False])
def test_a_silent_windows_is_not_no_claude(tmp_path, clone, assume_yes):
    got, said = wire(Machine(tmp_path).silent(), clone, tmp_path, assume_yes=assume_yes)
    assert got.windows.unseen == "Windows didn't answer"
    assert "Windows didn't answer, so I couldn't look" in said and "Neither" not in said


def test_the_real_deps_offer_windows_in_wsl2(tmp_path, clone, monkeypatch):
    run = Machine(tmp_path, desktop=False)
    monkeypatch.setattr(runner, "run", run)
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(claude_step, "linux_claude", lambda *_a, **_how: None)
    deps = cli._production_deps(clone, SimpleNamespace(), run)
    got = deps["claude_wiring"](paper(), False, keys("y", "y"))
    assert got.windows.code == "registered" and run.adds() == 1


def test_the_receipt_has_a_line_for_each_claude_on_windows():
    def receipt(*offered, deps="installed"):
        came = windows_claude.Offered(*offered)
        return cli._claude_receipt(
            claude_step.WiringResult(deps, "verified", "no-cli", windows=came)
        )

    said = receipt("registered", "declined")
    assert "Claude Code on Windows: connected, in every directory" in said
    assert (
        "Claude Desktop on Windows: not connected, as you chose. To connect it later, run in"
        in said
    )
    assert "no Claude Code inside WSL2" in said
    silent = receipt("not-offered", "not-offered", "Windows didn't answer", deps="no-claude")
    assert "Windows didn't answer" in silent and "neither" not in silent


# --- embeddington-setup --desktop ------------------------------------------------------------


def only_desktop(run, clone, tmp_path, *answers):
    console, term = paper(), Terminal(answers)
    seen = test_desktop.seen(test_desktop.desktop_name(), NOW + timedelta(seconds=9), clone)
    got = claude_step.offer_desktop_only(
        console, run, clone, input_fn=term.input, home=tmp_path / "home",
        read_clients=lambda: seen, sleep=term.sleep, now=lambda: NOW,
    )  # fmt: skip
    return got, console.file.getvalue()


def test_embeddington_setup_desktop_works_in_wsl2(tmp_path, clone):
    run = Machine(tmp_path)
    got, said = only_desktop(run, clone, tmp_path, "y", "y")
    assert got == desktop.DesktopResult("config", True), said
    assert run.desktop_entry()["command"] == "wsl.exe" and run.verbs() == []
    assert "Waiting for Claude Desktop to connect" in said


def test_a_desktop_that_never_connects_gets_windows_advice(tmp_path, clone):
    class Waits(Terminal):
        def __init__(self, answers):
            super().__init__(answers, enter_at=10**6)

    console, term = paper(), Waits(["y", "y"])
    at = [0]

    def sleep(seconds):
        at[0] += 1
        if at[0] > 5000:
            raise AssertionError("waits for ever")
        term.clock += seconds

    def read():
        if term.answers:
            return term.answers.pop(0)
        raise EOFError  # no keyboard to skip the wait with

    claude_step.offer_desktop_only(
        console, Machine(tmp_path), clone, input_fn=read, home=tmp_path / "home",
        read_clients=dict, sleep=sleep, now=lambda: NOW,
    )  # fmt: skip
    said = console.file.getvalue()
    assert "EMB-55" in said and "Cmd+Q" not in said and "next to the clock" in said


@pytest.mark.parametrize(
    "how, route, words",
    [
        ({"desktop": False}, "not-installed", "isn't installed on Windows"),
        ({"desktop": False, "unseen": [r"\\files\x"]}, "failed", r"\\files\x"),
    ],
)
def test_setup_desktop_without_claude_desktop(tmp_path, clone, how, route, words):
    got, said = only_desktop(Machine(tmp_path, **how), clone, tmp_path)
    assert got.route == route and words in said


def test_setup_desktop_with_a_silent_windows_does_not_say_not_installed(tmp_path, clone):
    got, said = only_desktop(Machine(tmp_path).silent(), clone, tmp_path)
    assert got.route == "failed" and "Windows didn't answer" in said and "isn't" not in said


def test_the_look_is_shared_by_the_questions_of_one_run(tmp_path, clone):
    run = Machine(tmp_path, desktop=False)
    windows_side.look(run, platform="wsl2")
    wire(run, clone, tmp_path, "y", "n")
    assert len(run.windows.scripts) == 1
