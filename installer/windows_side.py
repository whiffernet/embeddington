"""What WSL2 asks Windows about, in one place: PowerShell, started from inside the distribution.

Windows translates its messages and writes them in a code page of its own. So the scripts print
only lines of ours in ASCII: an error as its number, and everything else as base64. Names and
paths go into a script as base64 too, so none of them can end the string it stands in.

Only the standard library is needed to import this, on Windows as well.
"""

import base64
import contextlib
import errno
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple

from installer.runlog import redact_urls

POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
LOOK_SECONDS = 30  # a look from anywhere: PowerShell can hang, and somebody waits for the screen
LOOK = {"timeout": LOOK_SECONDS, "own_session": True}  # what runs out ends with all it started
# How we say that `Facts.desktop_unseen` weren't looked at. `engine.personal` hides by it.
NOT_ON_A_DRIVE = "isn't on a drive of this PC"
_PAUSE_SECONDS = 2  # before a question that WSL couldn't pass on is asked again
# `status` asks several times in a row, and each time takes about a second.
REMEMBER_SECONDS = 5
_LATE_SECONDS = 60  # a whole doctor or update, which would wait anew for each of its looks

# `emb-on` says that PowerShell runs our script at all. Where a company restricts PowerShell
# (its "constrained language"), a script can't reach what ours needs. No cmdlet is used: WSL
# opened from PowerShell 7 hands on a module folder that Windows PowerShell can't use.
_BEFORE = (
    "$ProgressPreference='SilentlyContinue';$ErrorActionPreference='Stop';"
    "if($ExecutionContext.SessionState.LanguageMode -ne 'FullLanguage'){'emb-blocked';exit 9};"
    "[Console]::Out.WriteLine('emb-on');"
    "function T($b){[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b))};"
    "try{$r='';"
)
_AFTER = (
    ";[Console]::Out.WriteLine('emb-ok '+$r)"
    "}catch{$e=$_.Exception.GetBaseException();"
    "[Console]::Out.WriteLine('emb-failed {0:X8}' -f $e.HResult);exit 9}"
)
_NOTHING = "$r=''"

