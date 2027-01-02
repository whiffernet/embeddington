"""scripts/ci_windows_full.py and scripts/ci_windows_unit.py, as far as Linux can try them.

The whole run installs embeddington and deletes its data, so it never starts here: `prove` and
every command are replaced. What it does in Windows is tried on a computer that is played, and
what it does in Linux with the product's own code and a Windows that is played.
"""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from installer import windows_claude, windows_side
from installer.engine import context
from installer.windows_side import Place
from tests.installer.test_windows_offer import DESKTOP_DIR, PROFILE, Machine
from tests.installer.test_windows_task import linux_user  # noqa: F401 (an autouse fixture)

ROOT = Path(__file__).resolve().parents[1]
ON_A_RUNNER = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


full = _load("ci_windows_full")
unit = _load("ci_windows_unit")
nightly = full.nightly
ROOT_THERE = "/home/tester/my stuff/embeddington"
OTHER = {"type": "stdio", "command": "cmd.exe", "args": ["/c", "exit"], "env": {}}
THE_WHOLE_RUN = full.prove


@pytest.fixture(autouse=True)
def nothing_starts(monkeypatch):
    """No test may do the whole run or start a command of it, however wrong the test is."""

    def refuse(*args, **_how):
        raise AssertionError(f"this was really started: {args}")

    monkeypatch.setattr(full, "prove", refuse)
    monkeypatch.setattr(nightly, "subprocess", SimpleNamespace(run=refuse, Popen=refuse))


def test_a_change_to_the_windows_side_wants_the_whole_run():
    assert full.wanted(["README.md", "installer/windows_side.py"])
    assert full.wanted(["scripts/ci_windows_full.py"])


def test_other_changes_do_not():
    assert not full.wanted(["README.md", "consumer/updater.py"])


@pytest.mark.parametrize("path", sorted(ROOT.glob("installer/windows_*.py")), ids=lambda p: p.name)
def test_every_windows_file_of_the_installer_wants_it(path):
    assert full.wanted([path.relative_to(ROOT).as_posix()])


@pytest.mark.parametrize(
    "path",
    [
        "installer/windows_uninstall.py",
        "installer/desktop.py",
        "installer/claude_step.py",
        "installer/uninstall.py",
        "installer/mcp_env.py",
        "mcp/server.py",
        ".github/workflows/windows.yml",
        "scripts/ci_wsl_nightly.py",
    ],
)
def test_what_claude_on_windows_depends_on_wants_it_too(path):
    assert (ROOT / path).is_file() and full.wanted([path])


def test_every_pattern_names_something_that_is_there():
    for pattern in full.NEEDS_IT:
        assert list(ROOT.glob(pattern)), pattern


def test_a_run_nobody_asked_a_base_for_is_wanted(capsys):  # weekly, or started by hand
    assert full.main(["--wanted", ""]) == 0
    assert capsys.readouterr().out == "wanted=true\n"


def test_it_refuses_to_run_anywhere_else():
    assert full.main([], env={}, system="nt") == 1
    assert full.main([], env=ON_A_RUNNER, system="posix") == 1


def test_the_refusal_speaks_of_this_run(capsys):
    assert full.main([], env={}, system="nt") == 1
    said = capsys.readouterr().out
    assert "Claude" in said and "deletes embeddington's data" in said and "clock" not in said
    assert "GitHub's own Windows machines only. Nothing was done." in said


@pytest.mark.parametrize("name", sorted(full.INSIDE))
def test_no_inside_step_runs_here(name, monkeypatch, tmp_path, capsys):
    monkeypatch.setitem(full.INSIDE, name, lambda *_: pytest.fail("it ran"))
    monkeypatch.setattr(nightly.refusal_inside, "__defaults__", (tmp_path / "no", tmp_path, 0))
    assert full.main(["--inside", name], env=ON_A_RUNNER, system="posix") == 1
    assert "Nothing was done" in capsys.readouterr().out


def test_on_a_windows_runner_it_does_the_whole_run(monkeypatch):
    monkeypatch.setattr(full, "prove", lambda _env: 7)
    assert full.main([], env=ON_A_RUNNER, system="nt") == 7


def test_asking_what_is_wanted_is_not_refused_on_linux(capsys):
    assert full.main(["--wanted", "HEAD"], env={}, system="posix") == 0
    assert capsys.readouterr().out == "wanted=false\n"


def test_a_diff_that_fails_wants_the_whole_run(capsys):
    assert full.main(["--wanted", "0" * 40]) == 0
    said = capsys.readouterr()
    assert said.out == "wanted=true\n"
    assert "git diff" in said.err


