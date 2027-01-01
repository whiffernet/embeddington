"""scripts/ci_wsl_nightly.py, as far as it can be tried without Windows.

The real thing turns the clock and ends by deleting embeddington's data, so it runs on GitHub's
own Windows machines only. Here are its guards, its reading of what Windows prints, the order of
its steps on a computer that is played, and its stand-in for the update with a real shell.
"""

import base64
import importlib.util
import io
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath

import pytest

from installer import schedule, windows_task
from installer.engine import context
from installer.runner import RunResult
from tests.installer.test_schedule_wsl2 import Wsl
from tests.installer.test_windows_task import (
    NO_POWERSHELL,
    linux_user,  # noqa: F401 (an autouse fixture)
    switched_off,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci_wsl_nightly.py"
_spec = importlib.util.spec_from_file_location("ci_wsl_nightly", SCRIPT)
ci = importlib.util.module_from_spec(_spec)
sys.modules["ci_wsl_nightly"] = ci  # its dataclass looks itself up there
_spec.loader.exec_module(ci)

ON_A_RUNNER = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}
MODULES = base64.b64encode(
    "[Console]::Out.WriteLine($env:PSModulePath)".encode("utf-16-le")
).decode()
NEVER = "1999-11-30T00:00:00"


def _b64(text):
    return base64.b64encode(text.encode()).decode()


def _xml(time="05:43"):
    return windows_task.task_xml(
        "/home/tester/a b", distro=ci.DISTRO, user="tester", time=time, env={}, home="/home/tester"
    )


def _line(state=3, last=NEVER, enabled=True, xml=None, result=267011):
    name = _b64("embeddington update - runneradmin - Ubuntu-24.04 - tester")
    return f"emb-task {name} {state} {result} {last} {enabled} {_b64(xml or _xml())}"


@pytest.fixture(autouse=True)
def nothing_starts(monkeypatch):
    """A test that forgot to play a command must fail, not run it."""

    def refuse(*args, **_how):
        raise AssertionError(f"a real command was started: {args}")

    monkeypatch.setattr(ci.subprocess, "run", refuse)


# --- the guards


@pytest.mark.parametrize(
    "env, system",
    [
        ({}, "nt"),
        ({"GITHUB_ACTIONS": "true"}, "nt"),
        ({"RUNNER_ENVIRONMENT": "github-hosted"}, "nt"),
        ({**ON_A_RUNNER, "RUNNER_ENVIRONMENT": "self-hosted"}, "nt"),
        ({**ON_A_RUNNER, "GITHUB_ACTIONS": "false"}, "nt"),
        (ON_A_RUNNER, "posix"),
    ],
)
@pytest.mark.parametrize("argv", [[], ["--quick"], ["--force"]])
def test_it_refuses_every_other_machine(env, system, argv, monkeypatch, capsys):
    monkeypatch.setattr(ci, "prove", lambda *_: pytest.fail("it went on"))
    assert ci.main(argv, env, system) == 1
    assert "Nothing was done" in capsys.readouterr().out


def test_it_runs_on_githubs_own_windows_machine(monkeypatch):
    seen = []
    monkeypatch.setattr(ci, "prove", lambda _pc, steps: seen.append(steps) or 0)
    assert ci.main([], ON_A_RUNNER, "nt") == 0
    assert ci.main(["--quick"], ON_A_RUNNER, "nt") == 0
    assert seen == [[*ci.CHEAP, *ci.REAL], ci.CHEAP]


def test_an_unknown_argument_starts_nothing(monkeypatch):
    monkeypatch.setattr(ci, "prove", lambda *_: pytest.fail("it went on"))
    assert ci.main(["--fast"], ON_A_RUNNER, "nt") == 2


@pytest.fixture
def marked(tmp_path):
    """A mark and a /proc/version as the Windows side leaves them, owned by whoever runs this."""
    mark, version = tmp_path / "mark", tmp_path / "version"
    mark.write_text(ci.MARK_TEXT + "\n")
    version.write_text("Linux version 6.6.87.2-microsoft-standard-WSL2")
    return {"mark": mark, "version": version, "owner": os.getuid()}


