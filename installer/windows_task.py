"""The nightly update in WSL2 as a task in Windows' Task Scheduler, in one place.

WSL2 shuts down when nobody uses it, and cron with it. Windows' Task Scheduler starts WSL2 for
the update. It is asked through PowerShell, from inside the distribution.

Windows translates its messages and writes them in a code page of its own. So the scripts print
only lines of ours in ASCII: an error as its number, and a task's XML as base64. Names and paths
go into a script as base64 too, so none of them can end the string it stands in.
"""

import base64
import binascii
import contextlib
import errno
import os
import pwd
import re
import shlex
import subprocess
import time as clock
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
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
# What a change asks and does has a limit, since a nightly run has nobody who could end it.
CHANGE_SECONDS = 120
LOOK_SECONDS = 30  # a look from anywhere: PowerShell can hang, and somebody waits for the screen
_LOOK = {"timeout": LOOK_SECONDS, "own_session": True}  # what runs out ends with all it started
_PAUSE_SECONDS = 2  # before a question that WSL couldn't pass on is asked again
# `status` asks several times in a row, and each time takes about a second.
_REMEMBER_SECONDS = 5
_WSL = r"C:\Windows\System32\wsl.exe"
_CONHOST = r"C:\Windows\System32\conhost.exe"  # without it a console window pops up
_MISSING, _REFUSED = "80070002", "80070005"
_CREATE_OR_UPDATE, _INTERACTIVE_TOKEN = 6, 3
UNCHANGED = "so the nightly task wasn't changed."
_TURN_OFF = "embeddington settings set updates.enabled off"