def test_no_git_at_all_wants_the_whole_run(monkeypatch, capsys):
    def missing(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(full.subprocess, "run", missing)
    assert full.main(["--wanted", "abc"]) == 0
    assert capsys.readouterr().out == "wanted=true\n"


def test_the_diff_is_from_the_base_and_keeps_old_names(monkeypatch, capsys):
    asked = []

    def played(command, **kwargs):
        asked.append((command, kwargs["cwd"]))
        return subprocess.CompletedProcess(command, 0, "installer/windows_task.py\n", "")

    monkeypatch.setattr(full.subprocess, "run", played)
    assert full.main(["--wanted", "abc"]) == 0
    assert capsys.readouterr().out == "wanted=true\n"
    assert asked == [(["git", "diff", "--name-only", "--no-renames", "abc...HEAD"], ROOT)]


@pytest.mark.parametrize("argv", [["--wanted"], ["--everything"]])
def test_other_arguments_are_not_taken(argv, monkeypatch):
    monkeypatch.setattr(full, "prove", lambda _env: 0)
    assert full.main(argv, env=ON_A_RUNNER, system="nt") == 2


def test_the_windows_tests_run_without_the_other_conftest_files(monkeypatch):
    asked = []

    def played(command, **kwargs):
        asked.append((command, kwargs["cwd"]))
        return subprocess.CompletedProcess(command, 5)

    monkeypatch.setattr(unit.subprocess, "run", played)
    assert unit.main() == 5
    command = [sys.executable, "-m", "pytest", "-q", "--confcutdir=tests/windows", "tests/windows"]
    assert asked == [(command, ROOT)]


# --- what it reads and judges


def _options(*reasons):
    return [{"value": f"r{n}", "reason": reason} for n, reason in enumerate(reasons)]


def test_the_smallest_release_is_taken():
    words = "current, {} download, about 9.9 GB on disk"
    offered = _options(*(words.format(size) for size in ("628 MB", "1.7 GB", "498 MB", "1.1 GB")))
    assert full.smallest([{"value": "all", "reason": "all three"}, *offered]) == "r2"
    assert full.smallest(_options(words.format("2.0 GB"), words.format("999 MB"))) == "r1"


@pytest.mark.parametrize("offered", [[], [{"value": "all", "reason": ""}], _options("no size")])
def test_a_plan_without_sizes_is_wrong(offered):
    with pytest.raises(nightly.Wrong, match="release"):
        full.smallest(offered)


def test_the_plan_still_says_the_sizes_it_reads():
    from installer import release_choice

    def one(name, size):
        return release_choice.Offered(name, name, "current", size, 4 * size, None)

    offered = [one("big", 628_090_435), one("small", 498_459_155)]
    options = [{"value": o.name, "reason": release_choice.entry_words(o)} for o in offered]
    assert full.smallest(options) == "small"


def test_it_knows_the_installers_own_words():
    words = windows_claude.words(
        Path(ROOT_THERE), Place(nightly.DISTRO, nightly.USER), env={}, home=Path(nightly.HOME)
    )
    assert full.ours(ROOT_THERE) == {"command": words[0], "args": words[1:]}


def test_servers_are_read_with_and_without_a_mark(tmp_path):
    file = tmp_path / "a.json"
    assert full.servers(file) == {}
    file.write_text('{"x": 1}')
    assert full.servers(file) == {}
    file.write_text('\ufeff{"mcpServers": {"other": {"command": "é"}}}', encoding="utf-8")
    assert full.servers(file) == {"other": {"command": "é"}}


@pytest.mark.parametrize("text", ["{broken", "[]", '{"mcpServers": []}'])
def test_settings_that_cannot_be_read_are_wrong_and_named(tmp_path, text):
    file = tmp_path / "a.json"
    file.write_text(text)
    with pytest.raises(nightly.Wrong, match="a.json"):
        full.servers(file)


def test_an_entry_is_written_beside_what_is_there(tmp_path):
    file = tmp_path / "deep" / "a.json"
    full.put(file, {"other": OTHER}, theme="dark")
    full.put(file, {"b": {"command": "b"}})
    full.put(file, {"other": None})
    assert json.loads(file.read_text("utf-8")) == {
        "theme": "dark",
        "mcpServers": {"b": {"command": "b"}},
    }


@pytest.mark.parametrize(
    "sign", ["\u221a", "\u2713", "\u2714", "?", "\ufffd", "\u00e2\u02c6\u0161"]
)
def test_connected_is_read_with_any_sign(sign):
    said = f"{full.NAME}:\n  Scope: User config (x)\n  Status: {sign} Connected\n  Type: stdio\n"
    assert full.connected(said)


@pytest.mark.parametrize(
    "said",
    [
        "",
        "  Status: \u00d7 Failed to connect\n  Issue: Connection closed",
        "  Status: ! Needs authentication",
        'No MCP server found with name: "embeddington-local". Connected servers: none',
        "  Status: \u2026 Connecting",
        "  Status: \u00d7 Not Connected",
        "  Status: Not Connected",
    ],
)
def test_everything_else_is_not_connected(said):
    assert not full.connected(said)


@pytest.mark.parametrize(
    "seconds, note", [(3.0, False), (20.0, False), (20.1, True), (25.0, True), (25.1, None)]
)
def test_the_seconds_are_judged(seconds, note):
    good = "  Status: \u221a Connected"
    if note is None:
        with pytest.raises(nightly.Wrong, match="25.1 s.*25.*gives up at 30"):
            full.judge_connect("asleep", good, seconds)
    else:
        assert full.judge_connect("asleep", good, seconds).startswith("NOTE") is note


def test_one_that_isnt_connected_is_wrong_however_fast():
    with pytest.raises(nightly.Wrong, match="(?s)after 2.0 s.*Issue: closed"):
        full.judge_connect("asleep", "Status: \u00d7 Failed to connect\nIssue: closed", 2.0)


def _result(said, **more):
    return {"result": {"content": [{"type": "text", "text": said}], **more}}


def test_only_something_found_is_an_answer():
    found = _result(json.dumps({"results": [{"id": 1}]}))
    assert full.found_in(found, "results") == [{"id": 1}]
    assert full.found_in(found, "entities") is None
    assert full.found_in(_result(json.dumps({"results": []})), "results") is None
    assert full.found_in(_result("the stack isn't up", isError=True), "results") is None
    assert full.found_in(_result("plain words"), "results") is None
    assert full.found_in({"error": {"code": -1}}, "results") is None


# --- a terminal


@pytest.mark.parametrize(
    "text, answer",
    [
        ("Remove it? [y/N] ", "y"),
        ("Remove it? [Y/n]", "y"),
        ("Remove \x1b[1mit\x1b[0m? [y/N] \x1b[?2004h", "y"),
        ("Delete?\n  Type \x1b[1;31mdelete\x1b[0m to confirm: ", "delete"),
        ("Remove it? [y/N] y\r\n", None),
        ("Remove it? [y/N] y\r\nworking", None),
        ("Type everything to confirm: ", None),
        ("", None),
    ],
)
def test_a_question_is_answered_once_it_is_there(text, answer):
    assert full.answer_to(text) == answer


TALKER = """
import sys, termios, time
def ask(prompt):
    print(prompt, end="", flush=True)
    return input()
print("a list [y/N] of things", flush=True)
time.sleep(0.2)
print("first? [y/N] ", end="", flush=True)
termios.tcflush(sys.stdin, termios.TCIFLUSH)
got = [input(), ask("second? [Y/n] "), ask("sure?\\n  Type delete to confirm: ")]
print("got", got, sys.stdin.isatty(), flush=True)
sys.exit(3)
"""


def test_a_whole_conversation_in_a_real_terminal(tmp_path):
    (tmp_path / "talker.py").write_text(TALKER)
    argv = [sys.executable, str(tmp_path / "talker.py")]
    said, code, asked = full.converse(argv, tmp_path, dict(os.environ), 30)
    assert "got ['y', 'y', 'delete'] True" in said and code == 3
    assert [question.split("?")[0] for question in asked[:2]] == ["first", "second"]
    assert len(asked) == 3


def test_a_question_it_doesnt_know_ends_in_time_with_what_was_said(tmp_path):
    argv = [sys.executable, "-c", "input('your name: ')"]
    with pytest.raises(nightly.Wrong, match="(?s)more than 2 seconds.*your name"):
        full.converse(argv, tmp_path, dict(os.environ), 2)


# --- the Windows side, on a computer that is played

SERVER = """
import json, sys
tries = 0
for line in sys.stdin:
    got = json.loads(line)
    if "id" not in got:
        continue
    print("a log line that isn't JSON", flush=True)
    text, bad = "{}", False
    if got["method"] == "tools/call":
        tries += 1
        key = "results" if got["params"]["name"] == "vector_search" else "entities"
        text, bad = (json.dumps({key: [1, 2]}), False) if tries > 2 else ("it isn't up", True)
    answer = {"content": [{"type": "text", "text": text}], "isError": bad}
    print(json.dumps({"jsonrpc": "2.0", "id": got["id"], "result": answer}), flush=True)
"""


class Windows(nightly.Computer):
    """A Windows with both Claudes and with an embeddington in WSL2. Its files are real.

    Attributes:
        steps: The inside steps that were asked for, with their words.
        instead: ``{step: function}`` that is called after what the step does.
        claude_reads: The name of the settings file that Claude Code prefers.
    """

    def __init__(self, tmp_path):
        tools = tmp_path / "tools"
        tools.mkdir()
        self.tools = tools
        (tools / "server.py").write_text(SERVER)
        wsl = tools / "wsl.exe"
        wsl.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{tools}/server.py'\n")
        wsl.chmod(0o755)
        path = f"{tools}:{os.environ['PATH']}"
        super().__init__({"PATH": path}, sleep=lambda _s: None, script="ci_windows_full.py")
        self.steps, self.instead, self.stops = [], {}, 0
        self.claude_reads, self.status = ".config.json", "\u221a Connected"
        self.left, self.files = [], [full.code_file(), full.desktop_file()]

    def _code_file(self, env):
        config = (env or {}).get("CLAUDE_CONFIG_DIR")
        newer = (Path(config) if config else Path.home() / ".claude") / self.claude_reads
        plain = Path(config) / ".claude.json" if config else full.code_file()
        return newer if newer.exists() else plain

    def run(self, argv, *, cwd=None, env=None, **_how):
        assert all(isinstance(word, str) for word in argv)
        if argv[0] == str(full.claude_exe()):
            assert Path(cwd).is_dir() and full.claude_exe().exists()
            if argv[1:] == ["--version"]:
                return "2.1.358"
            assert argv[1:3] == ["mcp", "get"]
            there = argv[3] in full.servers(self._code_file(env))
            scope = f"{argv[3]}:\n  Scope: User config\n  Status: {self.status}\n"
            return scope if there else f"No MCP server found with name: {argv[3]}"
        assert argv[:4] == ["cmd.exe", "/c", "mklink", "/J"]
        os.symlink(argv[5], argv[4])
        return ""

    def powershell(self, script, what, **_how):
        if what == "install Claude Code":
            full.put(full.claude_exe(), {})
        elif what == "install Claude Desktop":
            full.desktop_file().parent.mkdir(parents=True)
        return "\n".join(["emb-none", *self.left, "emb-end"])

    def tasks(self, quiet=False):
        return []

    def task(self, quiet=False):
        return "a task"

    def stop_wsl(self):
        self.stops += 1

    def step(self, name, *words, env=None, **_how):
        assert name in full.INSIDE
        self.steps.append((name, *words))
        code, desktop = self._code_file(env), full.desktop_file()
        new, source = full.ours(full._root(moved=True)), full.ours(nightly.SOURCE)
        does = {
            "connect-source": {code: source},
            "disconnect-source": {code: None},
            "install": {code: full.ours(ROOT_THERE)},
            "approve": {desktop: full.ours(ROOT_THERE)},
            "moved": {code: new},
            "update-elsewhere": {code: new},
            "remove-elsewhere": {code: None},
            "ours-again": {code: new, desktop: new},
            "uninstall": {code: None, desktop: None},
        }
        for file, entry in does.get(name, {}).items():
            full.put(file, {full.NAME: entry})
        if name in self.instead:
            self.instead[name]()
        return ""


@pytest.fixture
def played(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "person"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "person" / "roaming"))
    monkeypatch.setattr(full, "WORK", tmp_path / "work")
    monkeypatch.setattr(full, "AWAY", tmp_path / "ci elsewhere")
    monkeypatch.setattr(full, "_drop_link", os.unlink)  # a junction is a link here
    monkeypatch.setattr(nightly, "_free", lambda: None)
    monkeypatch.setattr(nightly, "evidence", lambda _pc: print("the evidence"))
    return Windows(tmp_path)