def test_the_inside_part_runs_with_the_mark(marked):
    assert ci.refusal_inside(**marked) is None


@pytest.mark.parametrize("fault", ["no mark", "other text", "not root's", "not WSL2"])
def test_the_inside_part_refuses_without_the_mark(marked, fault):
    if fault == "no mark":
        marked["mark"].unlink()
    elif fault == "other text":
        marked["mark"].write_text("yes")
    elif fault == "not root's":
        marked["owner"] += 1
    else:
        marked["version"].write_text("Linux version 7.0.0-generic")
    assert "Nothing was done" in ci.refusal_inside(**marked)


@pytest.mark.parametrize("name", sorted(ci.INSIDE))
def test_no_inside_step_runs_here(name, monkeypatch, tmp_path):
    monkeypatch.setitem(ci.INSIDE, name, lambda *_: pytest.fail("it ran"))
    monkeypatch.setattr(ci.refusal_inside, "__defaults__", (tmp_path / "none", tmp_path / "v", 0))
    assert ci.main(["--inside", name], ON_A_RUNNER) == 1


def test_an_existing_task_or_distribution_stops_it():
    pc = Played(tasks=[_line()])
    with pytest.raises(ci.Wrong, match="task on this computer already"):
        ci.make_distro(pc)
    pc = Played(said={"wsl.exe --list --quiet": f"docker-desktop\n{ci.DISTRO}\n"})
    with pytest.raises(ci.Wrong, match="distribution .* already"):
        ci.make_distro(pc)
    assert not any("--install" in call for call in pc.calls)


# --- reading


def test_a_task_is_read():
    (task,) = ci.read_tasks(f"{_line(state=4, last='2027-01-01T05:43:01', result=0)}\nemb-end")
    assert task.name.endswith("Ubuntu-24.04 - tester")
    assert (task.going, task.enabled, task.last) == (True, True, "2027-01-01T05:43:01")
    ci._headless(task)


def test_no_tasks_and_a_list_that_stopped_halfway_differ():
    assert ci.read_tasks("emb-end") == []
    with pytest.raises(ci.Wrong):
        ci.read_tasks("")
    with pytest.raises(ci.Wrong):
        ci.read_tasks(_line())
    with pytest.raises(ci.Wrong, match="a line"):
        ci.read_tasks("emb-task x\nemb-end")


def test_an_action_with_a_window_is_wrong():
    shown = _xml().replace(ci.CONHOST, r"C:\Windows\System32\wsl.exe")
    with pytest.raises(ci.Wrong, match="console window"):
        ci._headless(ci.read_tasks(f"{_line(xml=shown)}\nemb-end")[0])


def test_a_distribution_is_found_only_by_its_whole_name():
    assert ci.has_distro(f"Debian\n{ci.DISTRO}\n")
    assert not ci.has_distro(f"{ci.DISTRO}-old\nThere are no running distributions.")
    assert ci.has_distro(ci.decoded(f"{ci.DISTRO}\r\n".encode("utf-16-le")))


def test_powershells_errors_are_read_without_the_xml_around_them():
    raw = (
        b'before\r\n#< CLIXML\r\n<Objs Version="1.1.0.1" '
        b'xmlns="http://schemas.microsoft.com/powershell/2004/04">'
        b'<Obj S="progress" RefId="0"><MS><S N="a">Preparing modules</S></MS></Obj>'
        b'<S S="Error">No task &amp; no luck._x000D__x000A_</S><S S="Error">At line:1</S></Objs>'
    )
    assert ci.decoded(raw) == "before\nNo task & no luck.\nAt line:1"
    assert ci.decoded(b"#< CLIXML\r\n<Objs broken></Objs>") == "<Objs broken></Objs>"


def test_a_task_is_read_as_windows_writes_it():
    xml = '<?xml version="1.0" encoding="UTF-16"?>\r\n' + _xml()
    assert ci.read_tasks(f"{_line(xml=xml)}\r\nemb-end\r\n")[0].action[0] == ci.CONHOST


