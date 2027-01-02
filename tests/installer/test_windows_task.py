"""windows_task.py: the nightly update in Windows' Task Scheduler, started from WSL2.

PowerShell is always a fake, and home is tmp_path. Only `/bin/sh` is real: it runs the task's
command against a stub.
"""

import base64
import re
import subprocess
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import pytest

from installer import windows_side, windows_task
from installer.errors import SetupError
from installer.runner import RunResult, TimeoutExpired

ENV = {"WSL_DISTRO_NAME": "Ubuntu-24.04"}
NAME = "embeddington update - Anna - Ubuntu-24.04 - tester"
MISSING, REFUSED = "80070002", "80070005"
NS = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
NO_DOCKER = {"which": lambda _: None}


@pytest.fixture(autouse=True)
def linux_user(monkeypatch):
    """Every test is the Linux user "tester", and no look is remembered from another test."""
    be(monkeypatch, "tester")
    windows_task.forget()
    windows_side.forget()
    windows_task._answered.clear()


def no_sleep(_seconds):
    raise AssertionError("nothing to wait for")


def be(monkeypatch, name):
    account = SimpleNamespace(pw_name=name, pw_dir=f"/home/{name}")
    monkeypatch.setattr("pwd.getpwuid", lambda _uid: account)


class Windows:
    """A fake `run` that decodes the script it is given and plays a Task Scheduler.

    ``refuse`` is the HRESULT every script ends in, ``answer`` a RunResult (or an exception)
    PowerShell gives instead of running anything. A list is used up one call at a time.
    ``facts`` and ``drive`` are the lines it answers `windows_side`'s two questions with.
    """

    def __init__(self, *, refuse=None, answer=None, wslpath=None, user="Anna"):
        self.tasks, self.facts, self.drive = {}, "", ""
        self.calls, self.scripts, self.limits, self.wslpath_limits = [], [], [], []
        self.refuse, self.answer, self.user = refuse, answer, user
        self.wslpath = wslpath or RunResult(127, "", "command not found: wslpath")

    def __call__(self, cmd, **how):
        self.calls.append(list(cmd))
        if cmd[0] == "wslpath":
            assert cmd == ["wslpath", "-w", "/"]
            self.wslpath_limits.append(how.get("timeout"))
            if isinstance(self.wslpath, BaseException):
                raise self.wslpath
            return self.wslpath
        assert cmd[0] == "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
        assert cmd[1:4] == ["-NoProfile", "-NonInteractive", "-EncodedCommand"]
        # Bytes of a code page must not stop the reading, and nothing may wait for a key.
        assert how["errors"] == "replace" and how["stdin_devnull"] is True
        script = base64.b64decode(cmd[4]).decode("utf-16-le")
        self.scripts.append(script)
        self.limits.append(how.get("timeout"))
        answer = self.answer
        if isinstance(answer, list):
            answer = answer.pop(0) if answer else None
        if isinstance(answer, BaseException):
            raise answer
        return answer or self.play(script)

    def play(self, script):
        if "Schedule.Service" not in script:  # a question of `windows_side`
            lines = self.drive if "AvailableFreeSpace" in script else self.facts
            return self.failed(self.refuse) if self.refuse else self.ok(lines=lines)
        said = [base64.b64decode(text).decode() for text in re.findall(r"\(T '(.*?)'\)", script)]
        assert "[Environment]::UserName" in script
        name = f"embeddington update - {self.user} - {said[0]}"
        if self.refuse:
            return self.failed(self.refuse)
        if "RegisterTask(" in script:
            self.tasks[name] = rewritten(said[1])
            return self.ok()
        if name not in self.tasks:
            return self.failed(MISSING)
        if "DeleteTask(" in script:
            del self.tasks[name]
            return self.ok()
        assert "GetTask(" in script
        return self.ok(base64.b64encode(self.tasks[name].encode()).decode())

    @staticmethod
    def ok(data="", lines=""):
        return RunResult(0, f"emb-on\r\n{lines}emb-ok {data}\r\n", "")

    @staticmethod
    def failed(code):
        return RunResult(9, f"emb-on\nemb-failed {code}\n", "")

    def count(self, verb):
        return sum(f"{verb}(" in script for script in self.scripts)