def _proofs():
    """All but the first two, which are the other test's."""
    assert [proof for _, proof in full.PROOFS[:2]] == [
        nightly.make_distro,
        nightly.container_runtime,
    ]
    return full.PROOFS[2:]


def test_everything_right_passes_every_proof(played, capsys):
    assert full.run_proofs(played, _proofs()) == 0
    said = capsys.readouterr().out
    assert said.splitlines()[-1].startswith("== PASSED: 14 of 14 proofs passed")
    assert [line for line in said.splitlines() if full.re.match(r"OK \d", line)] == [
        f"OK {number} of 14: {what}" for number, (what, _) in enumerate(_proofs(), 1)
    ]
    assert "with WSL2 awake: connected after" in said and "after stop 3 of WSL2: conn" in said
    assert "vector_search answers from the databases after" in said and "at try 3" in said
    first = [line for line in said.splitlines() if "the first question, asked at once" in line]
    assert len(first) == 2 and first[0].strip() == first[1]  # when it was asked, and at the end
    assert full.re.search(r"vector_search, after \d+\.\d s says: it isn't up$", first[1])
    assert "FAIL" not in said and played.stops == full.SLEEPS + 1
    assert [step for step, *_ in played.steps] == [
        *["connect-source", "disconnect-source"] * 2,
        *["junction", "held-open", "install", "approve", "ready", "moved"],
        *["update-elsewhere", "remove-elsewhere", "update-beside", "remove-beside"],
        *["ours-again", "ready", "uninstall", "gone"],
    ]
    assert "a server of ours ran during the uninstall, and ended with its client" in said