def test_every_sign_can_be_printed_with_windows_own_code_page(monkeypatch):
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(ci, "prove", lambda *_: ci.note("\u2714 \ufffd \u00e9") or 0)
    assert ci.main([], ON_A_RUNNER, "nt") == 0
    assert "\u2714 \ufffd \u00e9" in out.buffer.getvalue().decode("utf-8")


@pytest.mark.parametrize(
    "now, seconds, at",
    [("10:00:00", 60, "10:01"), ("10:00:01", 60, "10:02"), ("23:59:10", 90, "00:01")],
)
def test_the_time_is_a_whole_minute_far_enough_away(now, seconds, at):
    now = datetime.fromisoformat(f"2027-01-01T{now}")
    when = ci.soon(now, seconds)
    assert f"{when:%H:%M:%S}" == f"{at}:00"
    assert seconds <= (when - now).total_seconds() < seconds + 60


def test_a_windows_folder_is_found_from_linux():
    assert ci.mounted(r"D:\a\embeddington\embeddington") == "/mnt/d/a/embeddington/embeddington"
    with pytest.raises(ci.Wrong):
        ci.mounted(r"\\server\share\a")


def test_powershell_7s_folders_are_left_out_unless_asked_for():
    pc = ci.Computer({"PSMODULEPATH": r"c:\program files\powershell\7\Modules;C:\x", "A": "b"})
    assert pc.env == {"A": "b", "WSL_UTF8": "1"} and "powershell\\7" in pc.ps7["PSMODULEPATH"]
    pc = ci.Computer({"PSModulePath": r"C:\x"})
    assert pc.ps7["PSModulePath"] == r"C:\Program Files\PowerShell\7\Modules;C:\x"


# --- running


def _played_run(monkeypatch, code=0, out=b"", raises=None):
    seen = []

    def run(argv, *, timeout, env, stdout=None, stderr=None):
        seen.append({"argv": argv, "timeout": timeout})
        if stdout:
            stdout.write(out)
        if raises:
            raise raises
        return subprocess.CompletedProcess(argv, code)

    monkeypatch.setattr(ci.subprocess, "run", run)
    return seen


def test_a_fault_names_the_command_its_exit_code_and_its_output(monkeypatch):
    _played_run(monkeypatch, code=7, out=b"the disk is full")
    with pytest.raises(ci.Wrong, match="(?s)`x y`.*exit code 7.*the disk is full"):
        ci.Computer({}).run(["x", "y"])
    assert ci.Computer({}).run(["x"], good=None) == "the disk is full"


def test_a_command_that_hangs_ends_with_what_it_had_printed(monkeypatch):
    _played_run(monkeypatch, out=b"halfway", raises=subprocess.TimeoutExpired("x", 1))
    with pytest.raises(ci.Wrong, match="more than 9 seconds: halfway"):
        ci.Computer({}).run(["x"], limit=9)


def test_no_command_gets_more_time_than_the_job_has_left(monkeypatch):
    seen = _played_run(monkeypatch)
    pc = ci.Computer({})
    pc.deadline = ci.time.monotonic() + 20
    pc.run(["x"], limit=3600)
    assert seen[0]["timeout"] <= 20


# --- the steps, on a computer that is played


class Played(ci.Computer):
    """A computer without commands: it keeps their names, and has the tasks it is given.

    ``tasks`` are the lines Task Scheduler prints, one list for each time it is asked; the last
    one stays. A single list of lines is there from the start.
    """

    def __init__(self, tasks=(), said=None, fails=None):
        super().__init__({}, sleep=lambda _seconds: None)
        tasks = list(tasks)
        self.lists = tasks if tasks and isinstance(tasks[0], list) else [tasks]
        self.said, self.fails, self.calls = said or {}, fails, []

    def run(self, argv, *, shown=None, **_how):
        shown = shown or " ".join(argv)
        self.calls.append(shown)
        if self.fails and self.fails in shown:
            raise ci.Wrong(f"{shown} failed")
        if "list embeddington" in shown:
            lines = self.lists.pop(0) if len(self.lists) > 1 else self.lists[0]
            return "\n".join([*lines, "emb-end"])
        return self.said.get(shown, "")

    def at(self, part):
        """Where the first command with ``part`` in it came."""
        return next(n for n, call in enumerate(self.calls) if part in call)


