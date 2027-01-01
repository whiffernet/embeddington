#!/usr/bin/env python3
"""Measure how Windows' Task Scheduler starts a WSL2 distribution. For CI only.

A probe, run before the feature is written: it answers what Microsoft's documentation leaves
open and prints each answer as a ``FACT`` line. It fails only when it can't measure. It makes a
distribution, scheduled tasks and a Windows user and turns the clock, so it runs on a throwaway
GitHub-hosted machine and nowhere else. Standard library only.
"""

import base64
import os
import secrets
import subprocess
import sys
import time
from datetime import datetime, timedelta
from xml.sax.saxutils import escape

DISTRO = "Ubuntu-24.04"
USER = "tester"
POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
SCHTASKS = "/mnt/c/Windows/System32/schtasks.exe"
WSL = r"C:\Windows\System32\wsl.exe"
CONHOST = r"C:\Windows\System32\conhost.exe"
# The scheduler's own interface: faster than the cmdlets, and its error codes aren't translated.
COM = "$s=New-Object -ComObject Schedule.Service;$s.Connect();$f=$s.GetFolder('\\');"
CAUGHT = (
    "}catch{$e=$_.Exception.GetBaseException();'failed {0:X8} {1}' -f $e.HResult,$e.Message;exit 9}"
)
INTERACTIVE, S4U = 3, 2
PUBLIC = r"C:\Users\Public"


def fact(name, value):
    """Print one answer, on one line."""
    print(f"FACT {name}: {' | '.join(str(value).split(chr(10)))[:900]}", flush=True)


