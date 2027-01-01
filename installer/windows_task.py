"""The nightly update in WSL2 as a task in Windows' Task Scheduler, in one place.

WSL2 shuts down when nobody uses it, and cron with it. Windows' Task Scheduler starts WSL2 for
the update. It is asked through PowerShell, from inside the distribution.

Windows translates its messages and writes them in a code page of its own. So the scripts print
only lines of ours in ASCII: an error as its number, and a task's XML as base64. Names and paths
go into a script as base64 too, so none of them can end the string it stands in.
"""

import base64
import binascii
import os
import pwd
import re
import shlex
import subprocess
import time as clock
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

from installer import cron
from installer.errors import Evidence, SetupError
from installer.launchd import TURN_ON
from installer.runlog import redact_urls
from installer.runner import TimeoutExpired

POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
WHERE = "Windows' Task Scheduler"
# A change has a limit of its own, since a nightly run has nobody who could end it.
CHANGE_SECONDS = 120
# `status` asks several times in a row, and each time takes about a second.
_REMEMBER_SECONDS = 5
_WSL = r"C:\Windows\System32\wsl.exe"
_CONHOST = r"C:\Windows\System32\conhost.exe"  # without it a console window pops up
_MISSING, _REFUSED = "80070002", "80070005"
_CREATE_OR_UPDATE, _INTERACTIVE_TOKEN = 6, 3
_UNCHANGED = "so the nightly task wasn't changed."
_TURN_OFF = "embeddington settings set updates.enabled off"

# `emb-on` says that PowerShell runs our script at all. Where a company restricts PowerShell
# (its "constrained language"), a script can't reach Task Scheduler.
_SCRIPT = (
    "$ProgressPreference='SilentlyContinue';$ErrorActionPreference='Stop';"
    "if($ExecutionContext.SessionState.LanguageMode -ne 'FullLanguage'){{'emb-blocked';exit 9}};"
    "[Console]::Out.WriteLine('emb-on');"
    "function T($b){{[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b))}};"
    "try{{$n='embeddington update - '+[Environment]::UserName+' - '+(T '{name}');"
    "$s=New-Object -ComObject Schedule.Service;$s.Connect();$f=$s.GetFolder('\\');$r='';"
    "{action};[Console]::Out.WriteLine('emb-ok '+$r)"
    "}}catch{{$e=$_.Exception.GetBaseException();"
    "[Console]::Out.WriteLine('emb-failed {{0:X8}}' -f $e.HResult);exit 9}}"
)
_GET = "$r=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($f.GetTask($n).Xml))"
_DELETE = "$f.DeleteTask($n,0)"
_REGISTER = (
    "$f.RegisterTask($n,(T '{xml}'),"
    f"{_CREATE_OR_UPDATE},$null,$null,{_INTERACTIVE_TOKEN})|Out-Null"
)

_XML = """<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
<Triggers><CalendarTrigger><StartBoundary>{day}T{time}:00</StartBoundary>
<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger></Triggers>
<Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType>
<RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
<Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
<StartWhenAvailable>true</StartWhenAvailable>
<WakeToRun>false</WakeToRun>
<ExecutionTimeLimit>PT12H</ExecutionTimeLimit></Settings>
<Actions Context="Author"><Exec><Command>{command}</Command>
<Arguments>{arguments}</Arguments></Exec></Actions></Task>"""
# What we set that is also Windows' default, so Windows may leave it out.
_DEFAULTS = {
    "DaysInterval": "1",
    "RunLevel": "LeastPrivilege",
    "MultipleInstancesPolicy": "IgnoreNew",
    "WakeToRun": "false",
}


@dataclass(frozen=True)
class Look:
    """What Windows' Task Scheduler says about our task.

    Attributes:
        state: "there", "absent", "unknown" when it gave no usable answer, or "no-windows" when
            Windows programs can't be started from here.
        time: When the task runs, as ``"HH:MM"``; None when that can't be read.
    """

    state: str
    time: str | None


@dataclass(frozen=True)
class _Answer:
    """What one script came to.

    Attributes:
        kind: "ok", "failed" (``data`` is the HRESULT), "unknown" or "no-windows".
        data: What the script handed back.
        rc: PowerShell's exit code, when there was one.
        said: What PowerShell printed, when none of it was ours.
    """

    kind: str
    data: str = ""
    rc: int | None = None
    said: str = ""


_seen: dict = {}