# Prints one fact as a line, for `_lines`.
_SAY = (
    "function Say($n,$v){[Console]::Out.WriteLine('emb-'+$n+' '+"
    "[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes([string]$v)))};"
)
# What `read_facts` reads the answer of: one line for each of `Facts`' names, several for
# `desktop_dirs` and `desktop_unseen`, none for what isn't there.
# The user's and the machine's Path are read from the registry, so they are newer than the
# process's own. Only folders on a drive of this PC count: a network folder, under a drive letter
# too, can hang for longer than a look may take. Asking for a drive's type doesn't touch it.
# In Microsoft\WindowsApps, Claude.exe can be Claude Desktop.
FACTS_SCRIPT = (
    _SAY
    + r"""
function Folder($n,$k){$v=[Environment]::GetEnvironmentVariable($n);
if(!$v){$v=[Environment]::GetFolderPath($k)};$v};
function Near($d){if($d -notmatch '^[a-z]:(\\|$)'){return $false};
try{[IO.DriveInfo]::new($d.Substring(0,2)+'\').DriveType -eq 'Fixed'}catch{$false}};
function Program($n){foreach($d in $path){$d=$d.Trim().Trim('"').TrimEnd('\');
if($d -like '*\Microsoft\WindowsApps' -or !(Near $d)){continue};
$f=$d+'\'+$n;if([IO.File]::Exists($f)){return $f}}};
$user=Folder 'USERPROFILE' 'UserProfile';Say 'profile' $user;
$roaming=Folder 'APPDATA' 'ApplicationData';Say 'roaming' $roaming;
$local=Folder 'LOCALAPPDATA' 'LocalApplicationData';Say 'local' $local;
$path=@($user+'\.local\bin');
foreach($w in 'User','Machine','Process'){
$path+=([string][Environment]::GetEnvironmentVariable('Path',$w)).Split(';')};
$c=Program 'claude.exe';
if($c){Say 'claude' $c}else{$c=Program 'claude.cmd';if($c){Say 'claude_script' $c}};
$c=[Environment]::GetEnvironmentVariable('CLAUDE_CONFIG_DIR');if($c){Say 'claude_config' $c};
$dirs=@();$c=$roaming+'\Claude';$p=$local+'\Packages';
if(!(Near $c)){Say 'desktop_unseen' $c}else{$dirs+=$c};
if(!(Near $p)){Say 'desktop_unseen' $p}elseif([IO.Directory]::Exists($p)){
foreach($d in [IO.Directory]::GetDirectories($p,'Claude_*')){
$dirs+=$d+'\LocalCache\Roaming\Claude'}};
foreach($d in $dirs){if([IO.Directory]::Exists($d)){Say 'desktop_dirs' $d}}
""".strip()
)
# A script of its own, because every disk check waits for it: it touches no folder, so nothing in
# it can wait for a server. C: counts when the drive of this system's disk isn't known.
_DRIVE = (
    _SAY
    + r"""
$drive='C:';try{
$all=[Microsoft.Win32.Registry]::CurrentUser.OpenSubKey(
'Software\Microsoft\Windows\CurrentVersion\Lxss');
if($all){foreach($i in $all.GetSubKeyNames()){$k=$all.OpenSubKey($i);
if($k -and $k.GetValue('DistributionName') -eq (T '<distro>') -and
[string]$k.GetValue('BasePath') -match '^(\\\\\?\\)?([a-z]:)'){$drive=$Matches[2]}}}}catch{};
Say 'drive_free' ([IO.DriveInfo]::new($drive+'\').AvailableFreeSpace)
""".strip()
)


class Place(NamedTuple):
    """This Linux system, as Windows tells it from others.

    Attributes:
        distro: The WSL distribution's name.
        user: The Linux user's name.
    """

    distro: str
    user: str


@dataclass(frozen=True)
class Answer:
    """What one script came to.

    Attributes:
        kind: "ok", "failed" (``data`` is the HRESULT), "unknown" or "no-windows"; "fault" only
            between `ask_once` and `ask`.
        data: What the script handed back in ``$r``, else the lines it printed, each without
            its ``emb-``.
        rc: PowerShell's exit code, when there was one.
        said: What PowerShell printed, when none of it was ours.
    """

    kind: str
    data: str = ""
    rc: int | None = None
    said: str = ""


@dataclass(frozen=True)
class Facts:
    r"""What an install wants to know about the Windows around it. Every path is Windows' own.

    Claude Code on a removable or a network drive isn't looked for, so it reads as if it weren't
    there. Claude Desktop's folders there are named in ``desktop_unseen``.

    Attributes:
        profile: The user's folder, such as ``C:\Users\José O'Neil``.
        roaming: ``%APPDATA%``.
        local: ``%LOCALAPPDATA%``.
        claude: The full path of Claude Code's claude.exe.
        claude_script: That of its claude.cmd (npm), when there is no claude.exe.
        claude_config: CLAUDE_CONFIG_DIR in Windows.
        desktop_dirs: Claude Desktop's folders that exist, ``%APPDATA%\Claude`` first.
        desktop_unseen: The folders that weren't looked into, because they aren't on a fixed
            drive of this PC. Only without any is an empty ``desktop_dirs`` "not installed".
    """

    profile: str
    roaming: str
    local: str
    claude: str | None
    claude_script: str | None
    claude_config: str | None
    desktop_dirs: tuple[str, ...]
    desktop_unseen: tuple[str, ...] = ()