def test_the_first_fault_stops_it_and_the_evidence_comes(capsys):
    pc, ran = Played(fails="wsl.exe -l -v"), []

    def bad(_pc):
        raise ci.Wrong("the lights went out")

    steps = [("one", lambda _pc: ran.append(1)), ("two", bad), ("three", lambda _pc: ran.append(3))]
    assert ci.prove(pc, steps) == 1
    said = capsys.readouterr().out
    assert ran == [1] and "FAIL two: the lights went out" in said
    assert "can't be had" in said and any("--inside evidence" in call for call in pc.calls)
    assert ci.prove(pc, steps[:1]) == 0


def test_an_error_nobody_thought_of_has_its_evidence_too(capsys):
    pc = Played()
    assert ci.prove(pc, [("one", lambda _pc: 1 / 0)]) == 1
    said = capsys.readouterr().out
    assert "ZeroDivisionError" in said and "--inside evidence" in pc.calls[-1]


def test_wsl_is_stopped_before_the_task_starts_and_not_looked_into_until_it_is_over():
    now, soon = datetime.now(), datetime.now() + timedelta(seconds=90)
    started = now.isoformat(timespec="seconds")
    lists = [[_line()], [_line()], [_line(4, started)], [_line(3, started)]]
    pc = Played(lists)
    pc.see_it_run(soon, 60)
    assert pc.calls[1] == "wsl.exe --shutdown"
    assert not any("--exec" in call for call in pc.calls)
    assert sum("list embeddington" in call for call in pc.calls) == 4


def test_a_distribution_that_something_else_started_is_no_proof():
    pc = Played([_line()])
    awake = iter([False, True])
    pc.awake = lambda: next(awake)
    with pytest.raises(ci.Wrong, match="something else started"):
        pc.see_it_run(datetime.now() + timedelta(seconds=90), 60)


def test_a_time_that_has_come_already_is_no_proof():
    with pytest.raises(ci.Wrong, match="too long"):
        Played([_line()]).see_it_run(datetime.now(), 60)


def test_a_task_that_never_starts_is_named(monkeypatch):
    clock = iter(range(0, 10_000, 30))
    monkeypatch.setattr(ci.time, "monotonic", lambda: next(clock))
    pc = Played([_line()])
    with pytest.raises(ci.Wrong, match="didn't start within 180 seconds: embeddington update"):
        pc.see_it_end(pc.task(), 180, 60)


@pytest.mark.parametrize("starts", [True, False])
def test_the_clock_is_always_turned_back(monkeypatch, starts):
    real, jumped = datetime, []

    class Clock(datetime):
        @classmethod
        def now(cls):
            return real.now() + timedelta(minutes=sum(jumped))

    monkeypatch.setattr(ci, "datetime", Clock)
    monkeypatch.setattr(ci, "_turn_clock", lambda _pc, minutes: jumped.append(minutes))
    pc = Played([[_line()], []])

    def see(*_):
        if not starts:
            raise ci.Wrong("it didn't start")

    pc.see_it_end = see
    if starts:
        ci.missed(pc)
    else:
        with pytest.raises(ci.Wrong):
            ci.missed(pc)
    assert jumped == [10, -10]


def test_a_task_that_an_update_turned_on_again_is_wrong():
    with pytest.raises(ci.Wrong, match="leaves a turned-off task off"):
        ci.turned_off(Played([[_line(enabled=False)], [_line(enabled=True)]]))


def test_interop_is_turned_off_and_on_again_with_a_stop_each_time():
    pc = Played()
    ci.no_interop(pc)
    stops = [n for n, call in enumerate(pc.calls) if call == "wsl.exe --shutdown"]
    assert stops[0] < pc.at("--inside no-interop") < stops[1] < pc.at("--inside interop-back")