def _forget():
    """Forget every look. One that is still going on keeps the old dict, so it is forgotten too."""
    global _seen
    _seen = {}


def _quote(path):
    """A path as one shell word, without the `%` and `$(` that Task Scheduler would expand."""
    written = {"%": '"$p"', "$": '"$d"'}
    parts = re.split(r"(%|\$(?=\())", str(path))
    return "".join(written.get(part) or shlex.quote(part) for part in parts if part)


def command(repo_root, *, which=None, env=None, home=None):
    """The shell command the task runs, as the preview shows it.

    Everything it prints goes to the log, also what `cd` says about a folder that is gone.

    Args:
        repo_root: the clone root the command cd's into.
        which: shutil.which-compatible; injected in tests.
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        The command for `/bin/sh -c`. It holds no password, key or token.
    """
    home = Path.home() if home is None else Path(home)
    docker_dir = cron._docker_dir(which)
    path = f"PATH={_quote(docker_dir)}:$PATH; " if docker_dir else ""
    update = cron.update_command(repo_root, quote=_quote, env=env, home=home)
    line = f"{{ {path}{update}; }} >> {_quote(home / 'embeddington-update.log')} 2>&1"
    signs = (('"$p"', r"p=`printf '\045'`; "), ('"$d"', r"d=`printf '\044'`; "))
    return "".join(setting for sign, setting in signs if sign in line) + line


def task_xml(repo_root, *, distro, user, time, which=None, env=None, home=None):
    """The task, as Task Scheduler takes it.

    Args:
        repo_root: the clone root the command cd's into.
        distro: The WSL distribution the update runs in.
        user: The Linux user it runs as.
        time: The daily run time as ``"HH:MM"`` (24-hour), on Windows' clock.
        which: shutil.which-compatible; injected in tests.
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        The XML text.

    Raises:
        ValueError: When ``time`` isn't a 24-hour time.
    """
    shell = ["/bin/sh", "-c", command(repo_root, which=which, env=env, home=home)]
    words = ["--headless", _WSL, "-d", distro, "-u", user, "--exec", *shell]
    return _XML.format(
        day=date.today().isoformat(),
        time=cron.normalize_time(time),
        command=escape(_CONHOST),
        arguments=escape(subprocess.list2cmdline(words)),
    )


def _whose(run, env):
    """The distribution and the Linux user a task is for, or None when one isn't known."""
    distro = env.get("WSL_DISTRO_NAME")
    if not distro:  # cron doesn't hand it on
        try:
            res = run(["wslpath", "-w", "/"])
        except OSError:
            return None
        found = re.match(r"\\\\(?:wsl\.localhost|wsl\$)\\([^\\]+)", res.out.strip(), re.IGNORECASE)
        if res.rc != 0 or not found:
            return None
        distro = found.group(1)
    try:
        return distro, pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return None


def _name(whose):
    """The part of the task's name that comes from Linux; the script puts the rest before it.

    A `\\` would make a folder, and Windows refuses the other signs.
    """
    return re.sub(r'[\\/:*?"<>|%]', lambda sign: f"%{ord(sign[0]):02X}", " - ".join(whose))


def _base64(text, encoding="utf-8"):
    return base64.b64encode(text.encode(encoding)).decode()


def _ask(run, whose, action, **limit):
    """Run one script in PowerShell. Raises only TimeoutExpired."""
    script = _SCRIPT.format(name=_base64(_name(whose)), action=action)
    argv = [POWERSHELL, "-NoProfile", "-NonInteractive", "-EncodedCommand"]
    try:
        res = run(
            [*argv, _base64(script, "utf-16-le")], stdin_devnull=True, errors="replace", **limit
        )
    except OSError as err:  # with interop off, Linux can't start a Windows program at all
        return _Answer("no-windows", said=err.strerror or "")
    ended = re.search(r"^emb-(ok|failed) ?(\S*)\s*$", res.out, re.MULTILINE)
    if ended:
        return _Answer(ended[1], ended[2], res.rc)
    # Redact first, then cut, so a cut can't leave a credential the scrub no longer sees.
    said = redact_urls(res.err or res.out or "").strip()[-200:]
    began = re.search(r"^emb-on\s*$", res.out, re.MULTILINE)
    return _Answer("no-windows" if res.rc > 0 and not began else "unknown", rc=res.rc, said=said)