# `emb-on` says that PowerShell runs our script at all. Where a company restricts PowerShell
# (its "constrained language"), a script can't reach Task Scheduler. No cmdlet is used: WSL opened
# from PowerShell 7 hands on a module folder that Windows PowerShell can't use.
_SCRIPT = (
    "$ProgressPreference='SilentlyContinue';$ErrorActionPreference='Stop';"
    "if($ExecutionContext.SessionState.LanguageMode -ne 'FullLanguage'){{'emb-blocked';exit 9}};"
    "[Console]::Out.WriteLine('emb-on');"
    "function T($b){{[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b))}};"
    "try{{$n='embeddington update - '+[Environment]::UserName+' - '+(T '{name}');"
    "$s=[Activator]::CreateInstance([Type]::GetTypeFromProgID('Schedule.Service'));"
    "$s.Connect();$f=$s.GetFolder('\\');$r='';"
    "{action};[Console]::Out.WriteLine('emb-ok '+$r)"
    "}}catch{{$e=$_.Exception.GetBaseException();"
    "[Console]::Out.WriteLine('emb-failed {{0:X8}}' -f $e.HResult);exit 9}}"
)
_GET = "$r=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($f.GetTask($n).Xml))"
_DELETE = "$f.DeleteTask($n,0)"
_REGISTER = (
    f"[void]$f.RegisterTask($n,(T '{{xml}}'),{_CREATE_OR_UPDATE},$null,$null,{_INTERACTIVE_TOKEN})"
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
        state: One of these:

            - "there": it is there and runs.
            - "off": somebody disabled it in Windows, so nothing is scheduled.
            - "absent": Windows says that there is no such task.
            - "unknown": there was no usable answer. Never take it for "absent".
            - "no-windows": Windows programs can't be started from here, so there is only cron.
              The sign was clear, or the same failure came twice and Windows never answered this
              process before. A task from an earlier time may still be there.
        time: When the task runs, as ``"HH:MM"``; None when it doesn't or that can't be read.
    """

    state: str
    time: str | None


@dataclass(frozen=True)
class _Answer:
    """What one script came to.

    Attributes:
        kind: "ok", "failed" (``data`` is the HRESULT), "unknown" or "no-windows"; "fault" only
            between `_ask_once` and `_ask`.
        data: What the script handed back.
        rc: PowerShell's exit code, when there was one.
        said: What PowerShell printed, when none of it was ours.
    """

    kind: str
    data: str = ""
    rc: int | None = None
    said: str = ""


_NO_NAME = _Answer("unknown", said="the distribution's or the user's name couldn't be read")
_seen: dict = {}
# Whose tasks Windows has answered about in this process. Where it did, PowerShell isn't blocked,
# so a later failure is only a fault.
_answered: set = set()


def forget():
    """Forget every look, so that the next one asks Windows.

    One that is still going on keeps the old dict, so it is forgotten too.
    """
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


def _never_starts(err):
    """Whether an OSError says that the program isn't there or can't be run at all."""
    return err.errno in (errno.ENOENT, errno.EACCES, errno.EPERM, errno.ENOEXEC)


def _whose(run, env, **limit):
    """The distribution and the Linux user a task is for.

    Returns:
        ``(whose, None)``, or ``(None, answer)`` when one isn't known: "no-windows" where
        `wslpath` or PowerShell isn't there at all, as in a container, else "unknown".
    """
    distro = env.get("WSL_DISTRO_NAME")
    if not distro:  # cron doesn't hand it on
        try:
            res = run(["wslpath", "-w", "/"], **limit)
        except OSError as err:
            if _never_starts(err):
                return None, _Answer("no-windows", said=f"wslpath: {err.strerror}")
            return None, _without_a_name(run, **limit)
        if res.rc == 127:
            return None, _Answer("no-windows", rc=127, said=res.err)
        found = re.match(r"\\\\(?:wsl\.localhost|wsl\$)\\([^\\]+)", res.out.strip(), re.IGNORECASE)
        if res.rc != 0 or not found:
            return None, _without_a_name(run, **limit)
        distro = found.group(1)
    try:
        return (distro, pwd.getpwuid(os.getuid()).pw_name), None
    except KeyError:
        return None, _without_a_name(run, **limit)


def _without_a_name(run, **limit):
    """What is known without a task's name: at least whether PowerShell can be started."""
    nobody = ("no such distribution",)  # a real name has two parts, so this only reads, in vain
    answer = _ask_once(run, nobody, _GET, **limit)
    return answer if answer.kind == "no-windows" else _NO_NAME


def _name(whose):
    """The part of the task's name that comes from Linux; the script puts the rest before it.

    A `\\` would make a folder, and Windows refuses the other signs.
    """
    return re.sub(r'[\\/:*?"<>|%]', lambda sign: f"%{ord(sign[0]):02X}", " - ".join(whose))


def ending(run, *, env=None):
    """The end of our task's name: this distribution and Linux user. Never raises.

    Args:
        run: runner.run-compatible callable.
        env: Environment mapping the distribution is read from (default: os.environ).

    Returns:
        What a person looks for in Task Scheduler, or "" when it isn't known.
    """
    try:
        whose, _ = _whose(run, os.environ if env is None else env, **_LOOK)
    except TimeoutExpired:
        return ""
    return _name(whose) if whose else ""


def _base64(text, encoding="utf-8"):
    return base64.b64encode(text.encode(encoding)).decode()


def _ask_once(run, whose, action, **limit):
    """Run one script in PowerShell. "fault" means that it failed before our script began."""
    script = _SCRIPT.format(name=_base64(_name(whose)), action=action)
    argv = [POWERSHELL, "-NoProfile", "-NonInteractive", "-EncodedCommand"]
    try:
        res = run(
            [*argv, _base64(script, "utf-16-le")], stdin_devnull=True, errors="replace", **limit
        )
    except OSError as err:  # with interop off, Linux can't start a Windows program at all
        kind = "no-windows" if _never_starts(err) else "unknown"
        return _Answer(kind, said=err.strerror or "")
    began = re.search(r"^emb-on\s*$", res.out, re.MULTILINE)
    if began:
        _answered.add(whose)
    ended = re.search(r"^emb-(ok|failed) ?(\S*)\s*$", res.out, re.MULTILINE)
    if ended:
        return _Answer(ended[1], ended[2], res.rc)
    # Redact first, then cut, so a cut can't leave a credential the scrub no longer sees.
    said = redact_urls(res.err or res.out or "").strip()[-200:]
    if res.rc in (126, 127) or re.search(r"^emb-blocked\s*$", res.out, re.MULTILINE):
        kind = "no-windows"
    else:
        kind = "fault" if res.rc > 0 and not began else "unknown"
    return _Answer(kind, rc=res.rc, said=said)


def _ask(run, whose, action, sleep, **limit):
    """Run one script, and once more after a fault. Raises only TimeoutExpired.

    A fault can be a moment's trouble in WSL, or a company that blocks PowerShell. The second
    fails the same way each time, and Windows has never answered there.
    """
    answer = _ask_once(run, whose, action, **limit)
    if answer.kind != "fault":
        return answer
    sleep(_PAUSE_SECONDS)
    again = _ask_once(run, whose, action, **limit)
    if again.kind != "fault":
        return again
    blocked = again.rc == answer.rc and whose not in _answered
    return replace(again, kind="no-windows" if blocked else "unknown")


def _read(run, env, sleep, **limit):
    """Whose task it is, and its XML as an "ok" `_Answer`; both are remembered for a moment.

    Raises TimeoutExpired.
    """
    seen, key = _seen, (run, env.get("WSL_DISTRO_NAME"))
    until, *known = seen.get(key, (0,))
    if known and clock.monotonic() < until:
        return known
    whose, answer = _whose(run, env, **limit)
    if whose:
        answer = _ask(run, whose, _GET, sleep, **limit)
    if answer.kind == "ok":
        try:
            xml = base64.b64decode(answer.data, validate=True).decode("utf-8")
            answer = _Answer("ok", xml, answer.rc)
        except (binascii.Error, UnicodeDecodeError):
            answer = _Answer("unknown", rc=answer.rc, said="an answer that can't be read")
    now = clock.monotonic()
    for old in [old for old, (until, *_) in list(seen.items()) if until <= now]:
        seen.pop(old, None)  # or the app, open for days, would keep every `run` it ever had
    seen[key] = (now + _REMEMBER_SECONDS, whose, answer)
    return whose, answer


def _off(xml):
    """Whether somebody disabled the task, as a whole or by every trigger it has."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return False

    def disabled(part):
        return (part.findtext("{*}Enabled") or "").strip() in ("false", "0")

    triggers = root.findall("{*}Triggers/*")
    return any(map(disabled, root.findall("{*}Settings"))) or (
        bool(triggers) and all(map(disabled, triggers))
    )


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


def look(run, *, env=None, home=None, sleep=clock.sleep):
    """Whether our task is there, and when it runs.

    The answer is remembered for 5 seconds, or until the task is changed from here. So is that
    there was none in time, or a screen that looks three times would wait three times.

    Args:
        run: runner.run-compatible callable.
        env: Environment mapping the distribution is read from (default: os.environ).
        home: Taken like the other readers; a task isn't in the home folder.
        sleep: time.sleep-compatible; injected in tests.

    Returns:
        A `Look`. Any task with our name counts as ours.

    Raises:
        LookTimedOut: Windows didn't answer within `LOOK_SECONDS`.
    """
    from installer.engine.reading import LookTimedOut  # it imports this module

    env = os.environ if env is None else env
    seen, key = _seen, (run, env.get("WSL_DISTRO_NAME"), "late")
    try:
        if clock.monotonic() < seen.get(key, (0,))[0]:
            raise LookTimedOut([POWERSHELL])
        _, answer = _read(run, env, sleep, **_LOOK)
    except TimeoutExpired as err:
        seen[key] = (clock.monotonic() + _REMEMBER_SECONDS,)
        raise LookTimedOut([POWERSHELL]) from err
    if answer.kind == "ok":
        if _off(answer.data):
            return Look("off", None)
        return Look("there", _time(_values(answer.data)))
    if answer.kind == "failed":
        return Look("absent" if answer.data == _MISSING else "unknown", None)
    return Look(answer.kind, None)


def time_when_off(run, *, env=None, sleep=clock.sleep):
    """The time that a task somebody turned off in Windows would run at, to turn it on again.

    Args:
        run: runner.run-compatible callable.
        env: Environment mapping the distribution is read from (default: os.environ).
        sleep: time.sleep-compatible; injected in tests.

    Returns:
        ``"HH:MM"``, or None when the task isn't off, has no one plain time, or Windows doesn't
        answer.
    """
    try:
        _, answer = _read(run, os.environ if env is None else env, sleep, **_LOOK)
    except TimeoutExpired:
        return None
    off = answer.kind == "ok" and _off(answer.data)
    return _time(_values(answer.data)) if off else None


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
        f"{what} ({reason}), {UNCHANGED}",
        fix,
        fix_command=again,
        evidence=Evidence("powershell.exe", answer.rc, said),
    )


@contextlib.contextmanager
def _in_time(fix, again, ending=UNCHANGED):
    """Turn a timeout into EMB-62; ``ending`` says what became of the task."""
    try:
        yield
    except SetupError:
        raise  # `reading.LookTimedOut` is a TimeoutExpired too, and has its own words
    except TimeoutExpired as err:
        raise SetupError(
            "EMB-62",
            f"{WHERE} didn't answer in time, {ending}",
            fix,
            fix_command=again,
            evidence=Evidence("powershell.exe", None, ""),
        ) from err


def _run_again(again):
    return (
        f"Run `{again}` again in a few minutes. If it still fails, open Task Scheduler in Windows "
        'and look for a task whose name starts with "embeddington update".'
    )


def _place(run, env, fix, again):
    """`_whose` for a change. Raises EMB-62 when that isn't known."""
    with _in_time(fix, again):
        whose, answer = _whose(run, env, timeout=CHANGE_SECONDS)
    if answer and answer.kind != "no-windows":
        raise _error(answer, fix, again)
    return whose, answer


def _change(run, whose, action, sleep, fix, again):
    """Run a script that changes the task, and forget what was seen before. Raises EMB-62."""
    try:
        with _in_time(fix, again, "so it isn't known whether the nightly task changed."):
            return _ask(run, whose, action, sleep, timeout=CHANGE_SECONDS)
    finally:
        forget()


def _xml_for(whose, repo_root, **how):
    """`task_xml`, checked to be text that Windows can be given. Raises EMB-62."""
    distro, user = whose
    xml = task_xml(repo_root, distro=distro, user=user, **how)
    try:
        xml.encode("utf-8")
    except UnicodeEncodeError as err:
        raise SetupError(
            "EMB-62",
            f"A folder's name isn't valid UTF-8, {UNCHANGED}",
            "Look at the embeddington folder, your home folder, and the folders of embeddington's "
            "data and of the `docker` program. Rename the one with the odd letters, then try "
            "again.",
        ) from err
    return xml


def _register(run, whose, xml, sleep, fix, again):
    """Register the task in one step: Windows keeps the old one when it refuses the new one."""
    answer = _change(run, whose, _REGISTER.format(xml=_base64(xml)), sleep, fix, again)
    if answer.kind != "ok":
        raise _error(answer, fix, again)


def install(run, repo_root, *, time, which=None, env=None, home=None, sleep=clock.sleep):
    """Register the task, or replace the one that is there, without asking anything.

    A task that somebody disabled is replaced by one that runs.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root the command cd's into.
        time: The daily run time as ``"HH:MM"``, on Windows' clock.
        which: shutil.which-compatible; injected in tests.
        env: Environment mapping the distribution and the state folder are read from
            (default: os.environ).
        home: The user's home directory (default: Path.home()).
        sleep: time.sleep-compatible; injected in tests.

    Returns:
        "installed".

    Raises:
        SetupError: EMB-62 when Windows can't be asked or refuses. The task that was there
            stays. After a timeout that isn't known, and the message says so.
        ValueError: When ``time`` isn't a 24-hour time.
    """
    env = os.environ if env is None else env
    fix = _run_again(TURN_ON)
    whose, nowhere = _place(run, env, fix, TURN_ON)
    if nowhere:
        raise _error(nowhere, fix, TURN_ON)
    xml = _xml_for(whose, repo_root, time=time, which=which, env=env, home=home)
    _register(run, whose, xml, sleep, fix, TURN_ON)
    return "installed"


def remove(run, *, env=None, home=None, sleep=clock.sleep):
    """Delete the task of this Windows user, distribution and Linux user, and no other.

    Args:
        run: runner.run-compatible callable.
        env: Environment mapping the distribution is read from (default: os.environ).
        home: Taken like the other functions; a task isn't in the home folder.
        sleep: time.sleep-compatible; injected in tests.

    Returns:
        "removed"; "absent" when Windows says that there is no such task; or "no-windows" when
        no Windows program can be started, so that a task may still be there (see `Look`).

    Raises:
        SetupError: EMB-62 when Windows refuses or gives no usable answer.
    """
    fix = (
        f"Run `{_TURN_OFF}` again in a few minutes. If it still fails, open Task Scheduler in "
        "Windows and delete {}."
    )
    env = os.environ if env is None else env
    whose, nowhere = _place(run, env, fix.format("the embeddington task yourself"), _TURN_OFF)
    if nowhere:
        return "no-windows"
    fix = fix.format(f'the "embeddington update" task that ends in "{_name(whose)}" yourself')
    answer = _change(run, whose, _DELETE, sleep, fix, _TURN_OFF)
    if answer.kind == "ok":
        return "removed"
    if answer.kind == "no-windows":
        return "no-windows"
    if answer.data == _MISSING:
        return "absent"
    raise _error(answer, fix, _TURN_OFF)


def refresh(
    run,
    repo_root,
    *,
    time=None,
    which=None,
    strict=False,
    env=None,
    home=None,
    sleep=clock.sleep,
):
    """Silently bring an existing task to the current form.

    The task's own run may do this: Windows lets it go on to its end. Only what we set is looked
    at, so something a person added, such as a second trigger, stays until we change the task.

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
        sleep: time.sleep-compatible; injected in tests.

    Returns:
        "refreshed" | "unchanged" | "absent" | "no-windows" | "failed". A task that somebody
        disabled is left alone and counts as "absent". With "no-windows" a task may still be
        there (see `Look`).

    Raises:
        SetupError: EMB-62 with ``strict`` when the task couldn't be read or changed.
        ValueError: When ``time`` isn't a 24-hour time.
    """
    env = os.environ if env is None else env
    # With a schedule there, turning it on again would change nothing.
    again = f"embeddington settings set updates.time {time}" if time else "embeddington update"
    fix = _run_again(again)
    try:
        with _in_time(fix, again):
            whose, answer = _read(run, env, sleep, timeout=CHANGE_SECONDS)
        if answer.kind == "no-windows":
            return "no-windows"
        if answer.data == _MISSING:
            return "absent"
        if answer.kind != "ok":
            raise _error(answer, fix, again)
        if _off(answer.data):
            return "absent"
        keep = time or _time(_values(answer.data)) or cron.DEFAULT_TIME
        xml = _xml_for(whose, repo_root, time=keep, which=which, env=env, home=home)
        if _same(xml, answer.data):
            return "unchanged"
        _register(run, whose, xml, sleep, fix, again)
    except SetupError:
        if strict:
            raise
        return "failed"
    return "refreshed"
