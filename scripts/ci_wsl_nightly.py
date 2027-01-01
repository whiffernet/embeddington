#!/usr/bin/env python3
"""Prove on real Windows that the nightly update in WSL2 runs through Task Scheduler. For CI only.

Every other test plays Windows. This one starts on the Windows side of one of GitHub's own
machines, makes a WSL2 distribution with an ordinary user, and stops at the first thing that
isn't right. Each thing it proved is one line, ``OK <what>``.

The cheap proofs come first. A small stand-in takes the place of the real update:

1. our task is made, read, renewed and deleted; renewing it at once changes nothing;
2. the same with the module folders of PowerShell 7 in the environment;
3. a task that is turned off in Windows reads as off and stays off;
4. where Linux can't start Windows programs, the nightly update falls back to cron;
5. with WSL2 stopped, the task starts it and runs the command, without a console window;
6. the same from a folder whose name has every awkward sign in it;
7. a start that the clock jumped over is made up for.

What couldn't be proven, though nothing is wrong, is a line ``NOT PROVEN <what>``. It comes again
at the end and doesn't make the run fail.

``--quick`` stops there. Then comes the real thing: an install in a folder with a space, the
nightly update approved in a terminal, one night that Windows starts while WSL2 is stopped, an
unattended update that leaves a turned-off task alone, the move from an old crontab line, and the
uninstall.

It turns the clock and ends by deleting embeddington's data, so it runs on a throwaway machine
and nowhere else. There is no switch to override that. The part that runs in the distribution is
in this file too (``--inside STEP``), and wants a mark that only the Windows side sets. Standard
library only; the stand-in's proofs also need the product's one import, ``rich``.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath

CHECKOUT = Path(__file__).resolve().parents[1]
DISTRO = "Ubuntu-24.04"
USER = "tester"
HOME = f"/home/{USER}"
SOURCE = f"{HOME}/src"  # the commit under test, inside the distribution
# Text, not a Path: the Windows side writes it into a script, and a Path has backslashes there.
MARK = "/etc/embeddington-ci-throwaway"
MARK_TEXT = "made by scripts/ci_wsl_nightly.py on a throwaway machine"
# The job ends after 120 minutes. This leaves time to print what went wrong.
ALL_SECONDS = 108 * 60
EVIDENCE_SECONDS = 8 * 60
QUEUED, RUNNING = 2, 4  # Task Scheduler's own numbers for a task's state
CONHOST = r"C:\Windows\System32\conhost.exe"
HEADLESS = r"--headless C:\Windows\System32\wsl.exe -d "
JUMP_MINUTES = 10
LATE = timedelta(minutes=2)  # an ordinary start comes within seconds of its time
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")  # another one after each start of WSL2
BOOT = "ci-boot-before"
FOUND = "ci-findings"
# The Claude server's packages: nobody asked for them in an install without Claude.
OPTIONAL = ("mcp deps", "not installed (optional)")
# What the nightly run says when the databases are still loading.
SLOW_STORES = "The databases don't answer yet"
BACK_SECONDS = 130  # for putting the clock back when the whole test's time is over
EVENT_SECONDS = 45  # for showing what changed the clock, then
JUMPS = 3
START_SECONDS = 12 * 60  # how long a start that was jumped over may take
TIME_SERVICE, VM_TIME_SERVICE = "w32time", "vmictimesync"  # Windows' own, and Hyper-V's
LOGS = (
    "Microsoft-Windows-TaskScheduler/Operational",
    "System",
    "Microsoft-Windows-Time-Service/Operational",
)
LOG = "embeddington-update.log"
RAN = "stub-ran.txt"
STUB_SAYS = "the stand-in says hello"
PLAIN = "plain"
FOLDERS = {
    PLAIN: "plain stand-in",
    "odd": "a b'c\"d & %TEMP% $(Arg0) \u00e9\\",
}
# Whose module folders PowerShell is given. The keys go through wsl.exe, which reads its command
# line in its own way, so they have no space and no quote.
MODULES = {
    "own": "Windows PowerShell's own folders",
    "seven": "PowerShell 7's module folders",
    "unasked": "PowerShell 7's module folders, which were there unasked",
}
# The time of the old crontab line, which the move has to keep.
OLD_TIME = "03:30"

WSL_CONF = f"[boot]\nsystemd=true\n\n[user]\ndefault={USER}\n"
NO_INTEROP = "\n[interop]\nenabled=false\n"

# Ubuntu looks for updates by itself right after its first start, and holds apt's locks then.
APT = """export DEBIAN_FRONTEND=noninteractive
get() {
  for n in 1 2 3; do
    apt-get -y -q -o DPkg::Lock::Timeout=300 "$@" && return 0
    sleep 20
  done
  return 1
}
get update
get install --no-install-recommends """

TASKS = """$ErrorActionPreference='Stop'
$s=New-Object -ComObject Schedule.Service;$s.Connect();$f=$s.GetFolder('\\')
foreach($t in $f.GetTasks(1)){if($t.Name -like 'embeddington*'){
$n=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($t.Name))
$x=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($t.Xml))
$w='emb-task {0} {1} {2} {3:s} {4} {5}'
$w -f $n,[int]$t.State,$t.LastTaskResult,$t.LastRunTime,$t.Enabled,$x}}
'emb-end'"""
# wsl.exe says "there is none" with an error, so the registry is asked.
DISTROS = """$ErrorActionPreference='Stop'
$k='HKCU:/Software/Microsoft/Windows/CurrentVersion/Lxss'
if(Test-Path $k){Get-ChildItem $k | ForEach-Object {$n=$_.GetValue('DistributionName')
if($n){"emb-distro $n"}}}
'emb-end'"""
# The time services could put the clock right while a test has it turned.
STOP_SERVICE = """$s=Get-Service {0} -ErrorAction SilentlyContinue
if($s.Status -eq 'Running'){{Stop-Service {0} -Force}};(Get-Service {0}).Status"""
START_SERVICE = "Start-Service {0};(Get-Service {0}).Status"
# The clock, our task and the time services, all in one moment.
LOOK = """$ErrorActionPreference='Stop'
$s=New-Object -ComObject Schedule.Service;$s.Connect();$f=$s.GetFolder('\\')
foreach($t in $f.GetTasks(1)){if($t.Name -like 'embeddington*'){
$w='emb-look {0:s} {1} {2:s} {3:s} {4}'
$w -f (Get-Date),[int]$t.State,$t.LastRunTime,$t.NextRunTime,$t.NumberOfMissedRuns}}
foreach($n in 'w32time','vmictimesync'){$v=Get-Service $n -ErrorAction SilentlyContinue
$at='absent';if($v){$at=$v.Status};"emb-service $n $at"}
'emb-end'"""
# The newest event's number in each log. Times don't help to find the later ones: the clock moves.
MARKS = """foreach($l in %s){$r=0
try{$r=(Get-WinEvent -LogName $l -MaxEvents 1 -ErrorAction Stop).RecordId}catch{}
"emb-mark $r $l"}""" % ",".join(f"'{log}'" for log in LOGS)
# An empty list is an error to Get-WinEvent, but not to us. %s: the log, and which events.
SINCE = """try{$e=@(Get-WinEvent -LogName '%s' -FilterXPath "%s" -MaxEvents 400 -ErrorAction Stop)
if($e.Count -eq 400){'only the newest 400, older ones are left out:'}
$e | Sort-Object RecordId | ForEach-Object {$m=$_.Message -replace '\\s+',' '
if($m.Length -gt 400){$m=$m.Substring(0,400)}
'{0:s} {1} {2} {3}' -f $_.TimeCreated,$_.ProviderName,$_.Id,$m}
}catch{if($_.FullyQualifiedErrorId -notlike 'NoMatchingEventsFound*'){"can't be read: $_"}}"""
# Writes a line to the journal each time somebody starts `docker`. It only watches the file, so
# the update runs as it does on any computer.
WATCH = "ci-docker-asked"
WATCH_UNIT = """[Unit]
DefaultDependencies=no
After=local-fs.target
[Service]
ExecStart=/usr/bin/inotifywait -m -q -e open --format started /usr/bin/docker
[Install]
WantedBy=sysinit.target
"""
ENABLE = """$ErrorActionPreference='Stop'
$s=New-Object -ComObject Schedule.Service;$s.Connect();$f=$s.GetFolder('\\')
foreach($t in $f.GetTasks(1)){if($t.Name -like 'embeddington update*'){$t.Enabled=$%s}}"""
# An empty list is an error to Get-WinEvent, but not to us.
EVENTS = """try{Get-WinEvent -LogName Microsoft-Windows-TaskScheduler/Operational `
-MaxEvents 400 -ErrorAction Stop |
Where-Object {$_.Message -like '*embeddington*'} | Select-Object -First 30 |
ForEach-Object {'{0:T} {1} {2}' -f $_.TimeCreated,$_.Id,($_.Message -replace '\\s+',' ')}
}catch{if($_.FullyQualifiedErrorId -notlike 'NoMatchingEventsFound*'){"can't be read: $_"}}"""


class Wrong(Exception):
    """Something isn't as it has to be. The text says what."""


class NotOurs(Wrong):
    """Somebody may use this computer, so nothing was done, and nothing more is done either."""


class TimeOver(Wrong):
    """The whole test has no time left, so nothing is said about the step it was in."""


class NotMadeUp(Wrong):
    """The clock jumped over a start, and nothing shows that Windows made up for it."""


class ClockWrong(Wrong):
    """The clock couldn't be put right, so nothing can go on."""


def ok(what):
    """Print one thing that is proven."""
    print(f"OK {what}", flush=True)


def note(text):
    """Print something worth knowing that proves nothing."""
    print(f"  {text}", flush=True)


def expect(got, wanted, what):
    """Say that ``what`` is proven when ``got`` is ``wanted``, else raise `Wrong`."""
    if got != wanted:
        raise Wrong(f"{what}: expected {wanted!r}, got {got!r}")
    ok(what)


def finding(text):
    """Print something a person would meet too, though the test goes on, and keep it for the end."""
    line = f"FINDING {' '.join(text.split())}"
    print(line, flush=True)
    with (Path.home() / FOUND).open("a", encoding="utf-8") as kept:
        kept.write(f"{line}\n")


# --- Who may run this ---------------------------------------------------------------------------


def refusal(env, system):
    """Why the Windows side must not run here, or None on GitHub's own Windows machines.

    Args:
        env: The environment.
        system: What `os.name` says.

    Returns:
        A sentence, or None.
    """
    hosted = (
        env.get("GITHUB_ACTIONS") == "true" and env.get("RUNNER_ENVIRONMENT") == "github-hosted"
    )
    if hosted and system == "nt":
        return None
    return (
        "This turns the clock and deletes embeddington's data at the end, so it runs on GitHub's "
        "own Windows machines only. Nothing was done."
    )


def refusal_inside(mark=Path(MARK), version=Path("/proc/version"), owner=0):
    """Why the part inside the distribution must not run here, or None where it may.

    Args:
        mark: The file that the Windows side writes as root.
        version: Where Linux says what it is.
        owner: Who the mark has to belong to.

    Returns:
        A sentence, or None.
    """
    try:
        marked = mark.read_text().strip() == MARK_TEXT and mark.stat().st_uid == owner
        if marked and "microsoft" in version.read_text().lower():
            return None
    except (OSError, UnicodeDecodeError):
        pass
    return (
        "This part is started by scripts/ci_wsl_nightly.py itself, in a distribution it made on a "
        "throwaway machine. Nothing was done."
    )


# --- Reading what Windows prints ----------------------------------------------------------------


@dataclass(frozen=True)
class Task:
    """One of embeddington's tasks, as Task Scheduler tells of it.

    Attributes:
        name: Its name.
        state: `RUNNING` and so on.
        result: The exit code of its last run. With ``conhost --headless`` always 0.
        last: When it last started, as text; something from 1999 or before when it never did.
        enabled: False when somebody turned it off.
        xml: What it is made of.
    """

    name: str
    state: int
    result: int
    last: str
    enabled: bool
    xml: str

    @property
    def going(self):
        """Whether it runs, or is about to."""
        return self.state in (QUEUED, RUNNING)

    @property
    def action(self):
        """The program it starts, and the program's arguments."""
        root = ET.fromstring(self.xml)
        return root.findtext(".//{*}Command") or "", root.findtext(".//{*}Arguments") or ""

    def __str__(self):
        on = "on" if self.enabled else "off"
        return f"{self.name}: {on}, state {self.state}, result {self.result}, last {self.last}"


def read_tasks(said):
    """The tasks in what the `TASKS` script printed.

    Raises:
        Wrong: The script didn't get to its end, so a task may be missing.
    """
    lines = said.splitlines()
    if "emb-end" not in (line.strip() for line in lines):
        raise Wrong(f"Task Scheduler's list can't be read: {said[-1500:]}")
    found = []
    for line in lines:
        if not line.startswith("emb-task "):
            continue
        parts = re.fullmatch(r"emb-task (\S+) (\d+) (-?\d+) (\S*) (True|False) (\S+)", line.strip())
        if not parts:
            raise Wrong(f"a line of Task Scheduler's list can't be read: {line}")
        name, state, result, last, enabled, xml = parts.groups()
        found.append(
            Task(_text(name), int(state), int(result), last, enabled == "True", _text(xml))
        )
    return found


@dataclass(frozen=True)
class Look:
    """What Windows says at one moment while the clock is played with.

    Attributes:
        clock: Its clock.
        state: The task's state.
        last: When the task last started, as text.
        next: When it will start next, as text.
        missed: How many starts Task Scheduler says it missed.
        services: The state of each time service, by its name; "absent" when there is none.
    """

    clock: datetime
    state: int
    last: str
    next: str
    missed: int
    services: dict

    def __str__(self):
        services = ", ".join(f"{name} {state}" for name, state in self.services.items())
        return (
            f"clock {self.clock:%H:%M:%S}, task state {self.state}, last {self.last}, "
            f"next {self.next}, missed {self.missed}; {services}"
        )


def read_look(said):
    """The `Look` in what the `LOOK` script printed.

    Raises:
        Wrong: It didn't get to its end, or there isn't exactly one task.
    """
    lines = [line.strip() for line in said.splitlines()]
    found = re.findall(r"(?m)^emb-look (\S+) (\d+) (\S*) (\S*) (\d+)\s*$", said)
    if "emb-end" not in lines or len(found) != 1:
        raise Wrong(f"the clock and the task can't be read: {said[-1500:]}")
    clock, state, last, then, missed_runs = found[0]
    services = dict(re.findall(r"(?m)^emb-service (\S+) (\S+)\s*$", said))
    at = datetime.fromisoformat(clock)
    return Look(at, int(state), last, then, int(missed_runs), services)


def read_marks(said):
    """The newest event's number in each log, from what the `MARKS` script printed."""
    found = re.findall(r"(?m)^emb-mark (\d+) (\S+)\s*$", said)
    return {log: int(number) for number, log in found}


def event_queries(marks):
    """Which events to show of each of `LOGS`, as (log, XPath) pairs.

    Task Scheduler's are all shown, not only our task's. Of the System log only what says that the
    clock was changed, and by what.

    Args:
        marks: The number of the newest event before the jump, by log. A missing one counts as 0.
    """
    named = "Provider[@Name='Microsoft-Windows-%s']"
    clock = f"({named % 'Kernel-General'} and (EventID=1 or EventID=24))"
    only = {"System": f" and ({clock} or {named % 'Time-Service'})"}
    return [
        (log, f"*[System[EventRecordID>{marks.get(log, 0)}{only.get(log, '')}]]") for log in LOGS
    ]


def _text(encoded):
    return base64.b64decode(encoded).decode("utf-8")


def has_distro(said):
    """Whether `DISTRO` is a line of what ``wsl --list --quiet`` printed."""
    return DISTRO in (line.strip() for line in said.splitlines())


def seen_modules(said):
    """The module folders in what the inside step ``modules`` printed.

    Raises:
        Wrong: They aren't there.
    """
    found = re.search(r"^modules: (.*)$", said, re.MULTILINE)
    if not found:
        raise Wrong(f"PowerShell's module folders can't be read: {said[-1500:]}")
    return found[1].strip()


def of_seven(modules):
    """Whether a folder of PowerShell 7 is among these."""
    return "powershell\\7" in modules.lower()


def docker_times(said):
    """When Docker was first asked for, and when it and the databases were up.

    Args:
        said: Lines of the journal, which start with the seconds since 1970 (``-o short-unix``),
            and of the databases' own logs, which start with the time in UTC.

    Returns:
        A sentence.
    """

    def first(what):
        found = re.search(rf"^(\d+\.\d+) .*{what}", said, re.MULTILINE)
        return float(found[1]) if found else None

    def told(at):
        return "never, says its log" if at is None else f"{datetime.fromtimestamp(at):%H:%M:%S.%f}"

    def ready(what):
        found = re.search(rf"^(\S{{19}})(\.\d+)?Z .*{what}", said, re.MULTILINE)
        if not found:
            return None
        return datetime.fromisoformat(f"{found[1]}+00:00").timestamp() + float(found[2] or 0)

    asked = first(r"inotifywait\[\d+\]: started")
    line = f"docker was first asked for: {told(asked)}"
    for name, at in (
        ("docker", first(r"Started docker\.service")),
        ("qdrant", ready("Qdrant HTTP listening")),
        ("arango", ready("is ready for business")),
    ):
        line += f"; {name} was up: {told(at)}"
        if asked is not None and at is not None:
            line += f" ({at - asked:+.1f} s)"
    return line


def soon(now, seconds):
    """The first whole minute that is at least ``seconds`` after ``now``."""
    at = now + timedelta(seconds=seconds)
    whole = at.replace(second=0, microsecond=0)
    return whole if whole == at else whole + timedelta(minutes=1)


def mounted(path):
    """Where WSL2 shows a folder on a Windows drive: ``D:\\a\\b`` is ``/mnt/d/a/b``."""
    path = PureWindowsPath(path)
    if not re.fullmatch("[A-Za-z]:", path.drive):
        raise Wrong(f"{path} isn't on a Windows drive")
    return "/".join(["/mnt", path.drive[0].lower(), *path.parts[1:]])


def decoded(raw):
    """What a Windows program printed, as text.

    wsl.exe's own messages can be UTF-16, and PowerShell can write its errors as XML.
    """
    text = raw.replace(b"\0", b"").decode("utf-8", "replace").replace("\r", "")
    text = re.sub(r"#< CLIXML\s*", "", text)
    return re.sub(r"<Objs .*?</Objs>", _plain, text, flags=re.DOTALL).strip()


def _plain(found):
    """The errors and warnings in PowerShell's XML, without its progress."""
    try:
        said = "".join(one.text or "" for one in ET.fromstring(found[0]).findall("{*}S"))
    except ET.ParseError:
        return found[0]
    said = re.sub(r"_x([0-9A-Fa-f]{4})_", lambda sign: chr(int(sign[1], 16)), said)
    return said.replace("\r", "")


# --- The Windows side ---------------------------------------------------------------------------


class Computer:
    """The Windows computer: every command goes through `run`."""

    def __init__(self, env, sleep=time.sleep):
        env = {**env, "WSL_UTF8": "1"}  # or wsl.exe's own messages are UTF-16 in the log
        self.ps7 = env  # with the module folders that PowerShell 7 hands on
        modules = next((key for key in env if key.upper() == "PSMODULEPATH"), "PSModulePath")
        if not of_seven(env.get(modules, "")):
            own = r"C:\Program Files\PowerShell\7\Modules"
            self.ps7 = {**env, modules: f"{own};{env.get(modules, '')}".rstrip(";")}
        self.env = {key: value for key, value in env.items() if key != modules}
        self.sleep = sleep
        self.deadline = time.monotonic() + ALL_SECONDS
        self.over = f"the whole test's time of {ALL_SECONDS // 60} minutes is over"
        self.made = False  # whether the distribution is ours to look into
        self.unproven, self.findings = [], []
        self.since = None  # when the night began, in seconds since 1970

    def run(self, argv, *, limit=300, good=(0,), shown=None, live=False, env=None, quiet=False):
        """Run a command and return what it printed.

        Args:
            argv: The command.
            limit: The seconds it may take; never more than the whole test has left.
            good: The exit codes that are fine; None for all.
            shown: How the log names it. Default: as it is.
            live: Its output goes straight to the log, and "" is returned.
            env: Its environment. Default: this process's, without PowerShell 7's folders.
            quiet: Leave the command out of the log.

        Returns:
            stdout and stderr together.

        Raises:
            Wrong: It didn't start, took too long, or ended with another exit code.
            TimeOver: The whole test has no time left.
        """
        shown = shown or subprocess.list2cmdline(argv)
        if not quiet:
            print(f"  $ {shown}", flush=True)
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeOver(f"{self.over}, before `{shown}`")
        # A file, not a pipe: what a stopped wsl.exe leaves behind would hold a pipe open.
        with tempfile.TemporaryFile() as out:
            where = {} if live else {"stdout": out, "stderr": subprocess.STDOUT}
            code = None
            try:
                code = subprocess.run(
                    argv, timeout=min(limit, left), env=env or self.env, **where
                ).returncode
            except subprocess.TimeoutExpired:
                pass
            except OSError as err:
                raise Wrong(f"`{shown}` didn't start: {err}") from None
            out.seek(0)
            said = decoded(out.read())
        tail = "its output is above" if live else said[-3000:] or "it printed nothing"
        if code is None and left < limit:
            raise TimeOver(f"{self.over}, during `{shown}`: {tail}")
        if code is None:
            raise Wrong(f"`{shown}` took more than {limit:.0f} seconds: {tail}")
        if good is not None and code not in good:
            raise Wrong(f"`{shown}` ended with exit code {code}: {tail}")
        return said

    def powershell(self, script, what, **how):
        """Run a script in Windows PowerShell; ``what`` names it in the log."""
        quiet = "$ProgressPreference='SilentlyContinue';" + script
        encoded = base64.b64encode(quiet.encode("utf-16-le")).decode()
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
        return self.run(argv, shown=f"PowerShell: {what}", **{"limit": 120, **how})

    def shell(self, user, script, what, **how):
        """Run a bash script in the distribution. It stops at its first failure."""
        note(f"as {user}, {what}:")
        for line in script.splitlines():
            note(f"  | {line}")
        # As base64 in a file: no quoting on the way, and the script isn't on its own stdin.
        file = f"/tmp/ci-{user}.sh"
        text = base64.b64encode(script.encode()).decode()
        command = f"echo {text} | base64 -d > {file} && bash -eu {file}"
        return self.run([*_wsl(user), "sh", "-c", command], shown=f"wsl, as {user}: {what}", **how)

    def step(self, name, *words, limit=300, ps7=False, live=True):
        """Run one step of this file inside the distribution.

        Its output goes straight to the log, or is returned when ``live`` is False.
        """
        script = f"{SOURCE}/scripts/ci_wsl_nightly.py"
        argv = [*_wsl(USER), "python3", "-u", script, "--inside", name, *words]
        return self.run(argv, limit=limit, live=live, env=self.ps7 if ps7 else None)

    def pause(self, seconds):
        """Wait, if the whole test has the time for it."""
        if seconds > self.deadline - time.monotonic():
            raise TimeOver(f"{self.over}: a pause of {seconds:.0f} seconds doesn't fit any more")
        self.sleep(seconds)

    def not_proven(self, what):
        """Say that something couldn't be proven, now and at the end."""
        self.unproven.append(what)
        print(f"NOT PROVEN {what}", flush=True)

    def distributions(self):
        """The names of all WSL distributions of this Windows user."""
        said = self.powershell(DISTROS, "list the distributions").splitlines()
        if "emb-end" not in said:
            raise Wrong(f"the distributions can't be read: {said}")
        return [line.split(" ", 1)[1] for line in said if line.startswith("emb-distro ")]

    def tasks(self, quiet=False):
        """Embeddington's tasks in Task Scheduler."""
        return read_tasks(self.powershell(TASKS, "list embeddington's tasks", quiet=quiet))

    def task(self, quiet=False):
        """The one task there has to be."""
        found = self.tasks(quiet)
        if len(found) != 1:
            raise Wrong(f"there should be one embeddington task: {[str(one) for one in found]}")
        if not quiet:
            note(str(found[0]))
        return found[0]

    def look(self, when, quiet=False):
        """The clock, the task and the time services; ``when`` names the moment in the log."""
        look = read_look(self.powershell(LOOK, "look at the clock and the task", quiet=quiet))
        if not quiet:
            note(f"{when}: {look}")
        return look

    def turn(self, on):
        """Turn our task on or off, as a person does in Task Scheduler."""
        self.powershell(ENABLE % ("true" if on else "false"), f"turn the task {_on(on)}")
        if self.task().enabled is not on:
            raise Wrong(f"Windows didn't turn the task {_on(on)}")

    def awake(self):
        """Whether the distribution runs. Asking doesn't start it."""
        return has_distro(self.run(["wsl.exe", "--list", "--running", "--quiet"], good=None))

    def stop_wsl(self):
        """Stop WSL2, as closing everything does in time."""
        self.run(["wsl.exe", "--shutdown"], limit=120)
        for _ in range(10):
            if not self.awake():
                return
            self.sleep(3)
        raise Wrong("WSL2 still runs after it was stopped")

    def wait(self, what, over, limit):
        """Ask for the task until ``over(task)``, and return it. Raises `Wrong` after ``limit``."""
        end, seen = time.monotonic() + limit, None
        while True:
            task = self.task(quiet=True)
            if str(task) != seen:
                seen = str(task)
                note(seen)
            if over(task):
                return task
            if time.monotonic() > end:
                raise Wrong(f"{what} within {limit} seconds: {task}")
            self.pause(10)

    def see_it_run(self, when, limit):
        """Stop WSL2, and wait until Windows has run the task at ``when`` and it is over."""
        before = self.task()
        self.stop_wsl()
        left = (when - datetime.now()).total_seconds()
        if left < 5:
            raise Wrong("getting ready took too long: the task's time has come already")
        self.pause(left - 5)
        if self.awake():
            raise Wrong("something else started WSL2 before the task did")
        self.see_it_end(before, 180, limit)

    def see_it_end(self, before, starts, limit):
        """Wait for a run that is newer than ``before``, and for its end. Returns the task then."""
        began = time.monotonic()
        self.wait("the task didn't start", lambda task: task.last != before.last, starts)
        note(f"it started; waited {time.monotonic() - began:.0f} s")
        task = self.wait("the task didn't end", lambda task: not task.going, limit)
        note(f"it ended; waited {time.monotonic() - began:.0f} s")
        return task


def _on(on):
    return "on" if on else "off"


def _wsl(user):
    return ["wsl.exe", "-d", DISTRO, "-u", user, "--cd", "/", "--exec"]


def _free():
    for drive in ("C:\\", "D:\\"):
        try:
            note(f"free on {drive} {shutil.disk_usage(drive).free // 2**30} GB")
        except OSError:
            note(f"there is no {drive}")


def no_tasks(pc, what):
    """Embeddington has no task in Windows."""
    expect([str(task) for task in pc.tasks()], [], what)


def make_distro(pc):
    """Make the distribution, with an ordinary user and the commit under test."""
    config = Path.home() / ".wslconfig"
    try:
        _nobodys(pc, config)
    except Wrong as err:
        raise NotOurs(f"{err}. Nothing was done.") from None
    _free()
    # So that a fault later on shows what Task Scheduler did.
    log = "Microsoft-Windows-TaskScheduler/Operational"
    pc.run(["wevtutil.exe", "set-log", log, "/enabled:true", "/quiet:true"], good=None)
    # WSL2 takes half of the memory by itself, which is little for two databases.
    config.write_text("[wsl2]\nmemory=12GB\n", encoding="ascii")
    pc.run(["wsl.exe", "--install", DISTRO, "--no-launch"], limit=1200)
    pc.made = True
    _wsl_conf(
        pc,
        WSL_CONF,
        f"useradd -m -s /bin/bash {USER}\necho '{MARK_TEXT}' > {MARK}\nchmod 644 {MARK}\n",
    )
    pc.stop_wsl()
    packages = "python3-rich python3-venv git cron curl ca-certificates"
    pc.shell("root", f"{APT}{packages}", "get the small packages", limit=900)
    first = pc.shell(
        USER, "cat /proc/1/comm; id; python3 --version; wslpath -w /", "look around", limit=120
    )
    note(" | ".join(first.splitlines()))
    if "systemd" not in first.splitlines():  # a warning of wsl.exe can come before it
        raise Wrong("the distribution doesn't run systemd")
    _copy_source(pc)
    ok("a distribution with an ordinary user and systemd")


def _nobodys(pc, config):
    """Raise `Wrong` when somebody uses WSL or embeddington here. Nothing was changed by then."""
    if config.exists():
        raise Wrong(f"there is a {config} on this computer already")
    there = pc.distributions()
    if there:
        raise Wrong(f"there are distributions on this computer already: {there}")
    if pc.tasks():
        raise Wrong("there is an embeddington task on this computer already")


def _wsl_conf(pc, text, first=""):
    pc.shell("root", f"{first}cat > /etc/wsl.conf <<'END'\n{text}END\n", "write /etc/wsl.conf")


def _copy_source(pc):
    """Put the commit under test into the distribution, with Linux' line endings."""
    commit = pc.run(["git", "-C", str(CHECKOUT), "rev-parse", "HEAD"]).splitlines()[-1]
    # The checkout belongs to somebody else there, and git wants to be told that it's fine. A
    # file of its own, so that the install that is tested doesn't see it.
    script = f"""printf '[safe]\\n\\tdirectory = *\\n' > {HOME}/ci-gitconfig
export GIT_CONFIG_GLOBAL={HOME}/ci-gitconfig
git init -q --bare {SOURCE}.git
git -C {SOURCE}.git fetch -q --update-shallow "file://{mounted(CHECKOUT)}" HEAD:refs/heads/main
git -C {SOURCE}.git symbolic-ref HEAD refs/heads/main
git clone -q file://{SOURCE}.git {SOURCE}
git -C {SOURCE} rev-parse HEAD
"""
    said = pc.shell(USER, script, "copy the commit under test", limit=600)
    if said.splitlines()[-1:] != [commit]:
        raise Wrong(f"the distribution has another commit than {commit}: {said[-500:]}")


def our_task(pc):
    """Make, read, renew and delete the task, with and without PowerShell 7's folders."""
    what = "our task with {}: the PowerShell inside looks for modules in: {}"
    seen = seen_modules(pc.step("modules", live=False))
    note(f"PowerShell looks for modules in: {seen}")
    if of_seven(seen):
        pc.not_proven(what.format("only " + MODULES["own"], seen))
    pc.step("task", "unasked" if of_seven(seen) else "own")
    no_tasks(pc, "Windows has no task left after that")
    seen = seen_modules(pc.step("modules", ps7=True, live=False))
    note(f"with PowerShell 7's folders handed to wsl.exe, it looks in: {seen}")
    if not of_seven(seen):  # the same proofs again would say nothing new
        pc.not_proven(what.format(MODULES["seven"], seen))
        return
    pc.step("task", "seven", ps7=True)
    no_tasks(pc, "Windows has no task left after that either")


def turned_off(pc):
    """A task that is turned off in Windows reads as off, and nobody turns it on again."""
    pc.step("stub", PLAIN, "05:43")
    pc.turn(False)
    pc.step("reads-off")
    expect(pc.task().enabled, False, "an unattended renewal leaves a turned-off task off")
    pc.step("remove-task")
    no_tasks(pc, "a turned-off task can be deleted")


def no_interop(pc):
    """Where Linux can't start Windows programs, cron takes over and nothing breaks."""
    _wsl_conf(pc, WSL_CONF + NO_INTEROP)
    pc.stop_wsl()
    pc.step("no-interop")
    no_tasks(pc, "without Windows programs, no task was made")
    _wsl_conf(pc, WSL_CONF)
    pc.stop_wsl()
    pc.step("interop-back")


def _headless(task):
    program, arguments = task.action
    note(f"it starts: {program} {arguments}")
    if program != CONHOST or not arguments.startswith(HEADLESS):
        raise Wrong("the task's action isn't the one without a console window")


def _stub_runs(pc, kind, what):
    when = soon(datetime.now(), 90)
    pc.step("stub", kind, f"{when:%H:%M}")
    _headless(pc.task())
    pc.see_it_run(when, limit=180)
    pc.step("ran", kind)
    ok(what)


def headless(pc):
    """With WSL2 stopped, the task starts it and its command really runs."""
    _stub_runs(pc, PLAIN, "with WSL2 stopped, the headless task starts it and runs the command")


def odd_folder(pc):
    """The same from a folder with every awkward sign in its name."""
    _stub_runs(pc, "odd", f"a folder named {FOLDERS['odd']} runs")


def missed(pc):
    """A start that the clock jumps over, as sleep does, is made up for. Tried three times.

    One of them stops the virtual machine's own time service too. No start at all is a fault. A
    start in some but not all is NOT PROVEN, and the run goes on.
    """
    missing, faults = [], []
    for number in range(1, JUMPS + 1):
        name, fault = f"JUMP {number} of {JUMPS}", None
        print(f"-- {name.lower()}", flush=True)
        try:
            print(f"{name}: made up for; {_jump(pc, also=number == 2)}", flush=True)
        except (TimeOver, ClockWrong):
            raise
        except Wrong as err:
            fault = f"jump {number}: {err}"
            (missing if isinstance(err, NotMadeUp) else faults).append(fault)
            print(f"{name}: NOT made up for; {err}", flush=True)
        try:
            if fault:
                note(f"the task was: {pc.task(quiet=True).xml}")
            # Its last run may be in the future now. The next one is made anew.
            pc.step("remove-task")
            no_tasks(pc, "no task is left from this jump")
        except TimeOver:
            raise
        except Wrong as err:
            faults.append(f"after jump {number}: {err}")
    if faults:
        raise Wrong("; ".join(faults + missing))
    if len(missing) == JUMPS:
        raise Wrong(
            f"none of {JUMPS} starts that the clock jumped over was made up for: "
            + "; ".join(missing)
        )
    made = f"{JUMPS - len(missing)} of {JUMPS}"
    if missing:
        what = "that a start the clock jumped over is made up for each time"
        pc.not_proven(f"{what}: it was {made} times; {'; '.join(missing)}")
    else:
        ok(f"a start that the clock jumped over is made up for, {JUMPS} times of {JUMPS}")


def _jump(pc, also):
    """Let the clock jump over one start, and wait for Windows to make up for it.

    Args:
        pc: The `Computer`.
        also: Stop the virtual machine's own time service too, when it runs.

    Returns:
        The times, as text.

    Raises:
        NotMadeUp: The task didn't start, or the clock wasn't ahead when it did.
        ClockWrong: The clock or a time service couldn't be put right again.
        Wrong: Something else isn't right.
    """
    when = soon(datetime.now(), 150)
    pc.step("stub", PLAIN, f"{when:%H:%M}")
    pc.stop_wsl()
    marks = read_marks(pc.powershell(MARKS, "the newest event of each log", good=None))
    look = pc.look("at first")
    runs = look.services.get(VM_TIME_SERVICE, "unknown")
    if also and runs != "Running":
        note(f"{VM_TIME_SERVICE} isn't stopped: it is {runs}")
    also = also and runs == "Running"
    real, began, fault, stopped, said = datetime.now(), time.monotonic(), None, False, ""
    try:
        note(f"{TIME_SERVICE}: {_service(pc, STOP_SERVICE, TIME_SERVICE)}")
        if also:
            stopped = True
            _stop_vm_time(pc)
        before = pc.look("just before the jump").last
        if datetime.now() >= when:
            raise NotMadeUp("getting ready took too long: the task's time has come already")
        _set_clock(pc, datetime.now() + timedelta(minutes=JUMP_MINUTES))
        jumped = datetime.now()
        if jumped <= when + LATE:
            raise NotMadeUp(f"the clock didn't jump over the task's time {when}: it says {jumped}")
        started = _see_it_start(pc, before, jumped)
        said = judge_missed(when, jumped, started.last)
        pc.wait("the task didn't end", lambda task: not task.going, 180)
    except Wrong as err:
        fault = err
    finally:
        problems = _clock_back(pc, real, began, stopped)
        _show_changes(pc, marks)
    if problems:
        first = f"{fault}; " if fault else ""
        raise ClockWrong(f"{first}the clock wasn't put back: {'; '.join(problems)}")
    if fault:
        raise fault
    pc.step("ran", PLAIN)
    return said


def _service(pc, script, name, **how):
    what = "stop" if script is STOP_SERVICE else "start"
    return pc.powershell(script.format(name), f"{what} {name}", good=None, **how).strip()


def _stop_vm_time(pc):
    """Stop the virtual machine's own time service. If that fails, the jump goes on without it."""
    try:
        said = _service(pc, STOP_SERVICE, VM_TIME_SERVICE)
    except TimeOver:
        raise
    except Wrong as err:
        said = f"{VM_TIME_SERVICE} can't be stopped: {err}"
    note(f"{VM_TIME_SERVICE}: {said}")


def _see_it_start(pc, before, jumped):
    """Wait for a start, and show the clock and the task right away and every 30 seconds.

    Args:
        pc: The `Computer`.
        before: When the task last started before the jump.
        jumped: What the clock said after the jump, which was just now.

    Returns:
        The `Look` that saw the start.

    Raises:
        NotMadeUp: There was none within `START_SECONDS`.
    """
    began, shown = time.monotonic(), None
    while True:
        look = pc.look("waiting", quiet=True)
        passed = time.monotonic() - began
        over = look.last != before or passed > START_SECONDS
        if shown is None or passed - shown >= 30 or over:
            shown = passed
            # Something that puts the clock back shows here as about -600 s.
            off = (look.clock - jumped).total_seconds() - passed
            note(f"{passed:.0f} s after the jump: {look}; the clock is off by {off:.0f} s")
        if look.last != before:
            return look
        if over:
            raise NotMadeUp(f"the task didn't start within {START_SECONDS} seconds: {look}")
        pc.pause(10)


def _clock_back(pc, real, began, also):
    """Put the clock right and start the time services, also when the time is over.

    Args:
        pc: The `Computer`.
        real: What the clock said before it was turned.
        began: What `time.monotonic` said then.
        also: Whether the virtual machine's own time service was stopped too.

    Returns:
        What went wrong, as texts. It doesn't raise, or it would hide an earlier fault.
    """

    def clock():
        # By the time that passed, since something else may have turned the clock meanwhile.
        _set_clock(pc, real + timedelta(seconds=time.monotonic() - began), limit=40)

    def start(name):
        note(f"{name}: {_service(pc, START_SERVICE, name, limit=40)}")

    acts = [clock, lambda: start(TIME_SERVICE)]
    if also:
        acts.append(lambda: start(VM_TIME_SERVICE))
    problems, deadline = [], pc.deadline
    pc.deadline = max(deadline, time.monotonic() + BACK_SECONDS)
    for act in acts:
        try:
            act()
        except Wrong as err:
            problems.append(str(err))
            note(f"PROBLEM {err}")
    pc.deadline = deadline
    return problems


def _show_changes(pc, marks):
    """Show what Task Scheduler did since the jump, and what changed the clock. Never raises."""
    deadline = pc.deadline
    pc.deadline = max(deadline, time.monotonic() + EVENT_SECONDS)
    for log, query in event_queries(marks):
        try:
            said = pc.powershell(
                SINCE % (log, query), f"{log}: events since the jump", good=None, limit=40
            )
        except Exception as err:  # noqa: BLE001 - an earlier fault is what counts
            said = f"(can't be had: {err})"
        for line in said.splitlines() or ["(nothing)"]:
            note(f"  {line}")
    pc.deadline = deadline


def judge_missed(planned, jumped, last):
    """Look that a start was made up for, and wasn't the ordinary one.

    Args:
        planned: The task's own time.
        jumped: What the clock said after the jump.
        last: When the task started, as Windows tells it.

    Returns:
        The three times, as text.

    Raises:
        NotMadeUp: It started at about its planned time, so the clock was put right before it.
    """
    started = datetime.fromisoformat(last)
    said = f"planned {planned:%H:%M:%S}, jumped to {jumped:%H:%M:%S}, started {started:%H:%M:%S}"
    if started <= planned + LATE:
        raise NotMadeUp(f"the task started at its ordinary time: {said}")
    return said


def _set_clock(pc, to, **how):
    now = pc.powershell(
        f"$ErrorActionPreference='Stop';$t=[datetime]::ParseExact('{to:%Y-%m-%dT%H:%M:%S}','s',$null)"
        ";Set-Date $t | Out-Null;'{0:s}' -f (Get-Date)",
        f"set the clock to {to:%H:%M:%S}",
        **how,
    )
    note(f"Windows' clock says {now}")


def container_runtime(pc):
    """Docker Engine from Ubuntu's own packages, started by systemd, for the ordinary user."""
    packages = "docker.io docker-compose-v2 docker-buildx inotify-tools"
    pc.shell(
        "root",
        f"{APT}{packages}\nusermod -aG docker {USER}\n"
        f"cat > /etc/systemd/system/{WATCH}.service <<'END'\n{WATCH_UNIT}END\n"
        f"systemctl enable docker {WATCH}\n",
        "get the container runtime",
        limit=1200,
    )
    pc.stop_wsl()
    pc.step("runtime")


def install(pc):
    """Install from the commit under test, and approve the nightly update in a terminal."""
    pc.step("install", limit=70 * 60)
    _free()
    no_tasks(pc, "the install made no task before a person approved it")
    pc.step("approve", limit=600)
    _headless(pc.task())
    ok("the approved task is in Windows' Task Scheduler")


def night(pc):
    """One nightly update that Windows starts while WSL2 is stopped."""
    when = soon(datetime.now(), 240)
    pc.step("before-night", f"{when:%H:%M}", limit=180)
    pc.since = int(when.timestamp()) - 5
    pc.see_it_run(when, limit=45 * 60)
    show_docker_times(pc)
    pc.step("after-night", f"{when:%H:%M}", limit=1200)
    _headless(pc.task())
    ok("after that run the task is still there")


def show_docker_times(pc):
    """Print when Docker came up and when it was first asked for, from root's journal."""
    since = "-30min" if pc.since is None else f"@{pc.since}"
    how = f"--since={since} -o short-unix --no-pager"
    logs = f"--since={'30m' if pc.since is None else pc.since}"
    script = f"""journalctl --list-boots --no-pager | tail -n 4
journalctl -u {WATCH} {how} | head -n 8
journalctl -u docker.service {how} | grep -F "Started docker.service" | head -n 3
journalctl -u docker.service -u docker.socket {how} | head -n 40
docker logs -t {logs} consumer-qdrant-1 2>&1 | grep -F "HTTP listening" | head -n 3
docker logs -t {logs} consumer-arango-1 2>&1 | grep -F "is ready for business" | head -n 3
"""
    said = pc.shell("root", script, "look when Docker came up", good=None, limit=60)
    for line in said.splitlines():
        note(line)
    note(docker_times(said))


def stays_off(pc):
    """A real unattended update leaves a task alone that was turned off in Windows."""
    pc.turn(False)
    pc.step("update-while-off", limit=1800)
    expect(pc.task().enabled, False, "a real unattended update leaves a turned-off task off")
    pc.turn(True)


def move(pc):
    """Turn the update off, go back to an old crontab line, and move it to Windows."""
    pc.step("turn-off", limit=600)
    no_tasks(pc, "turning the nightly update off deletes the task")
    pc.step("move", limit=2400)
    task = pc.task()
    _headless(task)
    if not task.enabled or f"T{OLD_TIME}:00" not in task.xml:
        raise Wrong(f"the moved task doesn't run at {OLD_TIME}")
    ok("the move made the task at the old line's time")


def uninstall(pc):
    """Uninstall with the data: no task is left."""
    pc.step("uninstall", limit=1200)
    no_tasks(pc, "after the uninstall Windows has no embeddington task")


CHEAP = [
    ("the distribution", make_distro),
    ("our task", our_task),
    ("turned off", turned_off),
    ("no interop", no_interop),
    ("headless", headless),
    ("odd folder", odd_folder),
    ("missed start", missed),
]
REAL = [
    ("container runtime", container_runtime),
    ("install", install),
    ("one night", night),
    ("stays off", stays_off),
    ("move from cron", move),
    ("uninstall", uninstall),
]


def evidence(pc):
    """Print what is known after a fault. Nothing here can fail the run a second time."""
    pc.deadline = time.monotonic() + EVIDENCE_SECONDS
    pc.over = "the time for the evidence is over"

    def show(what, ask):
        print(f"-- {what}", flush=True)
        try:
            said = ask()
            if said is not None:  # else it printed by itself
                print(said or "(nothing)", flush=True)
        except Exception as err:  # noqa: BLE001 - the fault itself is what counts
            print(f"(can't be had: {err})", flush=True)

    def tasks():
        return "\n".join(f"{task}\n{task.xml}" for task in pc.tasks())

    # WSL2 last: looking into it starts it.
    show("the distributions", lambda: pc.run(["wsl.exe", "-l", "-v"], good=None, limit=60))
    show("embeddington's tasks", tasks)
    show("what Task Scheduler did", lambda: pc.powershell(EVENTS, "events", good=None))
    show("free space", _free)
    if not pc.made:
        return
    show("when Docker came up", lambda: show_docker_times(pc))
    show("inside the distribution", lambda: pc.step("evidence", limit=300) or None)
    _collect_findings(pc)


def _collect_findings(pc):
    """Get what the inside steps found, for the summary. Never raises."""
    try:
        said = pc.step("findings", live=False, limit=60)
        pc.findings = [line for line in said.splitlines() if line.startswith("FINDING ")]
    except Exception as err:  # noqa: BLE001 - what was proven stays proven
        pc.findings = [f"FINDING the findings can't be read, look for them above: {err}"]


def prove(pc, steps):
    """Run the steps and stop at the first that isn't right.

    Args:
        pc: The `Computer`.
        steps: Names and functions.

    Returns:
        The exit code.
    """
    start, done = time.monotonic(), []

    def summary():
        print(f"== done: {', '.join(done) or 'nothing'}", flush=True)
        left = [name for name, _ in steps if name not in done]
        if left:
            print(f"== not done: {', '.join(left)}", flush=True)
        for what in pc.unproven:
            print(f"NOT PROVEN {what}", flush=True)
        for line in pc.findings:
            print(line, flush=True)

    for name, step in steps:
        print(f"== {name} (after {(time.monotonic() - start) / 60:.1f} min)", flush=True)
        try:
            step(pc)
        except Exception as err:  # noqa: BLE001 - whatever it is, the evidence has to be shown
            if not isinstance(err, Wrong):
                traceback.print_exc(file=sys.stdout)
            print(f"FAIL {name}: {err}", flush=True)
            if isinstance(err, NotOurs):
                return 1
            evidence(pc)
            if isinstance(err, TimeOver):
                print(f"FAIL {name}: no fault was found, but the time is over", flush=True)
            summary()
            return 1
        done.append(name)
    print(f"== all done after {(time.monotonic() - start) / 60:.1f} min", flush=True)
    if pc.made:
        _collect_findings(pc)
    summary()
    return 0


# --- Inside the distribution --------------------------------------------------------------------


def _full_install():
    """The other test's tools. Only Linux can import them."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ci_full_install

    return ci_full_install


def _product():
    """The product's scheduler code and its way to run a command, from the commit under test."""
    sys.path.insert(0, str(CHECKOUT))
    from installer import schedule, windows_task
    from installer.runner import run

    return windows_task, schedule, run


def make_stub(home, kind):
    """Make a folder like an install, with a stand-in for the update that writes what it sees.

    Args:
        home: The home folder.
        kind: A key of `FOLDERS`.

    Returns:
        The folder.
    """
    folder = Path(home) / FOLDERS[kind]
    program = folder / ".venv" / "bin" / "embeddington-setup"
    program.parent.mkdir(parents=True, exist_ok=True)
    (folder / "consumer").mkdir(exist_ok=True)
    (folder / "consumer" / ".env").write_text("CI_STUB=from-the-env-file\n")
    program.write_text(
        f'#!/bin/sh\n{{ pwd -P; echo "$*"; echo "$CI_STUB"; cat {BOOT_ID}; }} > "$HOME/{RAN}"\n'
        f"echo {STUB_SAYS}\n"
    )
    program.chmod(0o755)
    return folder


def check_stub(home, kind, old_boot):
    """Look that the stand-in ran as the update would, and clear what it left.

    Args:
        home: The home folder.
        kind: A key of `FOLDERS`.
        old_boot: What `BOOT_ID` held before WSL2 was stopped.

    Raises:
        Wrong: It didn't run, or saw something else.
    """
    home = Path(home)
    ran, log = home / RAN, home / LOG
    said = log.read_text(errors="replace") if log.exists() else "(there is no log)"
    if not ran.exists():
        raise Wrong(f"the command didn't run; its log says: {said[-2000:]}")
    *saw, boot = ran.read_text(errors="replace").splitlines() or [""]
    wanted = [str((home / FOLDERS[kind]).resolve()), "--yes", "from-the-env-file"]
    if saw != wanted:
        raise Wrong(f"the command ran with {saw}, not {wanted}")
    if boot == old_boot:
        raise Wrong("WSL2 wasn't stopped before the command ran: it is still the same start")
    if STUB_SAYS not in said:
        raise Wrong(f"what the command printed isn't in its log: {said[-2000:]}")
    ran.unlink()
    log.unlink()


# A question to a PowerShell that may hang. It ends with everything it started.
_SHORT = {"timeout": 30, "own_session": True}


def _tell_powershell(windows_task, run):
    """Print what PowerShell answers from here, and what our own question to it comes to."""
    asked = [windows_task.POWERSHELL, "-NoProfile", "-Command", "exit 0"]
    for how, argv in (("directly", asked), ("by sh", ["/bin/sh", "-c", shlex.join(asked)])):
        try:
            res = run(argv, errors="replace", **_SHORT)
            note(f"PowerShell {how}: exit code {res.rc}, {(res.err or res.out).strip()!r}")
        except OSError as err:
            note(f"PowerShell {how}: OSError {err.errno}, {err.strerror}")
        except subprocess.TimeoutExpired:
            note(f"PowerShell {how}: no answer in {_SHORT['timeout']} seconds")
    try:
        whose, _ = windows_task._whose(run, os.environ, **_SHORT)
        answer = windows_task._ask_once(run, whose, windows_task._GET, **_SHORT)
        note(f"our question: {answer}")
    except Exception as err:  # noqa: BLE001 - only more to read about a fault
        note(f"our question: {err!r}")


def _expect_look(windows_task, run, wanted, what):
    """`expect` for a look at the task. A wrong one prints what PowerShell said.

    Args:
        windows_task: The product's module.
        run: The product's way to run a command.
        wanted: A `Look`, or only its state.
        what: What is proven.
    """
    got = windows_task.look(run)
    got = got.state if isinstance(wanted, str) else got
    if got != wanted:
        _tell_powershell(windows_task, run)
    expect(got, wanted, what)


def in_modules():
    """Print where the PowerShell that is started from here looks for modules."""
    windows_task, _, run = _product()
    asked = "[Console]::Out.WriteLine($env:PSModulePath)"
    encoded = base64.b64encode(asked.encode("utf-16-le")).decode()
    res = run(
        [windows_task.POWERSHELL, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        stdin_devnull=True,
        errors="replace",
        **_SHORT,
    )
    if res.rc != 0:
        raise Wrong(f"PowerShell ended with {res.rc}: {(res.err or res.out)[-1500:]}")
    print(f"modules: {res.out.strip()}", flush=True)


def in_task(modules):
    """Every change to our task, one after the other, through the product's own code."""
    label = MODULES[modules]
    windows_task, _, run = _product()
    folder = make_stub(Path.home(), PLAIN)

    def same(got, wanted, what):
        expect(got, wanted, f"{what} ({label})")

    def look(wanted, what):
        _expect_look(windows_task, run, wanted, f"{what} ({label})")

    there = windows_task.Look
    began = time.monotonic()
    look(there("absent", None), "a task that isn't there reads as absent")
    note(f"that took {time.monotonic() - began:.1f} s")
    same(windows_task.install(run, folder, time="05:43"), "installed", "the task is made")
    look(there("there", "05:43"), "it is there, at its time")
    same(
        windows_task.refresh(run, folder, strict=True),
        "unchanged",
        "renewing it at once changes nothing",
    )
    same(
        windows_task.refresh(run, folder, time="05:44", strict=True),
        "refreshed",
        "it gets a new time",
    )
    look(there("there", "05:44"), "the new time is there")
    same(windows_task.remove(run), "removed", "it is deleted")
    look(there("absent", None), "it is gone")
    same(windows_task.remove(run), "absent", "deleting it again finds nothing")


def in_stub(kind, at):
    """Make the task for a stand-in."""
    windows_task, _, run = _product()
    folder = make_stub(Path.home(), kind)
    for name in (RAN, LOG):
        (Path.home() / name).unlink(missing_ok=True)
    if windows_task.install(run, folder, time=at) != "installed":
        raise Wrong("the task for the stand-in wasn't made")
    (Path.home() / BOOT).write_text(BOOT_ID.read_text())
    note(f"the task runs at {at}: {windows_task.command(folder)}")


def in_ran(kind):
    """Look what the stand-in saw."""
    check_stub(Path.home(), kind, (Path.home() / BOOT).read_text().strip())


def in_reads_off():
    """A turned-off task reads as off, and an unattended update's two ways leave it alone."""
    from rich.console import Console

    windows_task, schedule, run = _product()
    folder, where = Path.home() / FOLDERS[PLAIN], {"platform": "wsl2"}
    off = windows_task.Look("off", None)
    _expect_look(windows_task, run, off, "a task turned off in Windows reads as off")
    expect(schedule.present(run, **where), False, "nothing counts as scheduled then")
    expect(windows_task.refresh(run, folder), "absent", "a renewal passes it over")
    offered = schedule.offer(Console(), run, folder, assume_yes=True, **where)
    expect(offered, "skipped-unattended", "an unattended offer turns nothing on")
    windows_task.forget()
    _expect_look(windows_task, run, off, "it still reads as off")


def in_remove_task():
    """Delete the stand-in's task."""
    windows_task, _, run = _product()
    expect(windows_task.remove(run), "removed", "the stand-in's task is deleted")


def in_no_interop():
    """Measure what starting a Windows program gives here, and that cron takes over."""
    from rich.console import Console

    windows_task, schedule, run = _product()
    from installer.engine.context import this_platform

    _tell_powershell(windows_task, run)
    formats = Path("/proc/sys/fs/binfmt_misc")
    note(f"formats Linux can start: {sorted(one.name for one in formats.glob('*'))}")

    where = {"platform": this_platform()}
    folder = make_stub(Path.home(), PLAIN)
    foreign = "0 5 1 1 * /usr/bin/true"
    _write_crontab(run, f"{foreign}\n")
    expect(where["platform"], "wsl2", "the product knows this for WSL2")
    _expect_look(windows_task, run, "no-windows", "it sees that Windows can't be asked")
    expect(schedule.scheduler(run, **where), None, "nothing is scheduled yet")
    made = schedule.install(run, folder, time="04:10", **where)
    expect(made, "installed", "the update can be turned on, and cron is up")
    expect(schedule.scheduler(run, **where), "cron", "cron runs it")
    expect(schedule.installed_time(run, **where), "04:10", "at the time that was asked for")
    renewed = schedule.refresh(Console(), run, folder, **where)
    expect(renewed, "unchanged", "an update renews the crontab line without trouble")
    expect(schedule.remove(run, **where), "removed", "it can be turned off")
    left = run(["crontab", "-l"]).out.split("\n")
    expect(foreign in left, True, "a line that isn't ours stays")
    expect(any("embeddington" in line for line in left), False, "our line is gone")
    run(["crontab", "-r"])


def _write_crontab(run, text):
    file = Path.home() / "ci-crontab"
    file.write_text(text)
    res = run(["crontab", str(file)])
    if res.rc != 0:
        raise Wrong(f"the crontab can't be written: {res.err}")


def in_interop_back():
    """With the setting gone, Windows answers again."""
    windows_task, _, run = _product()
    _expect_look(windows_task, run, "absent", "with interop back, Windows answers again")


# The real install.


def _machine():
    """The other test's machine, with the install in a folder with a space."""
    ci = _full_install()
    work = Path.home() / "ci-work"  # not /tmp, which a new start of WSL2 can empty
    work.mkdir(exist_ok=True)
    m = ci.Machine(SOURCE, os.environ, work)
    m.clone = m.home / "My Files" / "embeddington"
    return ci, m


def _wait_for_runtime():
    """Wait until the container runtime answers, which takes a moment after a start of WSL2."""
    end = time.monotonic() + 180
    while True:
        res = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=120)
        if res.returncode == 0:
            return
        if time.monotonic() > end:
            raise Wrong(f"the container runtime doesn't answer: {res.stderr[-1500:]}")
        time.sleep(3)


def _check(ci, m):
    """The other test's health check, for an install that has no Claude server's packages.

    Raises:
        Wrong: A row isn't ok that should be, or is missing.
    """
    doc = m.document(m.command, "check", "--json", ok=(0, 1))
    rows = [*doc.get("preflight", []), *doc.get("rows", [])]
    red = []
    for row in rows:
        name, detail = row["name"], row["detail"]
        excused = (
            (name, detail) == OPTIONAL
            or (name == ci.MAY_BE_UNKNOWN and row.get("unknown"))
            or (name == ci.CLAUDE_ROW and not m.has_claude)
        )
        mark = "ok " if row["ok"] else "?  " if excused else "RED"
        print(f"    {mark} {name}: {detail}", flush=True)
        if mark == "RED":
            red.append(f"{name}: {detail}")
    missing = sorted(ci.CORE_ROWS - {row["name"] for row in rows})
    if missing or red or not doc.get("healthy"):
        raise Wrong(
            f"the check isn't all ok: {'; '.join(red) or 'no red row'}; missing: {missing}; "
            f"healthy: {doc.get('healthy')}; {doc.get('error') or 'no error'}"
        )


def _well(ci, m):
    """The health check, once the containers had time to start again with WSL2."""
    began = time.monotonic()
    end = began + 600
    while True:
        try:
            _check(ci, m)
            return note(f"it was well after {time.monotonic() - began:.0f} s")
        except (Wrong, ci.Wrong) as err:
            if time.monotonic() > end:
                raise
            note(f"not well yet: {err}")
            time.sleep(20)


def _scheduled(m):
    """What ``embeddington status`` says about the schedule."""
    return m.document(m.command, "status", "--json")["updates"]["schedule"]


def _approve(m, proposal):
    m.answer("y", m.command, "approve", proposal, timeout=300)


def _waiting(m, kind):
    """The id of the one change of this kind that waits for a person."""
    found = m.document(m.command, "pending", "--json")["pending"]
    ids = [one["id"] for one in found if one["kind"] == kind]
    if len(ids) != 1:
        raise Wrong(f"one {kind} should be waiting: {[one['id'] for one in found]}")
    return ids[0]


def good_result(doc, codes):
    """Look that an install or update went well, and return its exit code.

    Args:
        doc: Its result document.
        codes: The exit codes that are fine.

    Raises:
        Wrong: It didn't.
    """
    cards = [*doc.get("errors", []), *filter(None, [doc.get("error")])]
    said = [f"{card['code']} {card['summary']}" for card in cards]
    waiting = [one["title"] for one in doc.get("pending", [])]
    note(f"exit code {doc.get('exit_code')}, waiting: {waiting}")
    if said or doc.get("exit_code") not in codes or not doc.get("receipt"):
        raise Wrong(f"exit code {doc.get('exit_code')}, errors {said}, waiting {waiting}")
    return doc["exit_code"]


def in_runtime():
    """The container runtime answers the ordinary user after a start of WSL2."""
    _wait_for_runtime()
    for argv in (
        ["docker", "version"],
        ["docker", "compose", "version"],
        ["docker", "buildx", "ls"],
    ):
        res = subprocess.run(argv, capture_output=True, text=True, timeout=120)
        note(f"{shlex.join(argv)}: {' | '.join(res.stdout.split(chr(10)))[:400]}")
        if res.returncode != 0:
            raise Wrong(f"`{shlex.join(argv)}` ended with {res.returncode}: {res.stderr[-1000:]}")
    ok("the container runtime answers the ordinary user")


def in_install():
    """Install one release with answers, the nightly update among them."""
    ci, m = _machine()
    _wait_for_runtime()
    ci.prepare(m)
    m.clone.parent.mkdir(exist_ok=True)
    source = {
        "EMBEDDINGTON_CLONE_URL": f"file://{m.origin}",
        "EMBEDDINGTON_INSTALL_DIR": str(m.clone),
    }
    launcher = m.work / "install.sh"
    plan = m.document("bash", launcher, "--plan", "--json", **source)
    questions = {one["id"]: one for one in plan["questions"]}
    offered = [one["value"] for one in questions.get("releases", {}).get("options", [])]
    names = [name for name in offered if name != "all"]
    if not names or "updates" not in questions:
        raise Wrong(f"the plan doesn't ask for releases and updates: {sorted(questions)}")
    answers = {"releases": names[0], "updates": "on"}
    if "path_entry" in questions:
        answers["path_entry"] = "no"
    file = m.work / "answers.json"
    file.write_text(json.dumps(answers))
    note(f"answers: {answers}")
    command = ("bash", launcher, "--answers", file)
    doc = m.document(*command, ok=(0, 1, 3), timeout=ci.INSTALL_TIMEOUT, **source)
    good_result(doc, (3,))
    ok("the install went well, and the nightly update waits for a person")
    _check_after_install(ci, m)
    print(subprocess.run(["df", "-h", "/"], capture_output=True, text=True).stdout, flush=True)


def _check_after_install(ci, m):
    """Look once, as a person does. Only when that isn't well, say so and wait."""
    try:
        _check(ci, m)
    except (Wrong, ci.Wrong) as err:
        finding(f"right after the install the health check isn't all ok: {err}")
        _well(ci, m)
        ok("the install is well after a wait")
    else:
        ok("the install is well right after it")


def in_findings():
    """Print the findings of all steps so far once more."""
    kept = Path.home() / FOUND
    print(kept.read_text(encoding="utf-8") if kept.exists() else "no findings", flush=True)


def in_approve():
    """Approve the waiting nightly update, as a person does in a terminal."""
    _, m = _machine()
    expect(_scheduled(m), None, "status shows no schedule before the yes")
    _approve(m, _waiting(m, "schedule-install"))
    expect(_scheduled(m), "task-scheduler 06:00", "status names Windows' Task Scheduler")


def in_before_night(at):
    """Set the time, publish a newer commit, and keep what the records say now."""
    ci, m = _machine()
    m.run(m.command, "settings", "set", "updates.time", at)
    expect(_scheduled(m), f"task-scheduler {at}", "the nightly update has the new time")
    edit = m.work / "edit"
    m.run("git", "clone", "-q", f"file://{m.origin}", edit)
    m.git(edit, "commit", "-q", "--allow-empty", "-m", "a newer commit")
    m.git(edit, "push", "-q", "origin", "HEAD:main")
    state = ci._state_dir(m)
    (m.work / "before.json").write_text(
        json.dumps(
            {
                "commit": m.git(edit, "rev-parse", "HEAD"),
                "record": ci._text(state / ci.RECORD_NAME),
                "history": ci._text(state / ci.HISTORY_NAME),
                "boot": BOOT_ID.read_text(),
            }
        )
    )


def _show_start(ci, m):
    """Print how the nightly run began: its log, and the commands it ran first, with times."""
    log = ci._text(ci._log(m)) or "(nothing)"
    runs = ci._text(ci._state_dir(m) / "run.log") or "(nothing)"
    last = runs.rpartition("=== embeddington run")[2]
    for what, text in (("the start of the nightly log", log), ("its first commands", last)):
        for secret in ci._secrets(m):
            text = text.replace(secret, "***")
        lines = [line[:200] for line in text.splitlines()[:60]]
        print("\n".join([f"-- {what}", *lines]), flush=True)


def night_went(last, log):
    """Which way the nightly run took, and whether the databases answered at its start.

    Args:
        last: Its entry in the history.
        log: The nightly log, or None.

    Returns:
        A sentence.
    """
    flow = last.get("flow")
    if SLOW_STORES in (log or ""):
        stores = "the databases didn't answer at its start, and it waited for them"
    elif flow == "update":
        stores = "the databases answered at its start"
    else:
        stores = "so at its start the databases, or something else of the install, didn't answer"
    return f"the nightly run went the way of the {flow}; {stores}"


def judge_night(before, record, history, log):
    """Look that the night's run was a whole update that worked.

    Args:
        before: The "record" and "history" texts from before it.
        record: The update record now, or None.
        history: The run history now, or None.
        log: The nightly log, or None.

    Raises:
        Wrong: It wasn't.
    """
    if history in (None, before["history"]):
        raise Wrong("the nightly run recorded nothing in the history")
    last = json.loads(history.strip().splitlines()[-1])
    note(f"the history says: {last}")
    note(night_went(last, log))
    if last.get("flow") == "install":
        raise Wrong(
            "the nightly run took the install for none and went the install's way, which brings "
            f"no new code: {last}"
        )
    if last.get("flow") != "update" or last.get("ok") is not True:
        raise Wrong(f"the nightly run wasn't an update that worked: {last}")
    if record in (None, before["record"]):
        raise Wrong("the nightly run recorded no successful update")
    note(f"the update record says: {record.strip()}")
    if json.loads(record).get("pull") != "ok":
        raise Wrong("the nightly run couldn't bring the new code")
    if "Receipt" not in (log or ""):
        raise Wrong("the nightly log doesn't go as far as the receipt")
    if "EMB-62" in log:
        raise Wrong("the nightly run had trouble with its own schedule (EMB-62)")


def in_after_night(at):
    """Judge the run that Windows started."""
    ci, m = _machine()
    going = subprocess.run(["pgrep", "-af", "embeddington-setup"], capture_output=True, text=True)
    if going.stdout.strip():
        raise Wrong(f"Windows calls the task over, but its update still runs: {going.stdout}")
    before, state = json.loads((m.work / "before.json").read_text()), ci._state_dir(m)
    _show_start(ci, m)
    ci._show_end(m)
    if BOOT_ID.read_text() == before["boot"]:
        raise Wrong("WSL2 wasn't stopped before the night: it is still the same start")
    judge_night(
        before,
        ci._text(state / ci.RECORD_NAME),
        ci._text(state / ci.HISTORY_NAME),
        ci._text(ci._log(m)),
    )
    ok("Windows started WSL2 and a whole nightly update ran in it")
    commit = m.git(m.clone, "rev-parse", "HEAD")
    expect(commit, before["commit"], "the nightly run brought the newer commit")
    expect(_scheduled(m), f"task-scheduler {at}", "the nightly run kept its own task")
    _wait_for_runtime()
    _well(ci, m)
    ok("the install is well after the night")


def _unattended_update(ci, m):
    _wait_for_runtime()
    command = (m.command, "update", "--yes", "--json")
    doc = m.document(*command, ok=(0, 1, 3), timeout=ci.INSTALL_TIMEOUT)
    good_result(doc, (0, 3))
    return doc


def _our_lines(m):
    """Our lines in the crontab; an empty list also without a crontab."""
    res = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=60)
    return [line for line in res.stdout.splitlines() if "embeddington" in line]


def in_update_while_off():
    """An unattended update while the task is turned off in Windows."""
    ci, m = _machine()
    expect(_scheduled(m), None, "status shows no schedule while the task is off")
    doc = _unattended_update(ci, m)
    expect(doc["status"]["updates"]["schedule"], None, "the update turned nothing on")
    expect(_our_lines(m), [], "it wrote no crontab line either")


def in_turn_off():
    """Turn the nightly update off, as a person does."""
    _, m = _machine()
    command = (m.command, "settings", "set", "updates.enabled", "off", "--json")
    _approve(m, m.document(*command, ok=(3,))["proposal_id"])
    expect(_scheduled(m), None, "status shows no schedule after turning it off")


def in_move():
    """Write the crontab line of an older version, and let an update offer the move."""
    ci, m = _machine()
    hour, minute = OLD_TIME.split(":")
    tab = m.work / "crontab"
    tab.write_text(
        f"{ci.FOREIGN_LINE}\n{int(minute)} {int(hour)} * * * PATH=/usr/bin:$PATH; "
        f"cd {shlex.quote(str(m.clone))} && set -a && . consumer/.env && set +a && "
        f".venv/bin/embeddington-setup --yes >> $HOME/{LOG} 2>&1\n"
    )
    m.run("crontab", tab)
    expect(_scheduled(m), f"cron {OLD_TIME}", "status names cron for the old line")
    _unattended_update(ci, m)
    expect(len(_our_lines(m)), 1, "the update left the old line in place")
    _approve(m, _waiting(m, "schedule-move"))
    expect(_our_lines(m), [], "the approved move took the old line away")
    lines = m.run("crontab", "-l").splitlines()
    expect(ci.FOREIGN_LINE in lines, True, "the line that isn't ours stayed")
    expect(_scheduled(m), f"task-scheduler {OLD_TIME}", "the move kept the old line's time")


def in_uninstall():
    """Uninstall with the data."""
    ci, m = _machine()
    _wait_for_runtime()
    ci.uninstall(m)
    expect(_our_lines(m), [], "no crontab line is left")
    ok("the uninstall left nothing in the distribution")


def in_evidence():
    """Print what the distribution knows after a fault. The product hides its own secrets."""
    for argv in (
        ["uptime"],
        ["df", "-h", "/"],
        ["free", "-m"],
        ["systemctl", "is-active", "docker", "cron"],
        ["systemctl", "--failed", "--no-pager"],
        ["docker", "ps", "-a"],
        ["pgrep", "-af", "embeddington"],
        ["crontab", "-l"],
    ):
        print(f"-- {shlex.join(argv)}", flush=True)
        try:
            res = subprocess.run(argv, capture_output=True, text=True, timeout=30)
            print((res.stdout + res.stderr).strip(), flush=True)
        except (OSError, subprocess.TimeoutExpired) as err:
            print(f"(can't be had: {err})", flush=True)
    ci, m = _machine()
    _show_start(ci, m)
    ci._show_end(m)
    ci._show_logs(m)


INSIDE = {
    "modules": in_modules,
    "findings": in_findings,
    "task": in_task,
    "stub": in_stub,
    "ran": in_ran,
    "reads-off": in_reads_off,
    "remove-task": in_remove_task,
    "no-interop": in_no_interop,
    "interop-back": in_interop_back,
    "runtime": in_runtime,
    "install": in_install,
    "approve": in_approve,
    "before-night": in_before_night,
    "after-night": in_after_night,
    "update-while-off": in_update_while_off,
    "turn-off": in_turn_off,
    "move": in_move,
    "uninstall": in_uninstall,
    "evidence": in_evidence,
}


# The steps that ask Windows through the product's own code, in this process.
ASKING = {"modules", "task", "stub", "reads-off", "remove-task", "no-interop", "interop-back"}


def inside(name, words):
    """Run one step in the distribution.

    Args:
        name: A key of `INSIDE`.
        words: What the step takes.

    Returns:
        The exit code. The Windows side collects the evidence.
    """
    try:
        INSIDE[name](*words)
    except Exception as err:  # noqa: BLE001 - whatever it is, the log has to say it
        if type(err).__name__ != "Wrong":  # ours or the other test's
            traceback.print_exc(file=sys.stdout)
            said = getattr(err, "evidence", None)
            if said:
                note(f"evidence: {said}")
            if name in ASKING:  # such as a PowerShell that hangs
                windows_task, _, run = _product()
                _tell_powershell(windows_task, run)
        print(f"FAIL inside, {name}: {err}", flush=True)
        return 1
    return 0


def main(argv=None, env=None, system=None):
    """Run the test, or with ``--inside`` one step of it.

    Args:
        argv: The arguments. Default: this process's.
        env: The environment. Default: this process's.
        system: What `os.name` says; given in tests.

    Returns:
        The exit code: 0 when everything was proven.
    """
    argv = sys.argv[1:] if argv is None else argv
    env = os.environ if env is None else env
    # Windows' own code page has no sign for much of what is printed, and that would be an error.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    within = argv[:1] == ["--inside"]
    why = refusal_inside() if within else refusal(env, system or os.name)
    if why:
        print(f"FAIL {why}", flush=True)
        return 1
    if within and len(argv) > 1 and argv[1] in INSIDE:
        return inside(argv[1], argv[2:])
    if argv not in ([], ["--quick"]):
        print("usage: ci_wsl_nightly.py [--quick]", flush=True)
        return 2
    return prove(Computer(env), CHEAP if argv else [*CHEAP, *REAL])


if __name__ == "__main__":
    sys.exit(main())