def run(argv, *, timeout=300):
    """Run a command; return (exit code, output), with a timeout as code 124."""
    # The runner's PowerShell 7 hands its module folder on, which Windows PowerShell can't use.
    env = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
    try:
        res = subprocess.run(argv, capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    except OSError as err:
        return 127, str(err)
    text = (res.stdout + res.stderr).replace(b"\0", b"").decode("utf-8", "replace")
    return res.returncode, text.replace("\r", "").strip()


def encoded(script):
    """A PowerShell script as ``-EncodedCommand`` takes it."""
    quiet = "$ProgressPreference='SilentlyContinue';" + script
    return base64.b64encode(quiet.encode("utf-16-le")).decode()


def windows(script, **kw):
    """Run PowerShell on the Windows side."""
    return run(["powershell.exe", "-NoProfile", "-EncodedCommand", encoded(script)], **kw)


def inside(*argv, user=USER):
    """Run a command in the distribution."""
    return run(["wsl.exe", "-d", DISTRO, "-u", user, "--exec", *argv])


def from_inside(script):
    """Run PowerShell the way the installer would have to: from inside the distribution."""
    return inside(POWERSHELL, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded(script))


def task_xml(command, arguments, *, when, logon="InteractiveToken"):
    """A daily task like the one the installer would make."""
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
<Triggers><CalendarTrigger><StartBoundary>{when:%Y-%m-%dT%H:%M:00}</StartBoundary>
<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger></Triggers>
<Principals><Principal id="Author"><LogonType>{logon}</LogonType>
<RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
<Settings><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
<StartWhenAvailable>true</StartWhenAvailable>
<ExecutionTimeLimit>PT12H</ExecutionTimeLimit></Settings>
<Actions Context="Author"><Exec><Command>{escape(command)}</Command>
<Arguments>{escape(arguments)}</Arguments></Exec></Actions></Task>"""


def put(name, xml, logon=INTERACTIVE):
    """A script that registers a task."""
    return (
        f"$ErrorActionPreference='Stop';try{{{COM}"
        f"$f.RegisterTask('{name}',@'\n{xml}\n'@,6,$null,$null,{logon})|Out-Null;'registered'"
        f"{CAUGHT}"
    )


def state(name):
    """What Task Scheduler says about a task."""
    return windows(
        f"try{{{COM}$t=$f.GetTask('{name}');"
        f'"state=$($t.State) result=$($t.LastTaskResult) last=$($t.LastRunTime)"{CAUGHT}'
    )[1]


def write(path, text):
    """Put a file into the distribution."""
    data = base64.b64encode(text.encode()).decode()
    inside("bash", "-c", f"echo {data} | base64 -d > '{path}'")


def make_distro():
    """Install the distribution with an ordinary user, as people have it."""
    run(["wsl.exe", "--install", DISTRO, "--no-launch"], timeout=1200)
    code, said = inside("sh", "-c", f"useradd -m -s /bin/bash {USER} && id {USER}", user="root")
    fact("user", f"{code} {said}")
    if code:
        sys.exit("The distribution can't be used, so nothing can be measured.")
    inside("sh", "-c", f"printf '\\n[user]\\ndefault={USER}\\n' >> /etc/wsl.conf", user="root")
    run(["wsl.exe", "--terminate", DISTRO])


def watch(label, launcher, arguments, *, wait):
    """Register a task for soon, stop WSL2, and say how the task went."""
    when = datetime.now() + timedelta(seconds=100)
    xml = task_xml(launcher, arguments, when=when)
    fact(f"{label} registered", from_inside(put(f"emb-{label}", xml)))
    run(["wsl.exe", "--shutdown"])
    time.sleep(max(0, (when - datetime.now()).total_seconds()) + wait)
    fact(f"{label} state", state(f"emb-{label}"))


def odd_path():
    """A folder name with everything in it; then the same without a console window."""
    folder = "/home/tester/a b'c %TEMP% $(Arg0) & d\u00e9"
    inside("mkdir", "-p", folder)
    quoted = "'" + folder.replace("'", "'\"'\"'") + "'"
    command = f"cd {quoted} && {{ pwd; echo $WSL_DISTRO_NAME; tty; env; }} > odd.txt 2>&1; exit 5"
    words = ["-d", DISTRO, "--exec", "/bin/sh", "-c", command]
    look = 'cd /home/tester; ls; for f in */odd.txt; do grep -v \'^PATH=\' "$f"; rm "$f"; done'
    watch("odd", WSL, subprocess.list2cmdline(words), wait=20)
    fact("odd wrote", inside("bash", "-c", look))
    watch("headless", CONHOST, subprocess.list2cmdline(["--headless", WSL, *words]), wait=20)
    fact("headless wrote", inside("bash", "-c", look))


def reading():
    """How fast and how clearly a task reads from inside, there and not there."""
    for what, name in (("there", "emb-odd"), ("missing", "no-such")):
        started = time.monotonic()
        fact(f"read {what}", from_inside(f"try{{{COM}$f.GetTask('{name}').Xml{CAUGHT}"))
        fact(f"read {what} seconds", round(time.monotonic() - started, 1))
        started = time.monotonic()
        fact(f"schtasks {what}", inside(SCHTASKS, "/query", "/xml", "/tn", name))
        fact(f"schtasks {what} seconds", round(time.monotonic() - started, 1))
    gone = f"try{{{COM}$f.DeleteTask('emb-odd',0);'deleted'{CAUGHT}"
    fact("delete", from_inside(gone))
    fact("delete again", from_inside(gone))


def renews_itself():
    """A task whose own run registers it anew: does that run go on to its end?"""
    when = datetime.now() + timedelta(hours=3)
    script = encoded(put("emb-renew", task_xml(WSL, "--version", when=when)))
    write(
        "/home/tester/renew.sh",
        f"cd; {POWERSHELL} -NoProfile -EncodedCommand {script} > renew.txt 2>&1\n"
        "sleep 20; echo went on >> renew.txt; exit 3\n",
    )
    watch("renew", WSL, f"-d {DISTRO} --exec /bin/sh /home/tester/renew.sh", wait=50)
    fact("renew wrote", inside("cat", "/home/tester/renew.txt"))


def ordinary_user():
    """Whether someone who isn't an administrator may make such tasks for themselves."""
    password = f"Aa1!{secrets.token_hex(5)}"  # longer than 14 characters, `net user` asks back
    made = (
        f"net user plain '{password}' /add | Out-Null; $LASTEXITCODE;"
        "'administrator: ' + ((net localgroup Administrators) -contains 'plain')"
    )
    fact("ordinary user", windows(made, timeout=60))
    for name, logon in (("InteractiveToken", INTERACTIVE), ("S4U", S4U)):
        when = datetime.now() + timedelta(hours=5)
        script = put(f"plain-{name}", task_xml(WSL, "--version", when=when, logon=name), logon)
        with open(rf"{PUBLIC}\t.ps1", "w", encoding="utf-8-sig") as file:
            file.write(f"whoami; {script}")
        code, said = windows(
            f"$p=ConvertTo-SecureString '{password}' -AsPlainText -Force;"
            "$c=New-Object System.Management.Automation.PSCredential('plain',$p);"
            "$r=Start-Process powershell.exe -Credential $c -WorkingDirectory C:\\ -PassThru "
            f"-RedirectStandardOutput {PUBLIC}\\{name}.txt -ArgumentList "
            f"'-NoProfile -NonInteractive -ExecutionPolicy Bypass -File {PUBLIC}\\t.ps1';"
            f"$r.WaitForExit(60000); Get-Content {PUBLIC}\\{name}.txt",
            timeout=120,
        )
        fact(f"ordinary user {name}", f"{code} {said[-500:]}")


def missed():
    """A start that the clock jumps over, as sleep does: is it made up for?"""
    when = datetime.now() + timedelta(minutes=4)
    xml = task_xml(r"C:\Windows\System32\cmd.exe", "/c exit 5", when=when)
    fact("missed registered", windows(put("emb-missed", xml)))
    fact("clock", windows("Set-Date (Get-Date).AddMinutes(10)"))
    said = ""
    for minute in range(14):
        time.sleep(60)
        said = f"after {minute + 1} min {state('emb-missed')}"
        if "result=5" in said:
            break
    fact("missed", said)
    windows("Set-Date (Get-Date).AddMinutes(-10)")


def main():
    """Measure everything, one after the other: two at once would start WSL2 for each other."""
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or os.name != "nt":
        sys.exit("This runs on GitHub's own Windows machines only.")
    make_distro()
    ordinary_user()
    odd_path()
    reading()
    renews_itself()
    missed()


if __name__ == "__main__":
    main()