def rewritten(xml):
    """A task's XML as Windows may hand it back: other order, more keys, defaults left out."""
    ET.register_namespace("", NS[1:-1])
    root = ET.fromstring(xml)
    settings = root.find(f"{NS}Settings")
    for name in ("MultipleInstancesPolicy", "WakeToRun", "RunLevel", "DaysInterval"):
        holder = next(one for one in root.iter() if one.find(NS + name) is not None)
        holder.remove(holder.find(NS + name))
    settings[:] = reversed(settings)
    ET.SubElement(settings, f"{NS}Enabled").text = "true"
    info = ET.SubElement(root, f"{NS}RegistrationInfo")
    ET.SubElement(info, f"{NS}URI").text = "\\" + NAME
    return '<?xml version="1.0" encoding="UTF-16"?>\n' + ET.tostring(root, encoding="unicode")


HOW = {"env": ENV, "sleep": no_sleep, **NO_DOCKER}


def install(run, home, root="/opt/emb", time="06:00", **kw):
    return windows_task.install(run, root, time=time, home=home, **{**HOW, **kw})


def refresh(run, home, root="/opt/emb", **kw):
    return windows_task.refresh(run, root, home=home, **{**HOW, **kw})


def task(root, home, time="06:00", **kw):
    how = {"distro": "Ubuntu-24.04", "user": "tester", "env": {}, **NO_DOCKER, **kw}
    return ET.fromstring(windows_task.task_xml(root, time=time, home=home, **how))


def text(xml, path):
    return xml.find("/".join(NS + step for step in path.split("/"))).text


def arguments(xml):
    return text(xml, "Actions/Exec/Arguments")


