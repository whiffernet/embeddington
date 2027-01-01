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
from datetime import datetime, timedelta, timezone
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
LIST = "PowerShell: list the distributions"
SEVEN = r"C:\Program Files\PowerShell\7\Modules"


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


@pytest.mark.parametrize("there", ["a task", "a distribution", "a .wslconfig", "no answer"])
def test_a_computer_that_somebody_uses_isnt_changed(tmp_path, monkeypatch, capsys, there):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".wslconfig"
    pc = Played(tasks=[_line()] if there == "a task" else [])
    if there == "a distribution":
        pc.said[LIST] = "emb-distro My Linux\nemb-end"
    elif there == "no answer":
        pc.said[LIST] = "Access is denied"
    elif there == "a .wslconfig":
        config.write_text("mine")
    assert ci.prove(pc, ci.CHEAP) == 1
    said = capsys.readouterr().out
    assert ("can't be read" if there == "no answer" else "already") in said
    assert said.rstrip().endswith("Nothing was done.")
    assert set(pc.calls) <= {LIST, "PowerShell: list embeddington's tasks"}
    assert config.exists() == (there == "a .wslconfig")
    if config.exists():
        assert config.read_text() == "mine"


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


def test_a_test_without_time_left_blames_no_command(monkeypatch, capsys):
    _played_run(monkeypatch, raises=subprocess.TimeoutExpired("x", 1))
    pc = ci.Computer({}, sleep=lambda _seconds: pytest.fail("it waited"))
    pc.deadline = ci.time.monotonic() + 20
    with pytest.raises(ci.TimeOver, match="108 minutes is over, during `x`"):
        pc.run(["x"], limit=3600)
    with pytest.raises(ci.Wrong, match="more than 9 seconds"):
        pc.run(["x"], limit=9)
    with pytest.raises(ci.TimeOver, match="pause of 30 seconds"):
        pc.pause(30)
    monkeypatch.setattr(ci, "evidence", lambda _pc: None)

    def late(_pc):
        pc.deadline = 0
        pc.run(["x"])

    assert ci.prove(pc, [("one", lambda _pc: None), ("two", late), ("three", late)]) == 1
    said = capsys.readouterr().out
    assert "no fault was found, but the time is over" in said
    assert "== done: one\n== not done: two, three\n" in said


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
        self.said, self.fails, self.calls = {LIST: "emb-end", **(said or {})}, fails, []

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


def _ours(**how):
    """A `Played` computer whose distribution the script made."""
    pc = Played(**how)
    pc.made = True
    return pc


def test_the_first_fault_stops_it_and_the_evidence_comes(capsys):
    pc, ran = _ours(fails="wsl.exe -l -v"), []

    def bad(_pc):
        raise ci.Wrong("the lights went out")

    steps = [("one", lambda _pc: ran.append(1)), ("two", bad), ("three", lambda _pc: ran.append(3))]
    assert ci.prove(pc, steps) == 1
    said = capsys.readouterr().out
    assert ran == [1] and "FAIL two: the lights went out" in said
    assert "can't be had" in said and any("--inside evidence" in call for call in pc.calls)
    assert ci.prove(pc, steps[:1]) == 0