def _read(run, env):
    """Our task's XML as an "ok" `_Answer`, remembered for a moment. Raises TimeoutExpired."""
    seen, key = _seen, (run, env.get("WSL_DISTRO_NAME"))
    until, answer = seen.get(key, (0, None))
    if answer and clock.monotonic() < until:
        return answer
    whose = _whose(run, env)
    answer = _ask(run, whose, _GET) if whose else _Answer("no-windows")
    if answer.kind == "ok":
        try:
            xml = base64.b64decode(answer.data, validate=True).decode("utf-8")
            answer = _Answer("ok", xml, answer.rc)
        except (binascii.Error, UnicodeDecodeError):
            answer = _Answer("unknown", rc=answer.rc, said="an answer that can't be read")
    now = clock.monotonic()
    for old in [old for old, (until, _) in list(seen.items()) if until <= now]:
        seen.pop(old, None)  # or the app, open for days, would keep every `run` it ever had
    seen[key] = (now + _REMEMBER_SECONDS, answer)
    return answer


def _values(xml):
    """Every value in a task's XML as (name, text) pairs; [] when it can't be read."""
    try:
        found = ET.fromstring(xml).iter()
    except ET.ParseError:
        return []
    return [(one.tag.rpartition("}")[2], (one.text or "").strip()) for one in found if not len(one)]


def _time(values):
    """The one time of day a task runs, as ``"HH:MM"``, or None."""
    starts = [text for name, text in values if name == "StartBoundary"]
    # A time with a zone isn't on Windows' own clock.
    found = re.fullmatch(r"\S+T(\d\d:\d\d):\d\d(?:\.\d+)?", starts[0]) if len(starts) == 1 else None
    try:
        return cron.normalize_time(found[1]) if found else None
    except ValueError:
        return None


def _same(ours, theirs):
    """Whether a task does what ours would: Windows writes the XML anew and adds to it."""
    ours, theirs = _values(ours), _values(theirs)
    have = {**_DEFAULTS, **dict(theirs)}
    return _time(ours) == _time(theirs) and all(
        have.get(name) == text for name, text in ours if name != "StartBoundary"
    )


def look(run, *, env=None, home=None):
    """Whether our task is there, and when it runs.

    The answer is remembered for 5 seconds, or until the task is changed from here.

    Args:
        run: runner.run-compatible callable.
        env: Environment mapping the distribution is read from (default: os.environ).
        home: Taken like the other readers; a task isn't in the home folder.

    Returns:
        A `Look`. Any task with our name counts as ours.

    Raises:
        TimeoutExpired: Windows didn't answer within the time limit ``run`` has.
    """
    answer = _read(run, os.environ if env is None else env)
    if answer.kind == "ok":
        return Look("there", _time(_values(answer.data)))
    if answer.kind == "failed":
        return Look("absent" if answer.data == _MISSING else "unknown", None)
    return Look(answer.kind, None)


def available(run, *, env=None):
    """Whether Windows can be asked from here, even if it then refuses.

    Args:
        run: runner.run-compatible callable.
        env: Environment mapping the distribution is read from (default: os.environ).

    Returns:
        False where no Windows program can be started: then there is only cron.

    Raises:
        TimeoutExpired: Windows didn't answer within the time limit ``run`` has.
    """
    return look(run, env=env).state != "no-windows"


def _error(answer, fix, again):
    """EMB-62 for a script that didn't do what it should."""
    said = f"HRESULT {answer.data}" if answer.kind == "failed" else answer.said
    if answer.kind == "no-windows":
        what = "No Windows program can be started from here"
    elif answer.data == _REFUSED:
        what = f"{WHERE} refused it"
    else:
        what = f"{WHERE} gave no usable answer"
    reason = " ".join(said.split()) or "no message"
    return SetupError(
        "EMB-62",
        f"{what} ({reason}), {_UNCHANGED}",
        fix,
        fix_command=again,
        evidence=Evidence("powershell.exe", answer.rc, said),
    )


def _late(fix, again):
    """EMB-62 for a script that was still running when its time was over."""
    return SetupError(
        "EMB-62",
        f"{WHERE} didn't answer in time, so it isn't known whether the nightly task changed.",
        fix,
        fix_command=again,
        evidence=Evidence("powershell.exe", None, ""),
    )


def _run_again(again):
    return (
        f"Run `{again}` again in a few minutes. If it still fails, open Task Scheduler in Windows "
        'and look for a task whose name starts with "embeddington update".'
    )


def _change(run, whose, action):
    """Run a script that changes the task, and forget what was seen before."""
    try:
        return _ask(run, whose, action, timeout=CHANGE_SECONDS)
    finally:
        _forget()