@dataclass(frozen=True)
class Seen:
    """What a look at Windows came to.

    Attributes:
        state: One of these:

            - "there": Windows answered. Only then are ``facts`` and ``place`` set.
            - "unknown": there was no usable answer. Never take it for "nothing is there".
            - "no-windows": Windows programs can't be started from here.
            - "not-wsl2": there is no Windows around this system.
        facts: The `Facts`.
        place: This system's `Place`.
    """

    state: str
    facts: Facts | None
    place: Place | None


_UNKNOWN = ("unknown", None, None)
_NO_NAME = Answer("unknown", said="the distribution's or the user's name couldn't be read")
# Every answer by what was asked and with what, and under _LATE the last time that Windows didn't
# answer, with the error and the limit that ran out.
_LATE = "late"
_memory: dict = {}
# Held while `look` or `drive_free` asks. Who comes meanwhile waits, and then takes what was
# remembered. One thread can take it twice, so that a look from inside a look doesn't wait for
# itself.
_asking = threading.RLock()
# The places Windows has answered in this process. Where it did, PowerShell isn't blocked, so a
# later failure is only a fault.
_answered: set = set()


def forget() -> None:
    """Forget every look, and that Windows didn't answer, so that the next look asks it.

    One that is still going on keeps the old dict, so it is forgotten too. It keeps the old lock
    as well, so the next look doesn't wait for it.
    """
    global _memory, _asking
    _memory, _asking = {}, threading.RLock()


def keep(memory: dict, key, seconds: float, *what) -> None:
    """Remember ``what`` under ``key`` for a while, and let go of what is over.

    Otherwise the app, open for days, would keep every `run` it ever had.

    Args:
        memory: The dict to keep it in, as ``(until, *what)``.
        key: What to find it by.
        seconds: How long it counts.
        *what: What to remember.
    """
    now = time.monotonic()
    for old in [old for old, (until, *_) in list(memory.items()) if until <= now]:
        memory.pop(old, None)
    memory[key] = (now + seconds, *what)


def _seconds(limit):
    """How long a question with this limit may take."""
    seconds = limit.get("timeout")
    return float("inf") if seconds is None else seconds


def silence(**limit) -> subprocess.TimeoutExpired | None:
    """What a question ended in that Windows was given as long as this for, a moment ago.

    A question that may take longer is worth asking: Windows can be slow, above all when it has
    just started.

    Args:
        **limit: The time limit of the question to come, as ``run`` takes it.

    Returns:
        The error, or None when nothing speaks against asking.
    """
    until, *late = _memory.get(_LATE, (0,))
    counts = late and time.monotonic() < until and _seconds(limit) <= late[1]
    return late[0] if counts else None


def dont_wait_again(**limit) -> None:
    """Do nothing, unless there is a `silence` that counts for this limit.

    Args:
        **limit: The time limit of the question to come, as ``run`` takes it.

    Raises:
        subprocess.TimeoutExpired: What the earlier question ended in.
    """
    late = silence(**limit)
    if late:
        raise late.with_traceback(None)


@contextlib.contextmanager
def _noting_silence(limit):
    """Remember a timeout and the limit that ran out, for `dont_wait_again`."""
    memory = _memory
    try:
        yield
    except subprocess.TimeoutExpired as err:
        until, *late = memory.get(_LATE, (0,))
        # A look in another thread can run out after a longer question did.
        longer = late[1] if late and time.monotonic() < until else 0
        keep(memory, _LATE, _LATE_SECONDS, err, max(longer, _seconds(limit)))
        raise


def _never_starts(err):
    """Whether an OSError says that the program isn't there or can't be run at all."""
    return err.errno in (errno.ENOENT, errno.EACCES, errno.EPERM, errno.ENOEXEC)