class WindowsPath(PureWindowsPath):
    """What `Path` is on Windows, without its disk."""

    def resolve(self):
        return self

    def write_text(self, *_args, **_how):
        return 0

    @classmethod
    def home(cls):
        return cls(r"C:\Users\runneradmin")


@pytest.fixture
def on_windows(monkeypatch):
    """The script as Windows loads it: its `Path` writes backslashes."""
    monkeypatch.setattr("pathlib.Path", WindowsPath)
    spec = importlib.util.spec_from_loader("ci_on_windows", loader=None)
    script = importlib.util.module_from_spec(spec)
    script.__file__ = r"D:\a\embeddington\embeddington\scripts\ci_wsl_nightly.py"
    monkeypatch.setitem(sys.modules, "ci_on_windows", script)
    exec(compile(SCRIPT.read_text(), script.__file__, "exec"), script.__dict__)
    monkeypatch.undo()
    monkeypatch.setitem(sys.modules, "ci_on_windows", script)
    return script


def _for_linux(script, monkeypatch):
    """Everything the whole test hands to the distribution, as (what, text) pairs."""
    real, jumped, handed = datetime, [], []

    class Clock(datetime):
        @classmethod
        def now(cls):
            return real.now() + timedelta(minutes=sum(jumped))

    monkeypatch.setattr(script, "datetime", Clock)
    monkeypatch.setattr(script, "_turn_clock", lambda _pc, minutes: jumped.append(minutes))
    monkeypatch.setattr(script, "expect", lambda *_: None)
    monkeypatch.setattr(script, "_free", lambda: None)

    class Recorded(script.Computer):
        def run(self, argv, *, shown=None, **_how):
            if "--exec" in argv:
                words = argv[argv.index("--exec") + 1 :]
                handed.append(("command", " ".join(argv)))
                handed.extend(("word", word) for word in words if words[0] != "sh")
            return "systemd\nc0ffee"  # enough for every step that reads something

        def shell(self, user, text, what, **how):
            handed.append((what, text))
            return super().shell(user, text, what, **how)

        def tasks(self, quiet=False):
            return []

        def task(self, quiet=False):
            return script.Task("one", 3, 0, NEVER, True, _xml(script.OLD_TIME))

        def turn(self, on):
            pass

        def awake(self):
            return False

        def see_it_run(self, when, limit):
            pass

        def see_it_end(self, before, starts, limit):
            pass

    pc = Recorded({}, sleep=lambda _seconds: None)
    for _, step in [*script.CHEAP, *script.REAL]:
        step(pc)
    pc.step("evidence")
    return handed


def test_no_linux_path_is_written_the_windows_way(on_windows, monkeypatch):
    handed = _for_linux(on_windows, monkeypatch)
    said = "\n".join(text for _, text in handed)
    for step in on_windows.INSIDE:
        assert f"--inside {step}" in said
    assert f"> {ci.MARK}\n" in said and "file:///mnt/d/a/embeddington/embeddington" in said
    for what, text in handed:
        # The one backslash that belongs there is printf's.
        assert "\\" not in text.replace(r"[safe]\n\tdirectory = *\n", ""), (what, text)
        assert "\r" not in text, (what, text)


def test_wsl_exe_gets_no_word_that_it_could_read_otherwise(on_windows, monkeypatch):
    words = [text for what, text in _for_linux(on_windows, monkeypatch) if what == "word"]
    assert words and all(ci.re.fullmatch(r"[\w./:-]+", word) for word in words), words


def test_every_inside_step_that_is_asked_for_exists():
    text = SCRIPT.read_text()
    asked = set(ci.re.findall(r'pc\.step\(\s*"([a-z-]+)"', text))
    assert asked == set(ci.INSIDE)


# --- the stand-in, run by a real shell


@pytest.mark.parametrize("kind", sorted(ci.FOLDERS))
def test_the_stand_in_runs_by_the_products_own_command(tmp_path, monkeypatch, kind):
    monkeypatch.undo()
    folder = ci.make_stub(tmp_path, kind)
    command = windows_task.command(folder, which=lambda _name: None, env={}, home=tmp_path)
    env = {"HOME": str(tmp_path), "PATH": os.defpath}
    subprocess.run(["/bin/sh", "-c", command], env=env, check=True, timeout=30)
    ci.check_stub(tmp_path, kind)
    with pytest.raises(ci.Wrong, match="didn't run"):  # it cleared what it read
        ci.check_stub(tmp_path, kind)


