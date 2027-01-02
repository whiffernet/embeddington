"""The nightly update in WSL2 as a task in Windows' Task Scheduler, in one place.

WSL2 shuts down when nobody uses it, and cron with it. Windows' Task Scheduler starts WSL2 for
the update. It is asked through PowerShell, from inside the distribution (`windows_side`).
"""

import base64
import binascii
import contextlib
import os
import re
import shlex
import subprocess
import time as clock
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

from installer import cron, windows_side
from installer.errors import Evidence, SetupError
from installer.launchd import TURN_ON
from installer.runner import TimeoutExpired
from installer.windows_side import (  # noqa: F401 (some are for who looks for them here)
    _PAUSE_SECONDS,
    LOOK,
    LOOK_SECONDS,
    POWERSHELL,
    REMEMBER_SECONDS,
    Answer,
    _answered,
    to_base64,
)

WHERE = "Windows' Task Scheduler"
# What a change asks and does has a limit, since a nightly run has nobody who could end it.
CHANGE_SECONDS = 120
_WSL = r"C:\Windows\System32\wsl.exe"
_CONHOST = r"C:\Windows\System32\conhost.exe"  # without it a console window pops up
_MISSING, _REFUSED = "80070002", "80070005"
_CREATE_OR_UPDATE, _INTERACTIVE_TOKEN = 6, 3
UNCHANGED = "so the nightly task wasn't changed."
_TURN_OFF = "embeddington settings set updates.enabled off"

# The script's part that reaches Task Scheduler; `windows_side` puts its frame around it.
_SCRIPT = (
    "$n='embeddington update - '+[Environment]::UserName+' - '+(T '{name}');"
    "$s=[Activator]::CreateInstance([Type]::GetTypeFromProgID('Schedule.Service'));"
    "$s.Connect();$f=$s.GetFolder('\\');{action}"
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


_seen: dict = {}


def forget():
    """Forget every look, so that the next one asks Windows.

    One that is still going on keeps the old dict, so it is forgotten too.
    """
    _forget_looks()
    windows_side.forget()


def _forget_looks():
    """Forget what was seen of the task, but not that Windows didn't answer."""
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


def _name(whose):
    """The part of the task's name that comes from Linux; the script puts the rest before it.

    A `\\` would make a folder, and Windows refuses the other signs.
    """
    return re.sub(r'[\\/:*?"<>|%]', lambda sign: f"%{ord(sign[0]):02X}", " - ".join(whose))


def script(whose, action):
    """What `windows_side.ask` takes to do something with our task.

    Args:
        whose: The `windows_side.Place` the task is for.
        action: `_GET`, or another of this module's actions.

    Returns:
        The script's ``body``.
    """
    return _SCRIPT.format(name=to_base64(_name(whose)), action=action)


def ending(run, *, env=None):
    """The end of our task's name: this distribution and Linux user. Never raises.

    Args:
        run: runner.run-compatible callable.
        env: Environment mapping the distribution is read from (default: os.environ).

    Returns:
        What a person looks for in Task Scheduler, or "" when it isn't known.
    """
    try:
        whose, _ = windows_side.place(run, os.environ if env is None else env, **LOOK)
    except TimeoutExpired:
        return ""
    return _name(whose) if whose else ""


def _ask(run, whose, action, sleep, **limit):
    """Run one of our scripts. Raises only TimeoutExpired."""
    body = script(whose, action)
    return windows_side.ask(run, body, who=whose, sleep=sleep, **limit)


def _read(run, env, sleep, **limit):
    """Whose task it is, and its XML as an "ok" `Answer`; both are remembered for a moment.

    Raises TimeoutExpired, at once when Windows was given as long a moment ago and didn't answer.
    """
    seen, key = _seen, (run, env.get("WSL_DISTRO_NAME"))
    until, *known = seen.get(key, (0,))
    if known and clock.monotonic() < until:
        return known
    windows_side.dont_wait_again(**limit)
    whose, answer = windows_side.place(run, env, **limit)
    if whose:
        answer = _ask(run, whose, _GET, sleep, **limit)
    if answer.kind == "ok":
        try:
            xml = base64.b64decode(answer.data, validate=True).decode("utf-8")
            answer = Answer("ok", xml, answer.rc)
        except (binascii.Error, UnicodeDecodeError):
            answer = Answer("unknown", rc=answer.rc, said="an answer that can't be read")
    windows_side.keep(seen, key, REMEMBER_SECONDS, whose, answer)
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

    The answer is remembered for 5 seconds, or until the task is changed from here. That
    there was none in time is remembered for longer, see `windows_side.look`.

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

    try:
        _, answer = _read(run, os.environ if env is None else env, sleep, **LOOK)
    except TimeoutExpired as err:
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
        _, answer = _read(run, os.environ if env is None else env, sleep, **LOOK)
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
    """`windows_side.place` for a change. Raises EMB-62 when that isn't known."""
    with _in_time(fix, again):
        whose, answer = windows_side.place(run, env, timeout=CHANGE_SECONDS)
    if answer and answer.kind != "no-windows":
        raise _error(answer, fix, again)
    return whose, answer


def _change(run, whose, action, sleep, fix, again):
    """Run a script that changes the task, and forget what was seen before. Raises EMB-62."""
    try:
        with _in_time(fix, again, "so it isn't known whether the nightly task changed."):
            return _ask(run, whose, action, sleep, timeout=CHANGE_SECONDS)
    finally:
        _forget_looks()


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
    answer = _change(run, whose, _REGISTER.format(xml=to_base64(xml)), sleep, fix, again)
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