def _touch(file, name=full.OTHER_NAME, entry=None):
    return lambda: full.put(file(), {name: entry})


@pytest.mark.parametrize(
    "step, does, fault",
    [
        ("connect-source", _touch(full.code_file, full.NAME, {}), "is in .*claude.json too"),
        ("disconnect-source", _touch(full.code_file), "other in"),
        ("held-open", _touch(full.desktop_file, full.NAME, {}), "still in Claude Desktop"),
        ("install", _touch(full.desktop_file, "new", {}), "changed without a person's yes"),
        ("install", _touch(full.code_file, full.NAME), "should be"),
        ("approve", _touch(full.desktop_file, full.NAME), "should be"),
        ("approve", _touch(full.desktop_file), "other in"),
        ("moved", _touch(full.desktop_file, full.NAME), "changed without a person's yes"),
        ("moved", _touch(full.code_file, full.NAME, full.ours(ROOT_THERE)), "new place"),
        ("update-elsewhere", _touch(full.code_file, full.NAME), "changed too"),
        ("update-beside", _touch(full.code_file, full.NAME), "update-beside changed another"),
        ("remove-beside", _touch(full.desktop_file, full.NAME), "changed without"),
        ("ours-again", _touch(full.code_file, full.NAME), "should be"),
        ("uninstall", _touch(full.code_file, full.NAME, {}), "is still in"),
        ("uninstall", _touch(full.desktop_file, "x", full.ours("/a")), "still starts"),
        ("uninstall", _touch(full.desktop_file), "other in"),
    ],
)
def test_each_fault_stops_it_with_the_settings_and_the_evidence(played, capsys, step, does, fault):
    played.instead[step] = does
    assert full.run_proofs(played, _proofs()) == 1
    said = capsys.readouterr().out
    [failed] = [line for line in said.splitlines() if line.startswith("FAIL ")]
    assert full.re.search(fault, failed), failed
    assert "-- the servers in " in said and "the evidence" in said
    assert full.re.search(r"== FAILED: \d+ of 14 proofs passed", said.splitlines()[-1])


def test_a_claude_code_that_reads_the_other_file_is_a_fault_of_the_installer(played, capsys):
    played.claude_reads = "nothing.json"
    assert full.run_proofs(played, _proofs()) == 1
    assert "Claude Code on Windows knows ['ci-older']" in capsys.readouterr().out


def test_all_times_are_measured_also_when_one_is_wrong(played, capsys):
    played.instead["ready"] = lambda: setattr(played, "status", "\u00d7 Failed to connect")
    assert full.run_proofs(played, _proofs()) == 1
    assert sum(line.startswith("FAULT ") for line in played.kept) == 4