def place(run, env, **limit) -> tuple[Place | None, Answer | None]:
    """The distribution and the Linux user that this is.

    Args:
        run: runner.run-compatible callable.
        env: Environment mapping the distribution is read from.
        **limit: The time limit, as ``run`` takes it.

    Returns:
        ``(place, None)``, or ``(None, answer)`` when one isn't known: "no-windows" where
        `wslpath` or PowerShell isn't there at all, as in a container, else "unknown".

    Raises:
        subprocess.TimeoutExpired: The limit is over.
    """
    import pwd  # Windows has none, and the tests there import this module

    distro = env.get("WSL_DISTRO_NAME")
    if not distro:  # cron doesn't hand it on
        try:
            with _noting_silence(limit):
                res = run(["wslpath", "-w", "/"], **limit)
        except OSError as err:
            if _never_starts(err):
                return None, Answer("no-windows", said=f"wslpath: {err.strerror}")
            return None, _without_a_name(run, **limit)
        if res.rc == 127:
            return None, Answer("no-windows", rc=127, said=res.err)
        found = re.match(r"\\\\(?:wsl\.localhost|wsl\$)\\([^\\]+)", res.out.strip(), re.IGNORECASE)
        if res.rc != 0 or not found:
            return None, _without_a_name(run, **limit)
        distro = found.group(1)
    try:
        return Place(distro, pwd.getpwuid(os.getuid()).pw_name), None
    except KeyError:
        return None, _without_a_name(run, **limit)


def _without_a_name(run, **limit):
    """What is known without a name: at least whether PowerShell can be started."""
    answer = ask_once(run, _NOTHING, who=None, **limit)
    return answer if answer.kind == "no-windows" else _NO_NAME


def to_base64(text, encoding="utf-8"):
    """``text`` as base64, the form in which it can stand in a script.

    Args:
        text: Any text.
        encoding: How it is written as bytes.

    Returns:
        ASCII text.
    """
    return base64.b64encode(text.encode(encoding)).decode()


def ask_once(run, body, *, who, **limit) -> Answer:
    """Run one script in PowerShell.

    Args:
        run: runner.run-compatible callable.
        body: The PowerShell statements between our frame's lines, without a `;` at the end.
            They hand something back in ``$r``, or in lines like ``emb-name base64``. ``T``
            there decodes a base64 text. No cmdlets.
        who: The `Place` it is for, or None.
        **limit: The time limit, as ``run`` takes it.

    Returns:
        An `Answer`. "fault" means that it failed before our script began.

    Raises:
        subprocess.TimeoutExpired: The limit is over.
    """
    argv = [POWERSHELL, "-NoProfile", "-NonInteractive", "-EncodedCommand"]
    script = to_base64(_BEFORE + body + _AFTER, "utf-16-le")
    memory = _memory
    try:
        with _noting_silence(limit):
            res = run([*argv, script], stdin_devnull=True, errors="replace", **limit)
    except OSError as err:  # with interop off, Linux can't start a Windows program at all
        kind = "no-windows" if _never_starts(err) else "unknown"
        return Answer(kind, said=err.strerror or "")
    memory.pop(_LATE, None)
    began = re.search(r"^emb-on\s*$", res.out, re.MULTILINE)
    if began:
        _answered.add(who)
    ended = re.search(r"^emb-(ok|failed) ?(\S*)\s*$", res.out, re.MULTILINE)
    if ended:
        lines = re.findall(r"^emb-(?!ok |failed )(\w+ \S*)\s*$", res.out, re.MULTILINE)
        return Answer(ended[1], ended[2] or "\n".join(lines), res.rc)
    # Redact first, then cut, so a cut can't leave a credential the scrub no longer sees.
    said = redact_urls(res.err or res.out or "").strip()[-200:]
    if res.rc in (126, 127) or re.search(r"^emb-blocked\s*$", res.out, re.MULTILINE):
        kind = "no-windows"
    else:
        kind = "fault" if res.rc > 0 and not began else "unknown"
    return Answer(kind, rc=res.rc, said=said)