def _register(run, repo_root, *, time, which, env, home, again):
    """Register the task in one step: Windows keeps the old one when it refuses the new one."""
    fix = _run_again(again)
    try:
        whose = _whose(run, env)
        if whose is None:
            raise _error(_Answer("no-windows"), fix, again)
        distro, user = whose
        xml = task_xml(
            repo_root, distro=distro, user=user, time=time, which=which, env=env, home=home
        )
        answer = _change(run, whose, _REGISTER.format(xml=_base64(xml)))
    except SetupError:
        raise
    except TimeoutExpired as err:
        raise _late(fix, again) from err
    if answer.kind != "ok":
        raise _error(answer, fix, again)


def install(run, repo_root, *, time, which=None, env=None, home=None):
    """Register the task, or replace the one that is there, without asking anything.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root the command cd's into.
        time: The daily run time as ``"HH:MM"``, on Windows' clock.
        which: shutil.which-compatible; injected in tests.
        env: Environment mapping the distribution and the state folder are read from
            (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        "installed".

    Raises:
        SetupError: EMB-62 when Windows can't be asked or refuses. The task that was there
            stays. After a timeout that isn't known, and the message says so.
        ValueError: When ``time`` isn't a 24-hour time.
    """
    env = os.environ if env is None else env
    _register(run, repo_root, time=time, which=which, env=env, home=home, again=TURN_ON)
    return "installed"


def remove(run, *, env=None, home=None):
    """Delete the task of this Windows user, distribution and Linux user, and no other.

    Args:
        run: runner.run-compatible callable.
        env: Environment mapping the distribution is read from (default: os.environ).
        home: Taken like the other functions; a task isn't in the home folder.

    Returns:
        "removed", or "absent" when there is no such task. Where no Windows program can be
        started, it is "absent" too: `available` tells the two apart.

    Raises:
        SetupError: EMB-62 when Windows refuses or doesn't answer.
    """
    fix = (
        f"Run `{_TURN_OFF}` again in a few minutes. If it still fails, open Task Scheduler in "
        "Windows and delete the embeddington task yourself."
    )
    try:
        whose = _whose(run, os.environ if env is None else env)
        if whose is None:
            return "absent"
        fix = fix.replace(
            "the embeddington task", f'the "embeddington update" task that ends in "{_name(whose)}"'
        )
        answer = _change(run, whose, _DELETE)
    except SetupError:
        raise
    except TimeoutExpired as err:
        raise _late(fix, _TURN_OFF) from err
    if answer.kind == "ok":
        return "removed"
    if answer.kind == "no-windows" or answer.data == _MISSING:
        return "absent"
    raise _error(answer, fix, _TURN_OFF)


def refresh(run, repo_root, *, time=None, which=None, strict=False, env=None, home=None):
    """Silently bring an existing task to the current form.

    The task's own run may do this: Windows lets it go on to its end.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root the command cd's into.
        time: The new ``"HH:MM"``; None keeps the task's time (or 06:00 when it has no single
            one).
        which: shutil.which-compatible; injected in tests.
        strict: When True, a failure raises its EMB-62 instead of returning "failed".
        env: Environment mapping the distribution and the state folder are read from
            (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        "refreshed" | "unchanged" | "absent" | "failed".

    Raises:
        SetupError: EMB-62 with ``strict`` when the task couldn't be read or changed.
        ValueError: When ``time`` isn't a 24-hour time.
    """
    env = os.environ if env is None else env
    # With a schedule there, turning it on again would change nothing.
    again = f"embeddington settings set updates.time {time}" if time else "embeddington update"
    try:
        try:
            answer, whose = _read(run, env), _whose(run, env)
        except SetupError:
            raise
        except TimeoutExpired as err:
            raise _late(_run_again(again), again) from err
        if answer.kind == "no-windows" or answer.data == _MISSING or whose is None:
            return "absent"
        if answer.kind != "ok":
            raise _error(answer, _run_again(again), again)
        how = {"which": which, "env": env, "home": home}
        how["time"] = time or _time(_values(answer.data)) or cron.DEFAULT_TIME
        distro, user = whose
        if _same(task_xml(repo_root, distro=distro, user=user, **how), answer.data):
            return "unchanged"
        _register(run, repo_root, again=again, **how)
    except SetupError:
        if strict:
            raise
        return "failed"
    return "refreshed"