def test_what_still_runs_in_windows_is_a_fault(played, capsys):
    played.left = ["emb-runs wsl.exe -d Ubuntu-24.04 embeddington"]
    assert full.run_proofs(played, _proofs()) == 1
    assert "still runs in Windows" in capsys.readouterr().out


def test_the_junction_is_gone_after_a_fault_too(played):
    def bad():
        assert full.desktop_file().parent.is_symlink()
        raise nightly.Wrong("no")

    played.instead["junction"] = bad
    assert full.run_proofs(played, _proofs()) == 1
    assert full.desktop_file().is_file() and not full.desktop_file().parent.is_symlink()


def test_a_computer_of_somebody_is_not_looked_into(played, capsys):
    def somebodys(_pc):
        raise nightly.NotOurs("somebody is here")

    assert full.run_proofs(played, [("one", somebodys)]) == 1
    said = capsys.readouterr().out
    assert "the evidence" not in said and "-- the servers" not in said
    assert "0 of 1 proofs passed" in said


def test_a_server_that_never_has_an_answer_is_given_up(played, monkeypatch):
    full.put(full.code_file(), {full.NAME: full.ours(ROOT_THERE)})
    monkeypatch.setattr(full, "ANSWER_SECONDS", 1)
    monkeypatch.setattr(full, "found_in", lambda *_: None)
    with pytest.raises(nightly.Wrong, match="vector_search has no real answer after"):
        full.tool(played)


def test_an_answer_at_the_first_try_is_said_as_such(played, capsys):
    full.put(full.code_file(), {full.NAME: full.ours(ROOT_THERE)})
    played.tools.joinpath("server.py").write_text(SERVER.replace("tries > 2", "tries > 0"))
    full.tool(played)
    assert full.re.search(
        r"asked at once, vector_search, after \S+ s has an answer", played.kept[1]
    )


def test_every_new_reason_for_no_answer_is_shown_once(played, monkeypatch, capsys):
    full.put(full.code_file(), {full.NAME: full.ours(ROOT_THERE)})
    text = '"it waits %d.5 s" % tries if tries < 3 else "another reason"'
    server = SERVER.replace("tries > 2", "tries > 4").replace('"it isn\'t up"', f"({text})")
    played.tools.joinpath("server.py").write_text(server)
    full.tool(played)
    said = capsys.readouterr().out
    assert said.count("it waits") == 1 and said.count("another reason") == 1


def test_a_server_that_had_to_be_killed_is_noted_with_the_seconds(played, monkeypatch):
    full.put(full.code_file(), {full.NAME: full.ours(ROOT_THERE)})
    stays = SERVER + "\nimport time\ntime.sleep(60)\n"
    played.tools.joinpath("server.py").write_text(stays)
    monkeypatch.setattr(full, "END_SECONDS", 0.5)
    full.tool(played)
    assert full.re.search(r"NOTE the server had to be killed: .*0.5 s after", played.kept[-1])


def test_a_server_that_ends_shows_what_it_said(tmp_path):
    argv = [sys.executable, "-c", "import sys; sys.exit('no such folder')"]
    with pytest.raises(nightly.Wrong, match="no such folder"):
        with full.Talk(argv, dict(os.environ)) as talk:
            talk.hello()


def test_the_whole_run_uses_this_scripts_own_steps(monkeypatch):
    seen = []
    monkeypatch.setattr(full, "run_proofs", lambda pc, proofs: seen.append((pc, proofs)) or 5)
    assert THE_WHOLE_RUN({"A": "b"}) == 5
    [(pc, proofs)] = seen
    monkeypatch.setattr(pc, "run", lambda argv, **how: (argv, how["env"]))
    argv, env = pc.step("ready", "a", env={"C": "d"})
    assert proofs is full.PROOFS and env == {"C": "d"}
    assert argv[argv.index("python3") :] == [
        *["python3", "-u", "/home/tester/src/scripts/ci_windows_full.py", "--inside", "ready", "a"]
    ]


def test_every_inside_step_is_asked_for_by_somebody():
    text = (ROOT / "scripts" / "ci_windows_full.py").read_text()
    asked = set(full.re.findall(r'pc\.step\(\s*"([a-z-]+)"', text))
    others = {"runtime", "evidence", "findings", "update-beside", "remove-beside"}
    assert asked | others == set(full.INSIDE)


def test_the_scripts_for_powershell_have_nothing_left_to_fill_in():
    for script in (full.STOP_DESKTOP, full.RUNNING, full.DESKTOP_INSTALL, full.CLAUDE_INSTALL):
        assert script.count("{") == script.count("}") and "<" not in script
        assert script.isascii()
    assert full.HOLD.count("<file>") == full.HOLD.count("<flag>") == 1
    assert full.HOLD.count("'<share>'") == 1


# --- the steps inside, with the product's own code


@pytest.fixture
def linux(tmp_path, monkeypatch):
    """The product in a WSL2 whose Windows is played."""
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-24.04")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("EMBEDDINGTON_HOME", raising=False)
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    windows_side.forget()
    machine = Machine(tmp_path)
    monkeypatch.setattr(full, "_product", lambda: (windows_claude, windows_side, machine))
    full.put(machine.file, {full.OTHER_NAME: full.OTHER})
    yield machine
    windows_side.forget()