def ask(run, body, *, who: Place, sleep, **limit) -> Answer:
    """Run one script in PowerShell, and once more after a fault.

    A fault can be a moment's trouble in WSL, or a company that blocks PowerShell. The second
    fails the same way each time, and Windows has never answered there.

    Args:
        run: runner.run-compatible callable.
        body: As `ask_once` takes it.
        who: The `Place` it is for.
        sleep: time.sleep-compatible.
        **limit: The time limit of each try, as ``run`` takes it.

    Returns:
        An `Answer`, never a "fault".

    Raises:
        subprocess.TimeoutExpired: The limit is over.
    """
    answer = ask_once(run, body, who=who, **limit)
    if answer.kind != "fault":
        return answer
    sleep(_PAUSE_SECONDS)
    again = ask_once(run, body, who=who, **limit)
    if again.kind != "fault":
        return again
    blocked = again.rc == answer.rc and who not in _answered
    return replace(again, kind="no-windows" if blocked else "unknown")


def drive_script(distro: str) -> str:
    """The script that `read_drive` reads the answer of.

    Args:
        distro: The WSL distribution whose drive is looked at.

    Returns:
        A ``body`` for `ask`.
    """
    return _DRIVE.replace("<distro>", to_base64(distro))


def _lines(data):
    """What a script said with ``Say``, as lists of texts by name. Raises ValueError."""
    found: dict[str, list[str]] = {}
    for line in data.splitlines():
        name, _, value = line.partition(" ")
        found.setdefault(name, []).append(base64.b64decode(value, validate=True).decode("utf-8"))
    return found


def read_drive(data: str) -> int:
    """The free bytes in an "ok" `Answer` to `drive_script`.

    Args:
        data: The answer's ``data``.

    Returns:
        The number.

    Raises:
        ValueError: There is none.
    """
    return int(_lines(data).get("drive_free", [""])[0])


def read_facts(data: str) -> Facts:
    """The `Facts` in an "ok" `Answer` to `FACTS_SCRIPT`.

    Args:
        data: The answer's ``data``.

    Returns:
        The facts.

    Raises:
        ValueError: It can't be read, or a folder is missing in it.
    """
    found = _lines(data)

    def one(name):
        return found.get(name, [None])[0]

    folders = {name: one(name) for name in ("profile", "roaming", "local")}
    if not all(folders.values()):
        raise ValueError("Windows didn't name its folders")
    return Facts(
        **folders,
        claude=one("claude"),
        claude_script=one("claude_script"),
        claude_config=one("claude_config"),
        desktop_dirs=tuple(found.get("desktop_dirs", ())),
        desktop_unseen=tuple(found.get("desktop_unseen", ())),
    )


def look(run, *, platform, env=None, sleep=time.sleep) -> Seen:
    """Look at the Windows around this system. Never raises.

    The answer is remembered for 5 seconds. That there was none in time is remembered for 60,
    together with `windows_task`, so looks wait for it once. What may take longer still asks.
    Looks at the same moment share one: the others wait for it, then take what it came to.
    `drive_free` is part of all that, with an answer of its own.

    Args:
        run: runner.run-compatible callable.
        platform: What `context.this_platform` says.
        env: Environment mapping the distribution is read from (default: os.environ).
        sleep: time.sleep-compatible; injected in tests.

    Returns:
        A `Seen`.
    """
    if platform != "wsl2":
        return Seen("not-wsl2", None, None)
    return Seen(*_known(run, env, sleep, lambda _distro: FACTS_SCRIPT, read_facts))


def drive_free(run, *, platform, env=None, sleep=time.sleep) -> int | None:
    """The bytes free on the Windows drive that holds this system's disk. Never raises.

    Remembered and shared like `look`'s answer.

    Args:
        run: runner.run-compatible callable.
        platform: What `context.this_platform` says.
        env: Environment mapping the distribution is read from (default: os.environ).
        sleep: time.sleep-compatible; injected in tests.

    Returns:
        The number, for C: when that drive isn't known; None when it can't be read, and off WSL2.
    """
    if platform != "wsl2":
        return None
    return _known(run, env, sleep, drive_script, read_drive)[1]