def split(line):
    """Split a command line the way Windows programs do (CommandLineToArgvW)."""
    words, word, quoted, at = [], None, False, 0
    while at < len(line):
        char = line[at]
        if char == "\\":
            count = len(line[at:]) - len(line[at:].lstrip("\\"))
            at += count
            if line[at : at + 1] == '"':
                word = (word or "") + "\\" * (count // 2)
                if count % 2:
                    word += '"'
                    at += 1
            else:
                word = (word or "") + "\\" * count
            continue
        if char == '"':
            quoted, word = not quoted, word or ""
        elif char in " \t" and not quoted:
            if word is not None:
                words.append(word)
            word = None
        else:
            word = (word or "") + char
        at += 1
    return words if word is None else [*words, word]


def play_task(xml):
    """Do what Windows does with the task's arguments, and run the shell at their end."""
    line = re.sub(r"%\w+%", lambda _: r"C:\Temp", arguments(xml)).replace("$(Arg0)", "")
    words = split(line)
    assert words[:2] == ["--headless", r"C:\Windows\System32\wsl.exe"]
    assert words[2:7] == ["-d", "Ubuntu-24.04", "-u", "tester", "--exec"]
    assert words[7:9] == ["/bin/sh", "-c"] and len(words) == 10
    return subprocess.run(
        words[7:],
        env={"PATH": "/usr/bin:/bin"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
    )


def clone(folder):
    """An install whose program only says how it was started."""
    (folder / "consumer").mkdir(parents=True)
    (folder / "consumer/.env").write_text("ARANGO_ROOT_PASSWORD=CANARY\n")
    program = folder / ".venv/bin/embeddington-setup"
    program.parent.mkdir(parents=True)
    program.write_text(
        '#!/bin/sh\necho "ran $* in $(pwd) for <$EMBEDDINGTON_HOME> with $PATH"\nexit 7\n'
    )
    program.chmod(0o755)
    return folder


ODD = [
    "My Files",
    "it's",
    'say "hi"',
    "a & b",
    "%TEMP%",
    "$(Arg0)",
    "caf\u00e9",
    "100%",
    "ends in \\",
    "a b'c \" %TEMP% $(Arg0) $$(x) & d\u00e9 \\",
]


def test_the_task_has_the_settings_it_needs(tmp_path):
    xml = task("/opt/emb", tmp_path, time="7:05")
    assert xml.tag == f"{NS}Task"
    assert re.fullmatch(
        r"\d{4}-\d\d-\d\dT07:05:00", text(xml, "Triggers/CalendarTrigger/StartBoundary")
    )
    assert text(xml, "Triggers/CalendarTrigger/ScheduleByDay/DaysInterval") == "1"
    assert text(xml, "Principals/Principal/LogonType") == "InteractiveToken"
    assert text(xml, "Principals/Principal/RunLevel") == "LeastPrivilege"
    settings = {key.tag.removeprefix(NS): key.text for key in xml.find(f"{NS}Settings")}
    assert settings == {
        "MultipleInstancesPolicy": "IgnoreNew",
        "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false",
        "StartWhenAvailable": "true",
        "WakeToRun": "false",
        "ExecutionTimeLimit": "PT12H",
    }
    assert text(xml, "Actions/Exec/Command") == r"C:\Windows\System32\conhost.exe"


def test_a_time_that_is_none_is_refused(tmp_path):
    with pytest.raises(ValueError):
        task("/opt/emb", tmp_path, time="25:00")


@pytest.mark.parametrize("name", ODD)
def test_the_task_reaches_the_program_in_an_odd_folder(tmp_path, name):
    root = clone(tmp_path / name)
    home = tmp_path / f"home {name}"
    home.mkdir()
    ran = play_task(task(root, home, env={"EMBEDDINGTON_HOME": str(home / "state")}))
    assert ran.returncode == 7, ran
    assert ran.stdout == ran.stderr == ""
    log = (home / "embeddington-update.log").read_text()
    assert log == f"ran --yes in {root} for <{home}/state> with /usr/bin:/bin\n"


@pytest.mark.parametrize("name", ODD)
def test_nothing_is_left_for_task_scheduler_to_expand(tmp_path, name):
    folder = tmp_path / name
    xml = task(folder, folder, env={"EMBEDDINGTON_HOME": str(folder / "s")})
    assert "%" not in arguments(xml) and "$(" not in arguments(xml)


def test_an_ordinary_folder_gives_a_readable_command(tmp_path):
    assert windows_task.command("/opt/emb", env={}, home="/home/me", **NO_DOCKER) == (
        "{ cd /opt/emb && set -a && . consumer/.env && set +a && "
        ".venv/bin/embeddington-setup --yes; } >> /home/me/embeddington-update.log 2>&1"
    )


def test_the_task_runs_the_command_the_preview_shows(tmp_path):
    shown = windows_task.command("/opt/a b", env={}, home=tmp_path, **NO_DOCKER)
    assert split(arguments(task("/opt/a b", tmp_path)))[-1] == shown


def test_the_docker_folder_stands_before_the_path(tmp_path):
    root = clone(tmp_path / "emb")
    play_task(task(root, tmp_path, which=lambda _: "/opt/my tools/docker"))
    log = (tmp_path / "embeddington-update.log").read_text()
    assert log.endswith(" with /opt/my tools:/usr/bin:/bin\n")


def test_a_folder_that_is_gone_leaves_a_line_in_the_log(tmp_path):
    ran = play_task(task(tmp_path / "gone", tmp_path))
    assert ran.returncode != 0
    assert f"{tmp_path}/gone" in (tmp_path / "embeddington-update.log").read_text()


def test_a_custom_state_folder_stands_right_before_the_program(tmp_path):
    env = {"EMBEDDINGTON_HOME": "/data/my emb"}
    shown = windows_task.command("/opt/emb", env=env, home=tmp_path, **NO_DOCKER)
    assert "set +a && EMBEDDINGTON_HOME='/data/my emb' .venv/bin/embeddington-setup" in shown


def test_no_secret_reaches_windows(tmp_path):
    root = clone(tmp_path / "emb")
    run = Windows()
    install(run, tmp_path, root=root, env={**ENV, "ARANGO_ROOT_PASSWORD": "CANARY"})
    assert "CANARY" not in run.tasks[NAME]


def test_install_registers_the_task(tmp_path):
    run = Windows()
    assert install(run, tmp_path, time="7:05") == "installed"
    assert list(run.tasks) == [NAME]
    assert split(arguments(ET.fromstring(run.tasks[NAME])))[2:6] == [
        "-d",
        "Ubuntu-24.04",
        "-u",
        "tester",
    ]
    # Made or replaced (6), without a password, only while the person is logged in (3).
    assert ",6,$null,$null,3)" in run.scripts[-1]


def test_a_name_or_path_never_stands_in_the_script_itself(tmp_path, monkeypatch):
    be(monkeypatch, "o'neil")
    run = Windows()
    install(run, tmp_path, root="/opt/it's")
    assert "neil" not in run.scripts[-1] and "it's" not in run.scripts[-1]
    assert run.scripts[-1].isascii()
    assert list(run.tasks) == ["embeddington update - Anna - Ubuntu-24.04 - o'neil"]


@pytest.mark.parametrize("root", ["\\\\wsl.localhost\\Debian\\\n", "\\\\wsl$\\Debian\\\n"])
def test_the_distribution_comes_from_wslpath_without_the_variable(tmp_path, root):
    """cron gives no WSL_DISTRO_NAME."""
    run = Windows(wslpath=RunResult(0, root, ""))
    assert install(run, tmp_path, env={}) == "installed"
    assert list(run.tasks) == ["embeddington update - Anna - Debian - tester"]


NO_WSLPATH = RunResult(127, "", "command not found: wslpath")
NO_POWERSHELL = RunResult(127, "", "command not found: powershell.exe")
BROKEN = RunResult(1, "", "no")


@pytest.mark.parametrize("said", [BROKEN, RunResult(0, "C:\\\n", ""), OSError(11, "busy")])
def test_a_wslpath_that_fails_leaves_the_task_unknown(tmp_path, said):
    run = Windows(wslpath=said)
    assert windows_task.look(run, env={}) == windows_task.Look("unknown", None)
    assert refresh(run, tmp_path, env={}) == "failed"
    for change in (
        lambda: install(run, tmp_path, env={}),
        lambda: windows_task.remove(run, env={}),
        lambda: refresh(run, tmp_path, env={}, strict=True),
    ):
        with pytest.raises(SetupError) as raised:
            change()
        assert raised.value.code == "EMB-62" and "wasn't changed" in raised.value.friendly
    # PowerShell was only asked whether it is there.
    assert run.count("RegisterTask") == run.count("DeleteTask") == 0


@pytest.mark.parametrize(
    "wslpath, powershell",
    [
        (NO_WSLPATH, None),
        (FileNotFoundError(2, "No such file or directory"), None),
        (PermissionError(13, "Permission denied"), None),
        (BROKEN, NO_POWERSHELL),
        (BROKEN, OSError(8, "Exec format error")),
        (OSError(11, "busy"), NO_POWERSHELL),
    ],
    ids=["container", "not found", "not allowed", "no PowerShell", "interop off", "busy"],
)
def test_without_a_name_a_missing_program_means_no_windows(tmp_path, wslpath, powershell):
    """A container on a WSL2 machine has neither; cron has no WSL_DISTRO_NAME."""
    run = Windows(wslpath=wslpath, answer=powershell)
    assert windows_task.look(run, env={}) == windows_task.Look("no-windows", None)
    assert windows_task.remove(run, env={}) == "no-windows"
    assert refresh(run, tmp_path, env={}, strict=True) == "no-windows"
    with pytest.raises(SetupError) as raised:
        install(run, tmp_path, env={})
    assert raised.value.code == "EMB-62"


def test_each_distribution_and_each_linux_user_has_a_task(tmp_path, monkeypatch):
    run = Windows()
    install(run, tmp_path)
    install(run, tmp_path, env={"WSL_DISTRO_NAME": "Debian"})
    be(monkeypatch, "second")
    install(run, tmp_path)
    assert len(run.tasks) == 3
    assert windows_task.remove(run, env=ENV) == "removed"
    assert sorted(run.tasks) == [
        "embeddington update - Anna - Debian - tester",
        "embeddington update - Anna - Ubuntu-24.04 - tester",
    ]


def test_a_linux_name_with_a_backslash_makes_no_folder(tmp_path, monkeypatch):
    """A company's accounts can be named DOMAIN\\user, and `\\` is Task Scheduler's folder sign."""
    be(monkeypatch, "CORP\\anna")
    run = Windows()
    install(run, tmp_path)
    assert list(run.tasks) == ["embeddington update - Anna - Ubuntu-24.04 - CORP%5Canna"]
    assert split(arguments(ET.fromstring(run.tasks[run_name(run)])))[5] == "CORP\\anna"


def run_name(run):
    (name,) = run.tasks
    return name


def test_look_finds_the_task_and_its_time(tmp_path):
    run = Windows()
    install(run, tmp_path, time="07:05")
    assert windows_task.look(run, env=ENV) == windows_task.Look("there", "07:05")


def test_look_without_a_task():
    run = Windows()
    assert windows_task.look(run, env=ENV) == windows_task.Look("absent", None)


BOUNDARY = "<StartBoundary>{}</StartBoundary>"
TRIGGER = (
    f"<CalendarTrigger>{BOUNDARY.format('2027-01-01T06:00:00')}"
    "<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>"
)


@pytest.mark.parametrize(
    "xml",
    [
        "not xml",
        "<Task/>",
        f"<Task><Triggers>{TRIGGER}{TRIGGER}</Triggers></Task>",
        f"<Task><Triggers>{TRIGGER.replace('T06:00:00', 'T06:00:00Z')}</Triggers></Task>",
        f"<Task><Triggers>{TRIGGER.replace('06:00', '26:00')}</Triggers></Task>",
    ],
    ids=["damaged", "empty", "two times", "another clock", "no time"],
)
def test_a_task_without_one_readable_time_is_there(xml):
    run = Windows()
    run.tasks[NAME] = xml
    assert windows_task.look(run, env=ENV) == windows_task.Look("there", None)


@pytest.mark.parametrize(
    "answer",
    [
        Windows.failed(REFUSED),
        RunResult(1, "emb-on\n", "it broke"),
        RunResult(0, "", ""),
        RunResult(0, "emb-on\nemb-ok not base64\n", ""),
        RunResult(-9, "", ""),
        OSError(11, "Resource temporarily unavailable"),
    ],
    ids=["refused", "broke off", "silent", "garbled", "killed", "no more processes"],
)
def test_an_answer_that_says_nothing_is_unknown_never_absent(answer):
    run = Windows(answer=answer)
    assert windows_task.look(run, env=ENV) == windows_task.Look("unknown", None)


@pytest.mark.parametrize(
    "answer",
    [
        RunResult(127, "", "command not found: powershell.exe"),
        RunResult(126, "", "cannot execute binary file: Exec format error"),
        OSError(8, "Exec format error"),
        PermissionError(13, "Permission denied"),
        RunResult(9, "emb-blocked\r\n", ""),
    ],
    ids=["no program", "rc 126", "no interop", "not allowed", "locked down"],
)
def test_where_windows_programs_cannot_run_there_is_no_task_scheduler(tmp_path, answer):
    run = Windows(answer=answer)
    assert windows_task.look(run, env=ENV) == windows_task.Look("no-windows", None)
    assert windows_task.remove(run, env=ENV) == "no-windows"
    assert refresh(run, tmp_path, strict=True) == "no-windows"
    with pytest.raises(SetupError) as raised:
        install(run, tmp_path)
    assert raised.value.code == "EMB-62"


FAULT = RunResult(1, "", "<3>WSL (9) ERROR: UtilAcceptVsock:271: accept4 failed 110")


def test_a_brief_fault_is_asked_about_once_more(tmp_path):
    run, waits = Windows(), []
    install(run, tmp_path)
    for ask, answer in (
        (lambda: windows_task.look(run, env=ENV, sleep=waits.append).state, "there"),
        (lambda: refresh(run, tmp_path, time="09:00", sleep=waits.append), "refreshed"),
        (lambda: install(run, tmp_path, sleep=waits.append), "installed"),
        (lambda: windows_task.remove(run, env=ENV, sleep=waits.append), "removed"),
    ):
        windows_task.forget()
        run.answer = [FAULT]
        assert ask() == answer
    assert waits == [windows_task._PAUSE_SECONDS] * 4
    assert run.tasks == {}


def test_a_lasting_fault_means_no_windows_when_windows_never_answered(tmp_path):
    """A company that blocks PowerShell looks like this, and cron must go on working there."""
    run, waits = Windows(answer=FAULT), []
    assert windows_task.look(run, env=ENV, sleep=waits.append).state == "no-windows"
    assert windows_task.remove(run, env=ENV, sleep=waits.append) == "no-windows"
    assert len(waits) == 2 and len(run.scripts) == 4


def test_a_lasting_fault_after_an_answer_is_unknown(tmp_path):
    run = Windows()
    install(run, tmp_path)
    run.answer = FAULT
    other = {"env": ENV, "sleep": lambda _: None}
    assert windows_task.look(run, **other) == windows_task.Look("unknown", None)
    with pytest.raises(SetupError) as raised:
        windows_task.remove(run, **other)
    assert raised.value.code == "EMB-62" and "accept4 failed" in raised.value.evidence.output_tail
    with pytest.raises(SetupError):
        refresh(run, tmp_path, strict=True, time="09:00", sleep=lambda _: None)
    assert list(run.tasks) == [NAME]


def test_two_different_faults_are_unknown():
    run = Windows(answer=[FAULT, RunResult(5, "", "something else")])
    assert windows_task.look(run, env=ENV, sleep=lambda _: None).state == "unknown"


def test_a_look_that_runs_out_of_time_says_so():
    run = Windows(answer=TimeoutExpired("powershell.exe", 30))
    with pytest.raises(TimeoutExpired):
        windows_task.look(run, env=ENV)


def test_a_look_has_a_shorter_time_limit_than_a_change(tmp_path):
    """Somebody waits for what a look shows."""
    run = Windows()
    windows_task.look(run, env=ENV)
    install(run, tmp_path)
    assert run.limits == [windows_task.LOOK_SECONDS, windows_task.CHANGE_SECONDS]


def test_a_refresh_has_a_time_limit_from_its_first_question_on(tmp_path):
    """A nightly run has nobody who could end it."""
    run = Windows(wslpath=RunResult(0, "\\\\wsl$\\Debian\\\n", ""))
    install(run, tmp_path, env={})
    assert refresh(run, tmp_path, env={}, time="09:00") == "refreshed"
    windows_task.remove(run, env={})
    assert set(run.limits) == set(run.wslpath_limits) == {windows_task.CHANGE_SECONDS}


def test_two_looks_in_a_row_ask_once(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(windows_task.clock, "monotonic", lambda: now[0])
    run = Windows(wslpath=RunResult(0, "\\\\wsl$\\Debian\\\n", ""))
    windows_task.look(run, env={})
    now[0] += 4.9
    windows_task.look(run, env={})
    assert len(run.calls) == 2  # wslpath and PowerShell, once each
    now[0] += 0.2
    windows_task.look(run, env={})
    assert len(run.scripts) == 2


def test_an_old_look_is_let_go(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(windows_task.clock, "monotonic", lambda: now[0])
    first, second = Windows(), Windows()
    windows_task.look(first, env=ENV)
    now[0] += 6
    windows_task.look(second, env=ENV)
    assert [run for run, _distro in windows_task._seen] == [second]


def test_another_run_or_distribution_is_asked_itself(tmp_path):
    first, second = Windows(), Windows()
    install(first, tmp_path)
    assert windows_task.look(first, env=ENV).state == "there"
    assert windows_task.look(second, env=ENV).state == "absent"
    assert windows_task.look(first, env={"WSL_DISTRO_NAME": "Debian"}).state == "absent"


def test_a_look_after_a_change_asks_again(tmp_path):
    run = Windows()
    assert windows_task.look(run, env=ENV).state == "absent"
    install(run, tmp_path)
    assert windows_task.look(run, env=ENV).state == "there"
    windows_task.remove(run, env=ENV)
    assert windows_task.look(run, env=ENV).state == "absent"


def test_a_look_from_before_a_change_is_not_remembered_after_it(tmp_path):
    """The app looks in one thread while another one changes the task."""
    run = Windows()

    def slow(cmd, **how):
        answer = run(cmd, **how)
        if run.count("RegisterTask") == 0:
            install(run, tmp_path)
        return answer

    assert windows_task.look(slow, env=ENV).state == "absent"
    assert windows_task.look(slow, env=ENV).state == "there"


def test_a_refused_install_says_so_and_keeps_the_task(tmp_path):
    run = Windows()
    install(run, tmp_path, time="07:05")
    run.refuse = REFUSED
    with pytest.raises(SetupError) as raised:
        install(run, tmp_path, time="09:00")
    error = raised.value
    assert error.code == "EMB-62"
    assert REFUSED in error.evidence.output_tail and error.evidence.exit_code == 9
    assert "Windows' Task Scheduler" in error.friendly and "wasn't changed" in error.friendly
    assert error.fix_command == "embeddington settings set updates.enabled on"
    run.refuse = None
    assert windows_task.look(run, env=ENV).time == "07:05"


def test_a_missing_thing_during_an_install_is_a_failure(tmp_path):
    with pytest.raises(SetupError):
        install(Windows(refuse=MISSING), tmp_path)


def test_what_powershell_said_is_shown_without_credentials(tmp_path):
    said = "emb-on\nhttps://me:CANARY@example.com/x broke"
    with pytest.raises(SetupError) as raised:
        install(Windows(answer=RunResult(1, said, "")), tmp_path)
    assert "broke" in raised.value.evidence.output_tail
    assert "CANARY" not in raised.value.evidence.output_tail + raised.value.friendly


def test_a_change_that_runs_out_of_time_does_not_claim_an_outcome(tmp_path):
    run = Windows(answer=TimeoutExpired("powershell.exe", 120))
    for change in (lambda: install(run, tmp_path), lambda: windows_task.remove(run, env=ENV)):
        with pytest.raises(SetupError) as raised:
            change()
        assert raised.value.code == "EMB-62"
        assert "isn't known" in raised.value.friendly
        assert "wasn't changed" not in raised.value.friendly


def test_a_question_that_runs_out_of_time_changed_nothing(tmp_path):
    late = TimeoutExpired("wslpath", 120)
    no_distro, no_look = Windows(wslpath=late), Windows(answer=late)
    for ask in (
        lambda: install(no_distro, tmp_path, env={}),
        lambda: windows_task.remove(no_distro, env={}),
        lambda: refresh(no_distro, tmp_path, env={}, strict=True),
        lambda: refresh(no_look, tmp_path, strict=True),
    ):
        with pytest.raises(SetupError) as raised:
            ask()
        assert raised.value.code == "EMB-62"
        assert "in time, so the nightly task wasn't changed" in raised.value.friendly


class Late(TimeoutExpired, SetupError):
    """Both kinds of error, as `installer.engine.reading.LookTimedOut` is."""

    def __init__(self):
        TimeoutExpired.__init__(self, "powershell.exe", 30)
        SetupError.__init__(self, "EMB-62", "its own words", "its own fix")


def test_an_error_that_already_has_its_words_keeps_them(tmp_path):
    run = Windows(answer=Late())
    for ask in (
        lambda: install(run, tmp_path),
        lambda: windows_task.remove(run, env=ENV),
        lambda: refresh(run, tmp_path, strict=True),
    ):
        with pytest.raises(Late):
            ask()


def test_the_script_needs_no_module(tmp_path):
    """WSL opened from PowerShell 7 hands on a module folder Windows PowerShell can't use."""
    run = Windows()
    install(run, tmp_path)
    refresh(run, tmp_path)
    windows_task.remove(run, env=ENV)
    for script in run.scripts:
        assert re.findall(r"\b[A-Z][a-z]+-[A-Z]\w+", script) == []
        assert "GetTypeFromProgID('Schedule.Service')" in script


def test_a_folder_name_that_is_not_utf8_is_a_failure(tmp_path):
    run = Windows()
    install(run, tmp_path)
    before = dict(run.tasks)
    root = "/opt/caf\udce9"  # how Python writes a Latin-1 name
    assert refresh(run, tmp_path, root=root) == "failed"
    for change in (
        lambda: install(run, tmp_path, root=root),
        lambda: refresh(run, tmp_path, root=root, strict=True),
    ):
        with pytest.raises(SetupError) as raised:
            change()
        assert raised.value.code == "EMB-62"
        (raised.value.friendly + raised.value.fix).encode()  # it can be printed
    assert run.tasks == before


def switched_off(xml, where):
    root = ET.fromstring(xml)
    holder = root.find("/".join(NS + step for step in where.split("/")))
    for old in holder.findall(f"{NS}Enabled"):
        holder.remove(old)
    ET.SubElement(holder, f"{NS}Enabled").text = "false"
    return ET.tostring(root, encoding="unicode")


@pytest.mark.parametrize("where", ["Settings", "Triggers/CalendarTrigger"])
def test_a_task_somebody_disabled_is_off_and_stays_off(tmp_path, where):
    run = Windows()
    install(run, tmp_path)
    run.tasks[NAME] = off = switched_off(run.tasks[NAME], where)
    assert windows_task.look(run, env=ENV) == windows_task.Look("off", None)
    assert refresh(run, tmp_path, root="/opt/moved", time="09:00", strict=True) == "absent"
    assert run.tasks[NAME] == off
    assert install(run, tmp_path) == "installed"
    assert windows_task.look(run, env=ENV) == windows_task.Look("there", "06:00")
    run.tasks[NAME] = off
    assert windows_task.remove(run, env=ENV) == "removed"


def test_a_task_with_another_trigger_still_on_is_there():
    run = Windows()
    off = TRIGGER.replace("</CalendarTrigger>", "<Enabled>false</Enabled></CalendarTrigger>")
    run.tasks[NAME] = f"<Task><Triggers>{off}{TRIGGER}</Triggers></Task>"
    assert windows_task.look(run, env=ENV) == windows_task.Look("there", None)


def test_remove_twice(tmp_path):
    run = Windows()
    install(run, tmp_path)
    run.tasks["somebody else's"] = "<Task/>"
    assert windows_task.remove(run, env=ENV) == "removed"
    assert windows_task.remove(run, env=ENV) == "absent"
    assert list(run.tasks) == ["somebody else's"]


def test_a_refused_remove_names_the_task_to_delete(tmp_path):
    with pytest.raises(SetupError) as raised:
        windows_task.remove(Windows(refuse=REFUSED), env=ENV)
    error = raised.value
    assert error.code == "EMB-62" and REFUSED in error.evidence.output_tail
    assert "Ubuntu-24.04 - tester" in error.fix and "delete" in error.fix


def test_refresh_of_the_same_task_registers_nothing(tmp_path):
    run = Windows()
    install(run, tmp_path, time="07:30")
    assert refresh(run, tmp_path) == "unchanged"
    assert refresh(run, tmp_path, time="7:30") == "unchanged"
    assert run.count("RegisterTask") == 1


def test_refresh_of_a_moved_folder_keeps_the_time(tmp_path):
    run = Windows()
    install(run, tmp_path, time="07:30")
    assert refresh(run, tmp_path, root="/opt/moved") == "refreshed"
    assert windows_task.look(run, env=ENV).time == "07:30"
    assert "cd /opt/moved &&" in arguments(ET.fromstring(run.tasks[NAME]))


def test_refresh_with_a_time_changes_it(tmp_path):
    run = Windows()
    install(run, tmp_path)
    assert refresh(run, tmp_path, time="09:15") == "refreshed"
    assert windows_task.look(run, env=ENV).time == "09:15"


@pytest.mark.parametrize(
    "ours, theirs",
    [
        ("<StartWhenAvailable>true<", "<StartWhenAvailable>false<"),
        ("<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>", ""),
        ("PT12H", "PT1H"),
    ],
)
def test_refresh_puts_a_setting_back(tmp_path, ours, theirs):
    run = Windows()
    install(run, tmp_path)
    assert ours in run.tasks[NAME]
    run.tasks[NAME] = run.tasks[NAME].replace(ours, theirs)
    assert refresh(run, tmp_path) == "refreshed"
    assert ours in run.tasks[NAME]


def test_refresh_renews_a_damaged_task_at_the_usual_time(tmp_path):
    run = Windows()
    run.tasks[NAME] = "not xml"
    assert refresh(run, tmp_path) == "refreshed"
    assert windows_task.look(run, env=ENV).time == "06:00"


def test_refresh_without_a_task_creates_none(tmp_path):
    run = Windows()
    assert refresh(run, tmp_path) == "absent"
    assert run.tasks == {}


@pytest.mark.parametrize("answer", [Windows.failed(REFUSED), TimeoutExpired("powershell.exe", 30)])
def test_refresh_without_an_answer_raises_only_when_strict(tmp_path, answer):
    run = Windows(answer=answer)
    assert refresh(run, tmp_path) == "failed"
    with pytest.raises(SetupError) as raised:
        refresh(run, tmp_path, strict=True)
    assert raised.value.code == "EMB-62"


@pytest.mark.parametrize(
    "change, again",
    [
        ({"time": "09:15"}, "embeddington settings set updates.time 09:15"),
        ({"root": "/opt/moved"}, "embeddington update"),
    ],
)
def test_a_refused_refresh_names_the_command_to_run_again(tmp_path, change, again):
    run = Windows()
    install(run, tmp_path)
    windows_task.look(run, env=ENV)  # remembered, so that only the change is refused
    run.refuse = REFUSED
    assert refresh(run, tmp_path, **change) == "failed"
    run.refuse = None
    windows_task.look(run, env=ENV)
    run.refuse = REFUSED
    with pytest.raises(SetupError) as raised:
        refresh(run, tmp_path, strict=True, **change)
    assert raised.value.fix_command == again