def test_the_installer_connects_and_disconnects_the_commit_under_test(linux):
    full.in_connect_source("here")
    assert full._starts(linux.servers[full.NAME]) == full.ours(nightly.SOURCE)
    full.in_disconnect_source("here")
    assert full.NAME not in linux.servers


def test_a_folder_in_windows_that_didnt_arrive_is_no_proof(linux):
    with pytest.raises(nightly.Wrong, match="should end in claude elsewhere"):
        full.in_connect_source("elsewhere")


def test_the_installer_reads_the_file_behind_a_junction(linux, capsys):
    away = linux.file.parent.with_name("away")
    linux.file.parent.rename(away)
    linux.file.parent.symlink_to(away)
    full.in_junction()
    assert "it reads the file through the junction" in capsys.readouterr().out


def test_an_installer_that_sees_no_claude_desktop_there_is_wrong(tmp_path, linux, monkeypatch):
    bare = Machine(tmp_path / "bare", desktop=False)
    monkeypatch.setattr(full, "_product", lambda: (windows_claude, windows_side, bare))
    with pytest.raises(nightly.Wrong, match="isn't installed"):
        full.in_junction()


def test_a_folder_that_wasnt_looked_into_is_said(tmp_path, linux, monkeypatch, capsys):
    unseen = Machine(tmp_path / "unseen", desktop=False, unseen=[DESKTOP_DIR])
    monkeypatch.setattr(full, "_product", lambda: (windows_claude, windows_side, unseen))
    full.in_junction()
    assert "it says that it didn't look" in capsys.readouterr().out


@pytest.fixture
def holding(linux, monkeypatch):
    """While the file is held, others can't read or can't replace it. ``held`` turns that off."""
    state = SimpleNamespace(held=True, shares=[])
    replaces, reads = os.replace, Path.read_text
    linux.drives[PROFILE] = linux.folder

    @full.contextlib.contextmanager
    def held(_side, theirs, flag_theirs, flag, share):
        assert theirs == rf"{DESKTOP_DIR}\claude_desktop_config.json"
        assert flag_theirs.endswith(full.LET_GO) and flag.parent == linux.folder
        state.shares.append(share)

        def replace(source, target):
            if state.held and Path(target) == linux.file:
                raise PermissionError(13, "in use", str(source), None, str(target))
            replaces(source, target)

        def read_text(path, *args, **how):
            if state.held and share == "None" and path == linux.file:
                raise PermissionError(13, "in use", str(path))
            return reads(path, *args, **how)

        with monkeypatch.context() as patched:
            patched.setattr(os, "replace", replace)
            patched.setattr(Path, "read_text", read_text)
            yield

    monkeypatch.setattr(full, "_held", held)
    return state


def test_a_held_file_is_refused_and_written_once_it_is_free(linux, holding, capsys):
    full.in_held_open()
    said = capsys.readouterr().out
    assert holding.shares == ["None", "Read"]
    assert said.count("Quit Claude Desktop") == 2
    assert "sharing None: no backup was made" in said
    assert "sharing Read: the swap itself failed, and a whole backup stays" in said
    assert full.servers(linux.file) == {full.OTHER_NAME: full.OTHER}


def test_a_file_that_wasnt_really_held_is_no_proof(linux, holding):
    holding.held = False
    with pytest.raises(nightly.Wrong, match="held open was written"):
        full.in_held_open()


def _around_the_write(monkeypatch, before=lambda: None, after=lambda: None):
    real = windows_claude.write_desktop

    def write(*args, **how):
        before()
        try:
            return real(*args, **how)
        finally:
            after()

    monkeypatch.setattr(windows_claude, "write_desktop", write)


def test_a_failed_write_that_leaves_something_is_wrong(linux, holding, monkeypatch):
    left = linux.file.parent / "x.tmp"
    _around_the_write(monkeypatch, before=lambda: left.write_text(""))
    with pytest.raises(nightly.Wrong, match="x.tmp"):
        full.in_held_open()


def test_a_file_that_changed_all_the_same_is_wrong(linux, holding, monkeypatch):
    _around_the_write(monkeypatch, after=lambda: linux.file.write_bytes(b"{}"))
    with pytest.raises(nightly.Wrong, match="changed all the same"):
        full.in_held_open()


def test_a_backup_that_isnt_whole_is_wrong(linux, holding, monkeypatch):
    def cut():
        for one in linux.file.parent.glob("*backup*"):
            one.write_bytes(b"half")

    _around_the_write(monkeypatch, after=cut)
    with pytest.raises(nightly.Wrong, match="sharing Read.*backup"):
        full.in_held_open()


def test_a_write_that_never_reached_the_swap_is_no_proof(linux, holding, monkeypatch):
    def fails(*_):
        raise PermissionError(13, "no copy")

    monkeypatch.setattr(windows_claude.desktop, "_copy_whole", fails)
    with pytest.raises(nightly.Wrong, match="sharing Read.*didn't fail at the swap"):
        full.in_held_open()


def test_a_write_to_the_free_file_has_to_arrive(linux, holding, monkeypatch):
    real = windows_claude.write_desktop

    def write(*args, **how):
        return real(*args, **how) if "again" in how else [None]

    monkeypatch.setattr(windows_claude, "write_desktop", write)
    with pytest.raises(nightly.Wrong, match="should be"):
        full.in_held_open()


def test_a_removal_from_the_free_file_has_to_arrive(linux, holding, monkeypatch):
    monkeypatch.setattr(windows_claude, "remove_desktop", lambda *_, **__: [])
    with pytest.raises(nightly.Wrong, match="wasn't taken out"):
        full.in_held_open()