def _known(run, env, sleep, script, read):
    """What `_asked` gives, or gave a moment ago. ``read`` tells the questions apart."""
    env = os.environ if env is None else env
    key = (read, run, env.get("WSL_DISTRO_NAME"))
    known = _remembered(key)
    if known:
        return known
    with _asking:
        known = _remembered(key)
        if known:
            return known
        memory = _memory
        try:
            found = _asked(run, env, sleep, script, read)
        except subprocess.TimeoutExpired:
            return _UNKNOWN
        keep(memory, key, REMEMBER_SECONDS, *found)
        return found


def _remembered(key):
    """What needn't be asked for: an answer, or that there was none in time; else None."""
    until, *known = _memory.get(key, (0,))
    if known and time.monotonic() < until:
        return known
    return _UNKNOWN if silence(**LOOK) else None


def _asked(run, env, sleep, script, read):
    """One question to Windows, as (`Seen`'s state, what was read, whose system this is).

    ``script`` makes its script from the distribution's name, and ``read`` reads the answer.
    Raises only TimeoutExpired.
    """
    try:
        who, answer = place(run, env, **LOOK)
        if who:
            answer = ask(run, script(who.distro), who=who, sleep=sleep, **LOOK)
        if answer.kind == "ok":
            return "there", read(answer.data), who
    except ValueError:  # a name that isn't UTF-8, or an answer that can't be read
        return _UNKNOWN
    return ("no-windows", None, None) if answer.kind == "no-windows" else _UNKNOWN


def to_linux(run, windows_path) -> Path | None:
    """Where Linux finds a file or folder of Windows.

    Args:
        run: runner.run-compatible callable.
        windows_path: A full Windows path.

    Returns:
        The path, or None when `wslpath` doesn't know one, or when Windows gave no answer a
        moment ago (`silence`): then it isn't asked.
    """
    try:
        dont_wait_again(**LOOK)
        with _noting_silence(LOOK):
            res = run(["wslpath", "-u", windows_path], **LOOK)
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = res.out.removesuffix("\n")
    return Path(found) if res.rc == 0 and found.startswith("/") else None


class DriveBytes(int):
    """Bytes free on the Windows drive, where that is less than Linux sees.

    A number like any other. Its type says whose it is, also once it has been through code that
    knows nothing about Windows, such as the error of an add that is refused.
    """


def on_drive(free) -> str:
    """The words that belong after "2 GB free", so that nobody makes room in the wrong place.

    Args:
        free: The free bytes, from a `disk_usage` callable or from `shutil.disk_usage`.

    Returns:
        " on the Windows drive" when it is that drive's number, else "".
    """
    return " on the Windows drive" if isinstance(free, DriveBytes) else ""


def disk_usage(run, *, platform, env=None):
    """A `shutil.disk_usage` that knows about Windows' drive.

    A Linux system in WSL2 sees its virtual disk, which can look far bigger than what is free on
    the drive that holds it.

    Args:
        run: runner.run-compatible callable.
        platform: What `context.this_platform` says.
        env: Environment mapping the distribution is read from (default: os.environ).

    Returns:
        A callable like `shutil.disk_usage`. In WSL2 its ``free`` is a `DriveBytes` when less is
        free on the drive; when the drive can't be read, it is what Linux says. Windows is asked
        when it is called.
    """

    def usage(path):
        here = shutil.disk_usage(path)
        free = drive_free(run, platform=platform, env=env)
        if free is None or free >= here.free:
            return here
        return here._replace(free=DriveBytes(free))

    return usage


def is_windows_program(path) -> bool:
    """Whether a program that Linux found is one of Windows'.

    Args:
        path: Its full path in Linux.

    Returns:
        True when it is on a Windows drive, under ``/mnt/<letter>/``.
    """
    return re.match(r"/mnt/[A-Za-z]/", str(path)) is not None