def test_a_stand_in_that_ran_elsewhere_is_wrong(tmp_path):
    (tmp_path / ci.RAN).write_text("/tmp\n--yes\nfrom-the-env-file\n")
    (tmp_path / ci.LOG).write_text(ci.STUB_SAYS)
    with pytest.raises(ci.Wrong, match="ran with"):
        ci.check_stub(tmp_path, ci.PLAIN)


# --- the cheap proofs inside the distribution, with Windows and the crontab played


@pytest.fixture
def distribution(tmp_path, monkeypatch):
    """Play the distribution: its home folder, its crontab and the Windows behind it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("WSL_DISTRO_NAME", ci.DISTRO)
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    machine = Wsl("")

    def run(cmd, **how):
        if "-Command" in cmd or cmd[0] == "/bin/sh":  # only asked to see what it says
            return RunResult(126, "", "Exec format error")
        if cmd[-1] == MODULES:
            return RunResult(0, "C:\\some\\Modules\n", "")
        if cmd == ["crontab", "-r"]:
            machine.tab = ""
            return RunResult(0, "", "")
        return machine(cmd, **how)

    monkeypatch.setattr(ci, "_product", lambda: (windows_task, schedule, run))
    windows_task.forget()
    yield machine
    windows_task.forget()


def _turn_off(machine):
    for name, xml in machine.windows.tasks.items():
        machine.windows.tasks[name] = switched_off(xml, "Settings")
    windows_task.forget()


def test_the_proof_of_our_task_holds_on_a_good_windows(distribution, capsys):
    assert ci.inside("task", ["own"]) == 0
    said = capsys.readouterr().out
    assert "OK renewing it at once changes nothing (Windows PowerShell's own folders)" in said
    assert distribution.windows.tasks == {}


def test_a_windows_that_writes_the_task_otherwise_turns_it_red(distribution, monkeypatch, capsys):
    monkeypatch.setattr(windows_task, "_same", lambda *_: False)
    assert ci.inside("task", ["own"]) == 1
    assert "expected 'unchanged', got 'refreshed'" in capsys.readouterr().out


def test_the_proof_of_a_turned_off_task(distribution, capsys):
    assert ci.inside("stub", [ci.PLAIN, "05:43"]) == 0
    assert ci.inside("reads-off", []) == 1  # it isn't turned off yet
    _turn_off(distribution)
    assert ci.inside("reads-off", []) == 0
    assert ci.inside("remove-task", []) == 0
    assert distribution.windows.tasks == {}


def test_the_proof_without_interop(distribution, capsys):
    distribution.windows.answer = NO_POWERSHELL
    assert ci.inside("no-interop", []) == 0, capsys.readouterr().out
    assert "exit code 126" in capsys.readouterr().out
    distribution.windows.answer = None
    windows_task.forget()
    assert ci.inside("no-interop", []) == 1  # Windows answers, so it isn't off
    assert ci.inside("interop-back", []) == 0


# --- judging the real runs


GOOD = {"exit_code": 3, "errors": [], "receipt": ["fine"], "pending": [{"title": "Update"}]}


def test_a_result_is_judged():
    assert ci.good_result(GOOD, (3,)) == 3
    card = {"code": "EMB-20", "summary": "no runtime"}
    for bad in (
        {**GOOD, "exit_code": 1},
        {**GOOD, "exit_code": 0},
        {**GOOD, "receipt": []},
        {**GOOD, "errors": [card]},
        {"error": card},
    ):
        with pytest.raises(ci.Wrong):
            ci.good_result(bad, (3,))


BEFORE = {"record": "old", "history": "old\n"}


def _night(**changes):
    last = {"flow": "update", "ok": True, "code": None, **changes.get("last", {})}
    how = {
        "record": json.dumps({"at": "2027-01-01T05:50:00Z", "pull": "ok"}),
        "history": f"old\n{json.dumps(last)}\n",
        "log": "--- Receipt ---",
        **{key: value for key, value in changes.items() if key != "last"},
    }
    ci.judge_night(BEFORE, **how)


def test_a_good_night_passes():
    _night()


@pytest.mark.parametrize(
    "changes",
    [
        {"history": "old\n"},
        {"history": None},
        {"last": {"flow": "install"}},
        {"last": {"ok": False, "code": "EMB-20"}},
        {"record": "old"},
        {"record": None},
        {"record": '{"pull": "failed"}'},
        {"log": None},
        {"log": "it stopped halfway"},
        {"log": "Receipt [EMB-62]"},
    ],
)
def test_a_bad_night_is_wrong(changes):
    with pytest.raises(ci.Wrong):
        _night(**changes)


def test_a_fault_inside_ends_with_a_line_and_exit_code_1(monkeypatch, capsys):
    def bad():
        raise ci.Wrong("no task")

    monkeypatch.setitem(ci.INSIDE, "task", bad)
    assert ci.inside("task", []) == 1
    assert "FAIL inside, task: no task" in capsys.readouterr().out


# --- the real steps' way through the schedule, with the installed command played


class Installed:
    """An install whose ``embeddington`` only knows its schedule and what waits."""

    command = "embeddington"

    def __init__(self, work, schedule=None, kinds=()):
        self.work, self.clone = work, work / "My Files" / "embeddington"
        self.schedule, self.kinds, self.tab, self.stuck = schedule, list(kinds), "", False

    def document(self, _command, verb, *_words, **_how):
        if verb == "status":
            return {"updates": {"schedule": self.schedule}}
        if verb == "pending":
            return {"pending": [{"id": f"{kind}-1", "kind": kind} for kind in self.kinds]}
        if verb == "settings":
            return {"proposal_id": "schedule-remove-1"}
        assert verb == "update"
        if self.tab:
            self.kinds.append("schedule-move")
        return {**GOOD, "status": {"updates": {"schedule": self.schedule}}}

    def answer(self, answer, _command, verb, proposal, *, timeout):
        assert (answer, verb) == ("y", "approve")
        if proposal == "schedule-install-1":
            self.schedule = "task-scheduler 06:00"
        elif proposal == "schedule-remove-1":
            self.schedule = None
        elif not self.stuck:
            self.schedule = self.schedule.replace("cron", "task-scheduler")
            self.tab = "\n".join(
                line for line in self.tab.split("\n") if "embeddington" not in line
            )

    def run(self, program, what, **_how):
        assert program == "crontab"
        if what != "-l":
            self.tab, self.schedule = what.read_text(), f"cron {ci.OLD_TIME}"
        return self.tab


@pytest.fixture
def installed(tmp_path, monkeypatch):
    m = Installed(tmp_path, kinds=["path-entry", "schedule-install"])
    monkeypatch.setattr(ci, "_machine", lambda: (ci._full_install(), m))
    monkeypatch.setattr(ci, "_wait_for_runtime", lambda: None)
    lines = lambda m: [line for line in m.tab.splitlines() if "embeddington" in line]  # noqa: E731
    monkeypatch.setattr(ci, "_our_lines", lines)
    return m


def test_the_schedule_goes_from_approved_to_off_to_cron_to_windows(installed, capsys):
    assert ci.inside("approve", []) == 0
    assert ci.inside("turn-off", []) == 0
    assert ci.inside("update-while-off", []) == 0
    assert ci.inside("move", []) == 0, capsys.readouterr().out
    assert installed.schedule == f"task-scheduler {ci.OLD_TIME}"


def test_a_move_that_leaves_the_line_is_wrong(installed, capsys):
    installed.stuck = True
    assert ci.inside("move", []) == 1
    assert "the approved move took the old line away" in capsys.readouterr().out


def test_an_update_that_turned_something_on_is_wrong(installed):
    installed.schedule = "task-scheduler 06:00"
    assert ci.inside("update-while-off", []) == 1