HOLDER = """#!/bin/sh
echo noise
echo emb-held
while [ ! -e '{flag}' ]; do sleep 0.1; done
echo emb-let-go
"""


def test_the_program_that_holds_a_file_ends_with_the_block(tmp_path):
    flag, program = tmp_path / "flag", tmp_path / "powershell"
    program.write_text(HOLDER.format(flag=flag))
    program.chmod(0o755)
    side = SimpleNamespace(POWERSHELL=str(program), to_base64=windows_side.to_base64)
    with full._held(side, r"C:\a", r"C:\b", flag, "Read"):
        assert not flag.exists()
    assert not flag.exists()
    program.write_text("#!/bin/sh\necho it is not there\n")
    with pytest.raises(nightly.Wrong, match="couldn't hold.*it is not there"):
        with full._held(side, r"C:\a", r"C:\b", flag, "None"):
            pytest.fail("it went on")


class Linux:
    """A `Machine` of the other test that is played: it keeps its commands and answers them."""

    def __init__(self, folder):
        self.home, self.work, self.env = folder / "h", folder / "w", dict(os.environ)
        for one in (self.home, self.work):
            one.mkdir()
        self.command, self.origin = self.home / "embeddington", self.work / "origin.git"
        self.clone, self.ran, self.answered = self.home / "my stuff" / "embeddington", [], []
        self.windows = {"code": "registered", "desktop": "registered"}
        self.old = full.OLD_DESKTOP
        self.result = {"exit_code": 3, "receipt": ["fine"], "pending": [], "errors": []}

    def leftovers(self):
        return []

    def run(self, *cmd, **how):
        self.ran.append((*map(str, cmd),))
        if cmd[0] == "mv":
            cmd[1].rename(cmd[2])
        uses = f"  Claude Code on Windows uses the new folder\n{self.old}"
        return f"embeddington now lives in {self.clone}.\n{uses}"

    def document(self, *cmd, **how):
        self.ran.append((*map(str, cmd),))
        if "--plan" in cmd:
            option = {"value": "small", "reason": "498 MB download"}
            ids = ("updates", "windows_claude_code", "windows_claude_desktop", "path_entry")
            asked = [{"id": one} for one in ids]
            return {"questions": [*asked, {"id": "releases", "options": [option]}]}
        if "status" in cmd:
            return {"claude": {"windows": self.windows}}
        if "pending" in cmd:
            kinds = ("desktop-config", "schedule-install")
            return {"pending": [{"id": f"{kind}-1", "kind": kind} for kind in kinds]}
        if "propose" in cmd:
            return {"proposal": {"id": "desktop-config-2"}}
        if "check" in cmd:
            rows = [{"name": name, "ok": True} for name in ("containers", "embed", "stores")]
            return {"preflight": [], "rows": rows}
        status = {"claude": {"windows": self.windows}}
        return {**self.result, "status": status}

    def answer(self, answer, *cmd, **how):
        self.answered.append((answer, *map(str, cmd[1:])))


@pytest.fixture
def m(linux, tmp_path, monkeypatch):
    m = Linux(tmp_path)
    ci = SimpleNamespace(
        prepare=lambda _m: None, INSTALL_TIMEOUT=1, _state_dir=lambda _m: tmp_path / "state"
    )
    monkeypatch.setattr(nightly, "_machine", lambda: (ci, m))
    monkeypatch.setattr(nightly, "_wait_for_runtime", lambda: None)
    monkeypatch.setattr(nightly, "_our_lines", lambda _m: [])
    monkeypatch.setattr(full, "_disk", lambda: None)
    return m


def test_the_install_answers_with_both_claudes_and_the_smallest(m):
    m.windows["desktop"] = "not registered"
    full.in_install()
    assert json.loads((m.work / "answers.json").read_text()) == {
        "releases": "small",
        "updates": "on",
        "windows_claude_code": "yes",
        "windows_claude_desktop": "config",
        "path_entry": "no",
    }
    m.windows["desktop"] = "registered"
    with pytest.raises(nightly.Wrong, match="waits for a person"):
        full.in_install()


def test_both_changes_get_a_persons_yes(m):
    full.in_approve()
    assert m.answered == [
        ("y", "approve", "desktop-config-1"),
        ("y", "approve", "schedule-install-1"),
    ]


def test_the_move_is_done_as_the_docs_say_and_every_step_reports_desktop(m):
    m.clone.mkdir(parents=True)
    m.windows["desktop"] = "out of date"
    m.result["receipt"] = [f"  {full.OLD_DESKTOP}: run"]
    full.in_moved()
    new = m.home / "new place" / "embeddington"
    assert new.is_dir() and full._machine()[1].clone == new
    assert (str(new / ".venv/bin/embeddington-setup"), "--moved") in m.ran
    m.old = ""
    with pytest.raises(nightly.Wrong, match="it should say"):
        full._says(m.run("x"), full.OLD_DESKTOP)


def test_another_systems_entries_stay_through_the_installers_own_removal(linux, m):
    its = full.ours(str(m.clone))
    its["args"] = ["Debian" if word == nightly.DISTRO else word for word in its["args"]]
    linux.write({"mcpServers": {full.NAME: its}})
    full.put(linux.file, {full.NAME: its})
    full.in_remove_beside()
    assert linux.servers[full.NAME] == its and linux.desktop_entry() == its
    full.in_ours_again()
    assert full._starts(linux.servers[full.NAME]) == full.ours(str(m.clone))
    assert m.answered == [("y", "approve", "desktop-config-2")]
    with pytest.raises(nightly.Wrong, match="nothing was written|expected"):
        full.put(linux.file, {full.NAME: full.ours(str(m.clone))})
        full.in_remove_beside()


