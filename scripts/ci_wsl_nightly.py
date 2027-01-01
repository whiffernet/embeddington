#!/usr/bin/env python3
"""Measure how Windows' Task Scheduler starts a WSL2 distribution. For CI only.

A probe, run before the feature is written: it answers what Microsoft's documentation leaves
open and prints each answer as a ``FACT`` line. It fails only when it can't measure. It makes a
distribution, scheduled tasks and a Windows user, so it runs on a throwaway GitHub-hosted
machine and nowhere else. Standard library only.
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
WSL = r"C:\Program Files\WSL\wsl.exe"
WSLG = r"C:\Program Files\WSL\wslg.exe"
SYSTEM_WSL = r"C:\Windows\System32\wsl.exe"


def fact(name, value):
    """Print one answer, on one line."""
    print(f"FACT {name}: {' | '.join(str(value).split(chr(10)))[:900]}", flush=True)


def run(argv, *, timeout=300, stdin=None):
    """Run a command; return (exit code, output), with a timeout as code 124."""
    try:
        res = subprocess.run(argv, input=stdin, capture_output=True, timeout=timeout)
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


def inside(*argv, user=USER, **kw):
    """Run a command in the distribution."""
    return run(["wsl.exe", "-d", DISTRO, "-u", user, "--exec", *argv], **kw)


def from_inside(script, **kw):
    """Run PowerShell the way the installer would have to: from inside the distribution."""
    return inside(POWERSHELL, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded(script))


def task_xml(command, arguments, *, logon, when):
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


def register(name, xml, ask=from_inside):
    """Register a task; return (exit code, output)."""
    return ask(
        "$ErrorActionPreference='Stop';"
        f"Register-ScheduledTask -TaskName '{name}' -Force -Xml @'\n{xml}\n'@ | Out-Null"
    )


def state(name):
    """What Task Scheduler says about a task."""
    return windows(
        f"$i=Get-ScheduledTaskInfo -TaskName '{name}';"
        f"$t=Get-ScheduledTask -TaskName '{name}';"
        '"$($t.State) result=$($i.LastTaskResult) last=$($i.LastRunTime) next=$($i.NextRunTime)"'
    )[1]


def make_distro():
    """Install the distribution with an ordinary user, as people have it."""
    code, said = run(["wsl.exe", "--install", DISTRO, "--no-launch"], timeout=1200)
    fact("install", f"{code} {said[-300:]}")
    code, said = inside("sh", "-c", f"useradd -m -s /bin/bash {USER} && id {USER}", user="root")
    fact("user", f"{code} {said}")
    if code:
        sys.exit("The distribution can't be used, so nothing can be measured.")
    inside("sh", "-c", f"printf '\\n[user]\\ndefault={USER}\\n' >> /etc/wsl.conf", user="root")
    run(["wsl.exe", "--terminate", DISTRO])


def look_around():
    """Who we are, on both sides."""
    fact("whoami", windows("whoami; whoami /groups | findstr /i 'S-1-5-32-544 S-1-5-4'")[1])
    fact("session", windows("(Get-Process -Id $PID).SessionId; query user")[1])
    fact("versions", run(["wsl.exe", "--version"])[1])
    fact("launchers", {p: os.path.exists(p) for p in (WSL, WSLG, SYSTEM_WSL)})
    fact("list", run(["wsl.exe", "--list", "--verbose"])[1])
    fact("pid 1", inside("ps", "-p", "1", "-o", "comm=")[1])
    fact("wsl.conf", inside("cat", "/etc/wsl.conf")[1])
    fact("names", inside("bash", "-lc", "echo $WSL_DISTRO_NAME; uname -r; ls -l /run/WSL")[1])
    started = time.monotonic()
    fact("inside asks Windows", from_inside("whoami; [Console]::OutputEncoding.WebName"))
    fact("seconds for that", round(time.monotonic() - started, 1))
    fact(
        "schtasks from inside",
        inside("/mnt/c/Windows/System32/schtasks.exe", "/query", "/tn", "no-such"),
    )
    fact("clean environment", inside("env", "-i", POWERSHELL, "-NoProfile", "-Command", "whoami"))
    fact("timezones", (inside("date", "+%Z %z %H:%M")[1], windows("Get-Date -f 'zzz HH:mm'")[1]))


def scheduled(label, launcher, logon):
    """With WSL2 shut down, does a task start it at its time and run a command to the end?"""
    name, mark = f"emb-{label}", f"/home/{USER}/{label}.txt"
    script = (
        f"date >> {mark}; id -un >> {mark}; echo $PATH >> {mark}; "
        f"sleep 90; echo end >> {mark}; exit 7"
    )
    inside("sh", "-c", f"printf '%s\\n' '{script}' > /home/{USER}/{label}.sh")
    when = datetime.now() + timedelta(seconds=100)
    arguments = f"-d {DISTRO} --exec /bin/sh /home/{USER}/{label}.sh"
    code, said = register(name, task_xml(launcher, arguments, logon=logon, when=when))
    fact(f"{label} registered from inside", f"{code} {said[-400:]}")
    if code:
        code, said = register(name, task_xml(launcher, arguments, logon=logon, when=when), windows)
        fact(f"{label} registered from Windows", f"{code} {said[-400:]}")
        if code:
            return
    run(["wsl.exe", "--shutdown"])
    time.sleep(5)
    fact(f"{label} before", run(["wsl.exe", "--list", "--running"])[1])
    fact(f"{label} ready", state(name))
    time.sleep(max(0, (when - datetime.now()).total_seconds()) + 75)
    fact(f"{label} during", state(name))
    fact(f"{label} running", run(["wsl.exe", "--list", "--running"])[1])
    time.sleep(60)
    fact(f"{label} after", state(name))
    fact(f"{label} wrote", inside("cat", mark))


def missed():
    """A daily task whose first time today has passed: does it run at once?"""
    when = datetime.now() - timedelta(hours=1)
    xml = task_xml(r"C:\Windows\System32\cmd.exe", "/c exit 5", logon="InteractiveToken", when=when)
    fact("past time registered", register("emb-past", xml, windows))
    time.sleep(30)
    fact("past time", state("emb-past"))


def readback():
    """How a registered task reads, and how removing one that is missing fails."""
    fact("export", from_inside("Export-ScheduledTask -TaskName 'emb-wsl-interactive'"))
    fact("unregister", from_inside("Unregister-ScheduledTask -TaskName emb-past -Confirm:$false"))
    fact(
        "unregister missing",
        from_inside(
            "$ErrorActionPreference='Stop';"
            "Unregister-ScheduledTask -TaskName emb-past -Confirm:$false"
        ),
    )


def ordinary_user():
    """Whether someone who isn't an administrator may make such tasks for themselves."""
    password = f"Aa1!{secrets.token_hex(12)}"
    made = windows(
        f"$p=ConvertTo-SecureString '{password}' -AsPlainText -Force;"
        "New-LocalUser plain -Password $p | Out-Null;"
        "Add-LocalGroupMember Users plain -ErrorAction SilentlyContinue; 'made'"
    )
    fact("ordinary user", made)
    for logon in ("InteractiveToken", "S4U"):
        when = datetime.now() + timedelta(hours=5)
        xml = task_xml(SYSTEM_WSL, "--version", logon=logon, when=when)
        script = encoded(
            f"try {{ Register-ScheduledTask -TaskName 'plain-{logon}' -ErrorAction Stop "
            f"-Xml @'\n{xml}\n'@ | Out-Null; exit 0 }} catch "
            "{ $_.Exception.Message | Out-File C:\\Users\\Public\\said.txt -Encoding utf8; exit 9 }"
        )
        # The task is too long for CreateProcessWithLogonW's 1,024 characters, so it is a file.
        code, said = windows(
            f"Set-Content C:\\Users\\Public\\t.ps1 -Value ([Text.Encoding]::Unicode.GetString("
            f"[Convert]::FromBase64String('{script}')));"
            f"$p=ConvertTo-SecureString '{password}' -AsPlainText -Force;"
            "$c=New-Object PSCredential('plain',$p);"
            "$r=Start-Process powershell.exe -Credential $c -WorkingDirectory C:\\ -Wait -PassThru "
            "-ArgumentList '-NoProfile -ExecutionPolicy Bypass -File C:\\Users\\Public\\t.ps1';"
            '"exit $($r.ExitCode)"; Get-Content C:\\Users\\Public\\said.txt -EA SilentlyContinue;'
            "Remove-Item C:\\Users\\Public\\said.txt -EA SilentlyContinue"
        )
        fact(f"ordinary user {logon}", f"{code} {said[-500:]}")


def main():
    """Measure everything, one after the other: two at once would start WSL2 for each other."""
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or os.name != "nt":
        sys.exit("This runs on GitHub's own Windows machines only.")
    make_distro()
    look_around()
    scheduled("wsl-interactive", SYSTEM_WSL, "InteractiveToken")
    scheduled("wslg-interactive", WSLG, "InteractiveToken")
    scheduled("wsl-s4u", SYSTEM_WSL, "S4U")
    missed()
    readback()
    ordinary_user()


if __name__ == "__main__":
    main()