def test_a_distribution_that_isnt_ours_is_not_looked_into(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    pc = Played(fails="wsl.exe --install")
    assert ci.prove(pc, ci.CHEAP) == 1
    assert "wsl.exe -l -v" in pc.calls
    assert not any("--exec" in call or "wsl, as" in call for call in pc.calls)


def test_findings_are_repeated_at_the_end(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    ci.finding("the graph\n is red")
    assert ci.inside("findings", []) == 0
    kept = capsys.readouterr().out.splitlines()[1]
    assert kept == "FINDING the graph is red"
    for fault in (None, "one"):
        pc = _ours()
        pc.step = lambda name, *_, **_how: f"a warning\n{kept}\n" if name == "findings" else ""
        pc.not_proven("something")
        assert ci.prove(pc, [("one", lambda _pc, fault=fault: fault and 1 / 0)]) == bool(fault)
        said = capsys.readouterr().out
        assert said.endswith(f"NOT PROVEN something\n{kept}\n")


def test_findings_that_cant_be_read_dont_fail_the_run(capsys):
    pc = _ours(fails="--inside findings")
    assert ci.prove(pc, [("one", lambda _pc: None)]) == 0
    assert "FINDING the findings can't be read" in capsys.readouterr().out


def test_an_error_nobody_thought_of_has_its_evidence_too(capsys):
    pc = _ours()
    assert ci.prove(pc, [("one", lambda _pc: 1 / 0)]) == 1
    said = capsys.readouterr().out
    assert "ZeroDivisionError" in said and pc.at("--inside evidence")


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


def _play_clock(script, monkeypatch):
    """Play Windows' clock. Returns the seconds it was off after each time it was set."""
    real, jumped = datetime, []

    class Clock(datetime):
        @classmethod
        def now(cls):
            return real.now() + timedelta(seconds=jumped[-1] if jumped else 0)

    def set_clock(_pc, to, **_how):
        jumped.append((to - real.now()).total_seconds())

    monkeypatch.setattr(script, "datetime", Clock)
    monkeypatch.setattr(script, "_set_clock", set_clock)
    return jumped


def _now(script):
    return script.datetime.now().isoformat(timespec="seconds")


def _look(clock=None, last=NEVER, state=3, **services):
    clock = (clock or ci.datetime.now()).replace(microsecond=0)
    services = {"w32time": "Running", "vmictimesync": "Running", **services}
    return ci.Look(clock, state, last, "2027-01-02T10:28:00", 0, services)


class Jumping(Played):
    """A played computer whose clock jumps, with a fate for each of the three jumps.

    The fates: "starts"; "never" (it doesn't start); "ordinary" (it starts at its planned time);
    or an exception, which comes while the task is waited for.
    """

    def __init__(self, monkeypatch, *fates, **services):
        super().__init__([[_line()]])
        self.offsets = _play_clock(ci, monkeypatch)
        self.fates, self.services, self.planned, self.tries = fates, services, [], 0
        monkeypatch.setattr(ci, "_see_it_start", self.see_it_start)
        monkeypatch.setattr(ci, "no_tasks", lambda *_: None)
        self.wait = lambda *_: None

    def step(self, name, *words, **how):
        if name == "stub":
            self.planned.append(datetime.strptime(words[1], "%H:%M"))
        return super().step(name, *words, **how)

    def look(self, when, quiet=False):
        self.calls.append(f"look {when}")
        return _look(**self.services)

    def see_it_start(self, _pc, _before, jumped):
        fate = self.fates[self.tries]
        self.tries += 1
        if isinstance(fate, Exception):
            raise fate
        if fate == "never":
            raise ci.NotMadeUp("it didn't start")
        at = self.planned[-1] if fate == "ordinary" else jumped
        started = jumped.replace(hour=at.hour, minute=at.minute, microsecond=0)
        return _look(last=started.isoformat(timespec="seconds"))

    def count(self, part):
        return sum(part in call for call in self.calls)


def _jumps(said):
    return [line for line in said.splitlines() if line.startswith("JUMP ")]


def test_three_starts_of_three_prove_it(monkeypatch, capsys):
    pc = Jumping(monkeypatch, "starts", "starts", "starts")
    ci.missed(pc)
    said = capsys.readouterr().out
    assert [line.split(":")[0] for line in _jumps(said)] == [f"JUMP {n} of 3" for n in (1, 2, 3)]
    assert all("made up for" in line for line in _jumps(said))
    assert "OK a start that the clock jumped over is made up for, 3 times of 3" in said
    assert pc.unproven == [] and len(pc.planned) == 3
    assert [round(seconds / 60) for seconds in pc.offsets] == [10, 0] * 3
    assert pc.count("--inside ran") == pc.count("--inside remove-task") == 3


@pytest.mark.parametrize("odd", ["never", "ordinary"])
@pytest.mark.parametrize("place", [0, 1, 2])
def test_some_starts_of_three_are_no_proof_and_no_fault(monkeypatch, capsys, place, odd):
    fates = ["starts"] * 3
    fates[place] = odd
    pc = Jumping(monkeypatch, *fates)
    ci.missed(pc)
    said = capsys.readouterr().out
    assert len(_jumps(said)) == 3 and f"JUMP {place + 1} of 3: NOT made up for" in said
    assert len(pc.unproven) == 1 and "2 of 3" in pc.unproven[0]
    assert f"jump {place + 1}: " in pc.unproven[0] and "OK a start" not in said
    assert pc.count("--inside remove-task") == 3


def test_no_start_of_three_is_a_fault(monkeypatch, capsys):
    pc = Jumping(monkeypatch, "never", "ordinary", "never")
    with pytest.raises(ci.Wrong, match="none of 3.*jump 1: it didn't start; jump 2: .*ordinary"):
        ci.missed(pc)
    assert len(_jumps(capsys.readouterr().out)) == 3 and pc.unproven == []


def test_another_fault_lets_the_next_jumps_go_on_and_then_counts(monkeypatch, capsys):
    pc = Jumping(monkeypatch, "starts", ci.Wrong("it didn't end"), "starts")
    with pytest.raises(ci.Wrong, match="jump 2: it didn't end"):
        ci.missed(pc)
    assert len(_jumps(capsys.readouterr().out)) == 3 and pc.unproven == []


def test_a_time_that_is_over_ends_the_jumps(monkeypatch):
    pc = Jumping(monkeypatch, ci.TimeOver("over"))
    with pytest.raises(ci.TimeOver):
        ci.missed(pc)
    assert pc.tries == 1 and [round(seconds / 60) for seconds in pc.offsets] == [10, 0]


def test_only_one_jump_stops_the_virtual_machines_own_time_service(monkeypatch):
    pc = Jumping(monkeypatch, "starts", "never", "starts")
    ci.missed(pc)
    assert pc.count("stop w32time") == pc.count("start w32time") == 3
    assert pc.count("stop vmictimesync") == pc.count("start vmictimesync") == 1
    clocks = [n for n, call in enumerate(pc.calls) if call.startswith("PowerShell: stop w32")]
    assert clocks[1] < pc.at("stop vmictimesync") < pc.at("start vmictimesync") < clocks[2]


@pytest.mark.parametrize("state", ["Stopped", "absent"])
def test_a_time_service_that_doesnt_run_is_left_alone(monkeypatch, capsys, state):
    pc = Jumping(monkeypatch, "starts", "starts", "starts", vmictimesync=state)
    ci.missed(pc)
    assert pc.count("stop vmictimesync") == pc.count("start vmictimesync") == 0
    assert f"vmictimesync isn't stopped: it is {state}" in capsys.readouterr().out


def test_a_time_service_that_cant_be_stopped_doesnt_end_the_jump(monkeypatch, capsys):
    pc = Jumping(monkeypatch, "starts", "starts", "starts")
    pc.fails = "stop vmictimesync"
    ci.missed(pc)
    assert "vmictimesync can't be stopped" in capsys.readouterr().out
    assert pc.tries == 3 and pc.count("start vmictimesync") == 1


@pytest.mark.parametrize("fate", ["starts", "never", ci.Wrong("x"), ci.TimeOver("x")])
def test_what_changed_the_clock_is_shown_in_every_ending(monkeypatch, fate):
    pc = Jumping(monkeypatch, fate, "starts", "starts")
    try:
        ci.missed(pc)
    except ci.Wrong:
        pass
    assert pc.at("newest event") < pc.at("stop w32time") < pc.at("start w32time")
    shown = [n for n, call in enumerate(pc.calls) if "events since" in call]
    assert pc.at("start w32time") < shown[0]
    assert len(shown) == 3 * (1 if isinstance(fate, ci.TimeOver) else 3)


def test_events_that_cant_be_read_hide_nothing(monkeypatch, capsys):
    pc = Jumping(monkeypatch, "starts", "starts", "starts")
    pc.fails = "events since"
    ci.missed(pc)
    assert pc.unproven == [] and "can't be had" in capsys.readouterr().out


def test_events_are_asked_for_by_their_number_since_the_clock_moves():
    marks = ci.read_marks("a warning\nemb-mark 41 System\nemb-mark 7 A/Operational\n")
    assert marks == {"System": 41, "A/Operational": 7}
    asks = dict(ci.event_queries(marks))
    assert set(asks) == set(ci.LOGS)
    assert "EventRecordID>41" in asks["System"] and "StartTime" not in ci.SINCE
    assert "EventID=1 or EventID=24" in asks["System"] and "Time-Service" in asks["System"]
    assert asks[ci.LOGS[0]] == "*[System[EventRecordID>0]]"  # all of them, not only ours


def test_a_look_is_read():
    said = (
        "emb-look 2027-01-01T10:35:11 3 2027-01-01T10:25:00 2027-01-02T10:28:00 1\n"
        "emb-service w32time Stopped\nemb-service vmictimesync absent\nemb-end\n"
    )
    look = ci.read_look(said)
    assert look.clock == datetime(2027, 1, 1, 10, 35, 11) and look.last == "2027-01-01T10:25:00"
    assert look.services == {"w32time": "Stopped", "vmictimesync": "absent"}
    for part in ("10:35:11", "next 2027-01-02T10:28:00", "missed 1", "vmictimesync absent"):
        assert part in str(look)
    for broken in (said.replace("emb-end", ""), said.replace("emb-look", "x"), said + said):
        with pytest.raises(ci.Wrong, match="can't be read"):
            ci.read_look(broken)


def _waiting(monkeypatch, looks):
    """A computer that is asked while it waits; each pause lets its seconds pass."""
    passed = [0.0]
    monkeypatch.setattr(ci.time, "monotonic", lambda: passed[0])
    pc = Played()
    pc.deadline = 10**6
    pc.sleep = lambda seconds: passed.__setitem__(0, passed[0] + seconds)
    pc.look = lambda _when, quiet=False: looks(passed[0])
    return pc


def test_a_clock_that_something_puts_back_is_seen_while_waiting(monkeypatch, capsys):
    jumped = datetime(2027, 1, 1, 10, 35, 11)

    def looks(passed):
        back = timedelta(minutes=10 if passed > 60 else 0)
        return _look(jumped + timedelta(seconds=passed) - back)

    pc = _waiting(monkeypatch, looks)
    with pytest.raises(ci.NotMadeUp, match="didn't start within 720 seconds.*next 2027-01-02"):
        ci._see_it_start(pc, NEVER, jumped)
    lines = [line for line in capsys.readouterr().out.splitlines() if "s after the jump" in line]
    assert lines[0].startswith("  0 s after the jump") and "off by 0 s" in lines[0]
    assert "30 s after the jump" in lines[1] and "off by 0 s" in lines[1]
    assert "off by -600 s" in lines[-1] and 24 <= len(lines) <= 26


def test_a_start_ends_the_waiting(monkeypatch, capsys):
    jumped = datetime(2027, 1, 1, 10, 35, 11)
    last = "2027-01-01T10:35:20"
    pc = _waiting(monkeypatch, lambda passed: _look(last=last if passed >= 10 else NEVER))
    assert ci._see_it_start(pc, NEVER, jumped).last == last
    assert "10 s after the jump" in capsys.readouterr().out  # the start itself is shown


@pytest.mark.parametrize("ending", ["time over", "service won't stop", "clock won't go back"])
def test_the_clock_and_its_services_are_put_right_in_every_ending(monkeypatch, ending):
    pc = Jumping(monkeypatch, "starts", "starts", "starts")
    asked, ask, set_clock = [], pc.powershell, ci._set_clock

    def powershell(script, what, **how):
        asked.append(what)
        ask(script, what, **how)
        if ending == "service won't stop" and what == "stop w32time":
            raise ci.Wrong("first fault")
        return ""

    def turn(_pc, to, **how):
        asked.append("set the clock")
        set_clock(_pc, to, **how)
        if ending == "clock won't go back" and how:
            raise ci.Wrong("Set-Date failed")

    def see(*_):
        pc.deadline = 0
        raise ci.TimeOver("is over")

    monkeypatch.setattr(pc, "powershell", powershell)
    monkeypatch.setattr(ci, "_set_clock", turn)
    if ending == "time over":
        monkeypatch.setattr(ci, "_see_it_start", see)
    wanted = {"time over": "is over", "service won't stop": "first fault"}
    with pytest.raises(ci.Wrong, match=wanted.get(ending, "wasn't put back: Set-Date failed")):
        ci._jump(pc, also=True)
    acts = [what for what in asked if what == "set the clock" or what.startswith("start ")]
    services = ["start w32time", "start vmictimesync"]
    if ending == "service won't stop":
        services.pop()  # it wasn't stopped yet
    assert acts[-len(services) - 1 :] == ["set the clock", *services]


def test_a_clock_that_stays_wrong_ends_the_jumps(monkeypatch):
    pc = Jumping(monkeypatch, "never", "starts", "starts")
    monkeypatch.setattr(ci, "_clock_back", lambda *_: ["Set-Date failed"])
    with pytest.raises(ci.ClockWrong, match="didn't start.*wasn't put back: Set-Date failed"):
        ci.missed(pc)
    assert pc.tries == 1


def test_putting_the_clock_right_has_time_after_the_whole_tests_time(monkeypatch):
    seen = _played_run(monkeypatch)
    pc = ci.Computer({}, sleep=lambda _seconds: None)
    pc.deadline = 0
    assert ci._clock_back(pc, datetime.now(), ci.time.monotonic(), True) == []
    assert len(seen) == 3 and pc.deadline == 0
    assert sum(how["timeout"] for how in seen) <= ci.BACK_SECONDS
    ci._show_changes(pc, {})
    assert len(seen) == 3 + len(ci.LOGS) and pc.deadline == 0


def test_a_clock_that_doesnt_jump_proves_nothing(monkeypatch):
    pc = Jumping(monkeypatch)
    monkeypatch.setattr(ci, "_set_clock", lambda *_, **_how: None)
    with pytest.raises(ci.NotMadeUp, match="didn't jump"):
        ci._jump(pc, also=False)


@pytest.mark.parametrize("arrives", [True, False])
def test_powershell_7s_folders_that_dont_arrive_are_no_proof(arrives, capsys):
    pc = Played()
    given = iter([r"C:\x", rf"{SEVEN};C:\x" if arrives else r"C:\x"])
    step = pc.step

    def played(name, *words, **how):
        said = step(name, *words, **how)
        return f"a warning\nmodules: {next(given)}" if name == "modules" else said

    pc.step = played
    assert ci.prove(pc, [("our task", ci.our_task)]) == 0
    said = capsys.readouterr().out
    assert any("--inside task seven" in call for call in pc.calls) is arrives
    lines = [line for line in said.splitlines() if line.startswith("NOT PROVEN")]
    assert len(lines) == (0 if arrives else 2)  # where it happens, and at the end
    assert all("PowerShell 7's module folders" in line and r"C:\x" in line for line in lines)


def test_the_journal_says_when_docker_came_up():
    asked = "1798800000.100000 host inotifywait[90]: started"
    up = "1798800004.600000 host systemd[1]: Started docker.service - Docker Engine."
    said = ci.docker_times(f"-- Boot 1 --\n{asked}\n{asked.replace('00.1', '09.1')}\n{up}")
    assert "docker was up" in said and "(+4.5 s)" in said and "qdrant was up: never" in said
    assert "docker was up: never" in ci.docker_times(asked)
    day = datetime.fromtimestamp(1798800000, timezone.utc).strftime("%Y-%m-%dT%H:%M")
    stores = (
        f"{day}:06.600000123Z 2027 INFO qdrant::actix: Qdrant HTTP listening on 6333\n"
        f"{day}:09Z 2027 INFO [cf3f4] {{general}} ArangoDB (version 3.12.4) is ready for business."
    )
    said = ci.docker_times(f"{asked}\n{up}\n{stores}")
    assert "(+6.5 s)" in said and said.endswith("(+8.9 s)")


def _later(now):
    return now + timedelta(seconds=150)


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

    def exists(self):
        return False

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
    handed = []
    _play_clock(script, monkeypatch)
    monkeypatch.setattr(script, "_see_it_start", lambda pc, *_: pc.look("then"))
    monkeypatch.setattr(script, "expect", lambda *_: None)
    monkeypatch.setattr(script, "_free", lambda: None)

    class Recorded(script.Computer):
        def run(self, argv, *, shown=None, **_how):
            if "--exec" in argv:
                words = argv[argv.index("--exec") + 1 :]
                handed.append(("command", " ".join(argv)))
                handed.extend(("word", word) for word in words if words[0] != "sh")
            # Enough for every step that reads something.
            return f"systemd\nmodules: {SEVEN}\nc0ffee"

        def distributions(self):
            return []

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

        def look(self, when, quiet=False):
            services = {"w32time": "Running", "vmictimesync": "Running"}
            return script.Look(script.datetime.now(), 3, _now(script), "", 0, services)

    pc = Recorded({}, sleep=lambda _seconds: None)
    for _, step in [*script.CHEAP, *script.REAL]:
        step(pc)
    pc.step("evidence")
    pc.step("findings")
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
    with pytest.raises(ci.Wrong, match="wasn't stopped"):
        ci.check_stub(tmp_path, kind, ci.BOOT_ID.read_text().strip())
    ci.check_stub(tmp_path, kind, "the start before")
    with pytest.raises(ci.Wrong, match="didn't run"):  # it cleared what it read
        ci.check_stub(tmp_path, kind, "the start before")


def test_a_stand_in_that_ran_elsewhere_is_wrong(tmp_path):
    (tmp_path / ci.RAN).write_text("/tmp\n--yes\nfrom-the-env-file\na-boot\n")
    (tmp_path / ci.LOG).write_text(ci.STUB_SAYS)
    with pytest.raises(ci.Wrong, match="ran with"):
        ci.check_stub(tmp_path, ci.PLAIN, "the start before")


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


def test_a_look_without_an_answer_says_what_powershell_said(distribution, capsys):
    distribution.windows.answer = RunResult(1, "", "the module could not be loaded")
    assert ci.inside("task", ["own"]) == 1
    said = capsys.readouterr().out
    assert "PowerShell directly: exit code 126" in said
    assert "our question:" in said and "the module could not be loaded" in said


def test_a_powershell_that_hangs_is_asked_plainly(distribution, monkeypatch, capsys):
    _, _, run = ci._product()

    def hangs(cmd, **how):
        if "-EncodedCommand" in cmd:
            raise subprocess.TimeoutExpired(cmd, how["timeout"])
        return run(cmd, **how)

    monkeypatch.setattr(ci, "_product", lambda: (windows_task, schedule, hangs))
    for step in ("task", "modules", "remove-task"):
        windows_task.forget()
        assert ci.inside(step, ["own"] if step == "task" else []) == 1
        said = capsys.readouterr().out
        assert "PowerShell directly: exit code 126, 'Exec format error'" in said
        assert "our question: TimeoutExpired" in said and f"FAIL inside, {step}" in said


def test_the_module_folders_are_printed_for_windows(distribution, capsys):
    assert ci.inside("modules", []) == 0
    assert ci.seen_modules(capsys.readouterr().out) == r"C:\some\Modules"


def test_folders_that_come_unasked_are_named_in_the_first_round(monkeypatch):
    pc = Played()
    step = pc.step
    pc.step = lambda name, *words, **how: step(name, *words, **how) or f"modules: {SEVEN}"
    ci.our_task(pc)
    assert pc.at("--inside task unasked") < pc.at("--inside task seven")
    assert not any("--inside task own" in call for call in pc.calls) and len(pc.unproven) == 1


@pytest.mark.parametrize("well", [True, False])
def test_an_install_that_isnt_well_at_once_is_a_finding(
    installed, tmp_path, monkeypatch, capsys, well
):
    monkeypatch.setenv("HOME", str(tmp_path))  # where it is kept for the end
    full, m = ci._machine()
    answers = iter([well, False, True])

    def check(_ci, _m):
        if not next(answers):
            raise ci.Wrong("the graph is red")

    monkeypatch.setattr(ci, "_check", check)
    monkeypatch.setattr(ci.time, "sleep", lambda _seconds: None)
    ci._check_after_install(full, m)
    said = capsys.readouterr().out
    assert ("FINDING" in said) is not well and ("well right after it" in said) is well
    assert ("well after a wait" in said) is not well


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


def test_a_good_night_passes(capsys):
    _night()
    assert "way of the update; the databases answered at its start" in capsys.readouterr().out
    _night(log=f"{ci.SLOW_STORES}, so I wait for them to start.\n--- Receipt ---")
    assert "didn't answer at its start, and it waited" in capsys.readouterr().out


def test_a_night_that_took_the_install_for_none_is_wrong(capsys):
    """It ends with 0 and a receipt, and records an install without a pull."""
    record = json.dumps({"at": "2027-01-01T05:50:00Z"})
    with pytest.raises(ci.Wrong, match="went the install's way"):
        _night(last={"flow": "install"}, record=record)
    assert "way of the install; so at its start the databases" in capsys.readouterr().out


def test_the_sentence_about_slow_databases_is_the_products_own():
    assert ci.SLOW_STORES in (ROOT / "installer" / "cli.py").read_text()


def test_the_start_of_the_night_is_shown_without_secrets(tmp_path, capsys):
    full = ci._full_install()
    env = {"HOME": str(tmp_path), "PATH": ""}
    m = full.Machine(ROOT, env, tmp_path)
    m.clone = tmp_path / "My Files"
    (m.clone / "consumer").mkdir(parents=True)
    (m.clone / "consumer" / ".env").write_text("ARANGO_PASSWORD=hunter22\n")
    full._log(m).write_text("first line hunter22\n" + "more\n" * 99)
    state = full._state_dir(m)
    state.mkdir(parents=True)
    (state / "run.log").write_text(
        "=== embeddington run A ===\nolder\n=== embeddington run B ===\nT docker info  rc=1\n"
    )
    ci._show_start(full, m)
    said = capsys.readouterr().out
    assert "first line ***" in said and "docker info  rc=1" in said
    assert "hunter22" not in said and "older" not in said and said.count("more") == 59


# What `check --json` said on the real machine, without Claude.
ROWS = {
    "consumer/.env": "present",
    "containers": "qdrant+arango running",
    "embed": "running",
    "stores": "populated",
    "cursor": "every held release has a cursor",
    "store disk": "1011.6 GB free",
    "mcp deps": "not installed (optional)",
    "mcp reach": "this clone only (project scope)",
    "mcp tools": "not set up (optional)",
}


@pytest.mark.parametrize(
    "red, detail, missing, healthy, fine",
    [
        (None, None, None, True, True),
        ("mcp deps", "fastmcp 9 isn't one the server was tested with", None, True, False),
        ("embed", "down (EMB-32)", None, False, False),
        (None, None, "stores", True, False),
        (None, None, None, False, False),
    ],
)
def test_only_what_such_an_install_lacks_is_excused(red, detail, missing, healthy, fine, capsys):
    rows = [
        {"name": name, "detail": said, "ok": name not in ("mcp deps", "mcp reach")}
        for name, said in ROWS.items()
        if name != missing
    ]
    for row in rows:
        if row["name"] == red:
            row.update(ok=False, detail=detail)

    class Machine:
        command, has_claude = "embeddington", False

        def document(self, *_words, **_how):
            return {"healthy": healthy, "preflight": [], "rows": rows}

    full = ci._full_install()
    if fine:
        ci._check(full, Machine())
        assert "?   mcp deps" in capsys.readouterr().out
    else:
        with pytest.raises(ci.Wrong, match=red or missing or "healthy: False"):
            ci._check(full, Machine())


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