ASKED = ["from Claude Code on Windows? [y/N]", "out of Claude Desktop on Windows? [y/N]"]
SERVER_LINE = "12 /x/.mcp-venv/bin/python /x/mcp/server.py"


def _running(monkeypatch, *lines):
    found = SimpleNamespace(stdout="".join(f"{line}\n" for line in lines))
    monkeypatch.setattr(full.subprocess, "run", lambda *_a, **_h: found)


def test_the_uninstall_has_to_ask_about_both(m, monkeypatch):
    asked = list(ASKED)
    monkeypatch.setattr(full, "converse", lambda *_: ("Removed: all", 0, asked))
    _running(monkeypatch, SERVER_LINE)
    full.in_uninstall()
    asked.pop()
    with pytest.raises(nightly.Wrong, match="didn't ask about Claude Desktop"):
        full.in_uninstall()


def test_an_uninstall_without_a_running_server_is_no_proof(m, monkeypatch):
    monkeypatch.setattr(full, "converse", lambda *_: pytest.fail("it went on"))
    _running(monkeypatch)
    with pytest.raises(nightly.Wrong, match="no server of ours runs"):
        full.in_uninstall()


def test_a_server_that_outlives_its_client_is_wrong(monkeypatch):
    monkeypatch.setattr(full.time, "sleep", lambda _s: None)
    _running(monkeypatch)
    full.in_gone()
    _running(monkeypatch, SERVER_LINE)
    with pytest.raises(nightly.Wrong, match="still runs.*mcp/server.py"):
        full.in_gone()


# --- what a failure prints


def test_a_failed_step_shows_what_it_called(monkeypatch, capsys):
    monkeypatch.setattr(full, "CALLED", [])
    done = {
        "a": SimpleNamespace(rc=0, out="fine", err=""),
        "claude.exe": SimpleNamespace(rc=3, out="o" * 5000 + "the end", err="it broke"),
    }

    def step(word):
        run = full._noting(lambda cmd, **_how: done[cmd[0]])
        assert run(["a", "x" * 900], timeout=3) is done["a"]
        run(["claude.exe", "mcp", "add"])
        raise nightly.Wrong(f"no {word}")

    assert nightly.inside("step", ["luck"], {"step": full._telling(step)}) == 1
    said = capsys.readouterr().out
    assert "exit code 3" in said and "the end" in said and "stderr: it broke" in said
    assert "claude.exe mcp add" in said and "FAIL inside, step: no luck" in said
    assert len(said) < 4000


def test_a_call_that_didnt_end_is_shown_too(monkeypatch, capsys):
    monkeypatch.setattr(full, "CALLED", [])

    def hangs(cmd, **_how):
        raise subprocess.TimeoutExpired(cmd, 30, output=b"so far")

    with pytest.raises(subprocess.TimeoutExpired):
        full._noting(hangs)(["powershell.exe"])
    full._show_called()
    said = capsys.readouterr().out
    assert "powershell.exe" in said and "TimeoutExpired" in said and "so far" in said


def test_a_good_step_is_silent_about_its_calls(monkeypatch, capsys):
    monkeypatch.setattr(full, "CALLED", ["something"])
    full._telling(lambda: None)()
    assert capsys.readouterr().out == ""


def test_a_silent_windows_is_asked_for_its_reason(linux, monkeypatch):
    asked = []
    monkeypatch.setattr(nightly, "_tell_powershell", lambda *what: asked.append(what))
    linux.silent()
    windows_side.forget()
    with pytest.raises(nightly.Wrong, match="doesn't answer"):
        full._look()
    assert len(asked) == 1


def test_a_server_that_claude_cant_reach_is_started_directly_once(played, monkeypatch, capsys):
    broken = [sys.executable, "-c", "import sys; sys.exit('no such folder')"]
    entry = {"command": broken[0], "args": broken[1:]}
    full.put(full.code_file(), {full.NAME: entry})
    full.claude_exe().parent.mkdir(parents=True)
    full.claude_exe().write_text("")
    full.WORK.mkdir()
    played.status, played.code = "\u00d7 Failed to connect", 7
    with pytest.raises(nightly.Wrong):
        full.connects(played)
    said = capsys.readouterr().out
    assert said.count("no such folder") == 1 and "exit code 1" in said
    assert "claude.exe ended with exit code 7" in said


def test_the_computer_keeps_the_last_exit_code(monkeypatch):
    monkeypatch.setattr(nightly, "subprocess", subprocess)
    pc = nightly.Computer(dict(os.environ))
    pc.run([sys.executable, "-c", "raise SystemExit(4)"], good=None)
    assert pc.code == 4


def test_a_command_starts_in_the_folder_it_is_given(tmp_path, monkeypatch):
    monkeypatch.setattr(nightly, "subprocess", subprocess)
    pc = nightly.Computer(dict(os.environ))
    asked = [sys.executable, "-c", "import os; print(os.getcwd())"]
    assert pc.run(asked, cwd=tmp_path) == str(tmp_path.resolve())
    assert pc.run(asked) == os.getcwd()
