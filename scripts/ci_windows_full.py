#!/usr/bin/env python3
"""Prove on real Windows that Claude there can use an embeddington in WSL2. For CI only.

Every other test plays Windows. This one starts on the Windows side of one of GitHub's own
machines, with a real Claude Code and a real Claude Desktop, and stops at the first thing that
isn't right. Each proof is one line, ``OK 3 of 16: <what>``, and the last line counts them.

The cheap proofs come first, with the product's own functions and no install:

1. a WSL2 distribution with an ordinary user and a container runtime, and both Claudes in
   Windows, each with an entry named ``other``;
2. which of its two possible settings files Claude Code uses, and that the installer uses the same;
3. Claude Desktop's folder behind a junction, and its file held open by another program.

Then the real thing: an install that connects both, Claude Code's own word that it reaches the
server while WSL2 is awake and after it was stopped, a real answer after a stop, a moved install,
Claude Code's settings in another folder, entries of another system, and the uninstall.

``--wanted BASE_SHA`` says whether the changes since BASE_SHA touch what this tests. It prints one
line for GitHub, ``wanted=true`` or ``wanted=false``, and runs anywhere.

It ends by deleting embeddington's data, so it runs on a throwaway machine and nowhere else. There
is no switch to override that. The part that runs in the distribution is in this file too
(``--inside STEP``), and wants a mark that only the Windows side sets. All that is printed is
public. Standard library only; inside, the product also needs its one import, ``rich``.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import ci_wsl_nightly as nightly  # noqa: E402
from ci_wsl_nightly import Wrong, expect, note  # noqa: E402

# A pull request that changes one of these gets the whole run.
NEEDS_IT = (
    ".github/workflows/windows.yml",
    "installer/claude_step.py",
    "installer/desktop.py",
    "installer/mcp_env.py",
    "installer/uninstall.py",
    "installer/windows_*.py",
    "mcp/server.py",
    "scripts/ci_windows_full.py",
    "scripts/ci_wsl_nightly.py",
)
DOES = "connects Claude on Windows and deletes embeddington's data at the end"

NAME, OTHER_NAME = "embeddington-local", "other"
# Somebody else's entry. It has to stay as it is from the first proof to the last.
OTHER = {"type": "stdio", "command": "cmd.exe", "args": ["/c", "exit"], "env": {}}
# Claude Code is started in a folder that its settings call trusted, so that it asks nothing.
WORK = Path("C:/ci-claude")
AWAY = Path("C:/ci elsewhere")  # where Claude Desktop's folder is behind a junction
ELSEWHERE = "claude elsewhere"  # the folder in CLAUDE_CONFIG_DIR, in the person's own
NEWER, OLDER = "ci-newer", "ci-older"  # entries that tell two settings files apart
# Claude Code gives a server GIVES_UP seconds. A person's PC may be slower than GitHub's, so here it
# has to be there well before: more than MOST_SECONDS is an error, more than MANY_SECONDS a note.
GIVES_UP, MOST_SECONDS, MANY_SECONDS = 30, 25, 20
SLEEPS = 3
END_SECONDS = 30  # for a server to end after its client has gone
ANSWER_SECONDS = 300  # until the databases have started and the server has noticed it

PLACE = "ci-clone"  # holds the install's folder, which moves during the test
FIRST_FOLDER, NEW_FOLDER = "my stuff", "new place"
LET_GO = "ci-let-go.txt"
# What the program that holds Claude Desktop's file lets others do meanwhile: nothing, or only read.
# With the first our write fails when it reads the file, with the second when it replaces it.
SHARES = ("None", "Read")
SERVERS = "mcp/server[.]py"  # for pgrep; the brackets keep it from finding whoever asks for it
CALLED = []  # what the product called in this step, with what came of it, for a failure

# Both programs come from the internet, where one try can fail.
CLAUDE_INSTALL = "irm https://claude.ai/install.ps1 | iex"
DESKTOP_INSTALL = (
    "winget install --id Anthropic.Claude -e --silent --accept-package-agreements "
    "--accept-source-agreements --disable-interactivity 2>&1 | Select-Object -Last 15;"
    '"winget ended with $LASTEXITCODE"'
)
# The installer of Claude Desktop opens it, and an open one could write its settings any time.
STOP_DESKTOP = """$at=Join-Path $env:LOCALAPPDATA 'AnthropicClaude\\'
for($n=0;$n -lt 15;$n++){
$p=@(Get-Process | Where-Object {$_.Path -and $_.Path.StartsWith($at,'OrdinalIgnoreCase')})
if($p.Count -eq 0){'emb-none';break}
"stopping $($p.Count) of Claude Desktop's processes"
$p | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep 2}"""
RUNNING = """$ErrorActionPreference='Stop'
Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" |
Where-Object {$_.CommandLine -like '*embeddington*'} | ForEach-Object {"emb-runs $($_.CommandLine)"}
'emb-end'"""
# Opens a file the way a program does that shares it as said, until another file appears.
HOLD = (
    "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';"
    "function T($b){[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b))};"
    "$f=[IO.File]::Open((T '<file>'),'Open','Read','<share>');[Console]::Out.WriteLine('emb-held');"
    "$n=0;while(![IO.File]::Exists((T '<flag>')) -and $n -lt 360){"
    "[Threading.Thread]::Sleep(500);$n++};$f.Close();[Console]::Out.WriteLine('emb-let-go')"
)


def wanted(changed):
    """Whether these changed files call for the whole run.

    Args:
        changed: Paths from the repository root, with forward slashes.

    Returns:
        True when one of them matches a pattern in `NEEDS_IT`.
    """
    return any(fnmatchcase(path, pattern) for path in changed for pattern in NEEDS_IT)


def _wanted_since(base):
    """Whether the run is wanted. True whenever that can't be told."""
    if not base:  # a weekly run, or one started by hand
        return True
    # Without --no-renames, a file that was moved away shows under its new name only.
    command = ["git", "diff", "--name-only", "--no-renames", f"{base}...HEAD"]
    try:
        done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    except OSError as error:
        why = str(error)
    else:
        if done.returncode == 0:
            return wanted(done.stdout.splitlines())
        why = done.stderr.strip()
    # Not on stdout: GitHub reads that.
    print(f"git diff failed, so the whole run is wanted: {why}", file=sys.stderr)
    return True


# --- Reading and judging ------------------------------------------------------------------------


def smallest(options):
    """The release with the smallest download, by what the plan says of each.

    Args:
        options: The options of the plan's question ``releases``.

    Returns:
        Its name.

    Raises:
        Wrong: No option names a size.
    """
    sizes = []
    for one in options:
        found = re.search(r"(\d+(?:\.\d+)?) (MB|GB) download", one.get("reason") or "")
        if found and one["value"] != "all":
            sizes.append((float(found[1]) * (1000 if found[2] == "GB" else 1), one["value"]))
    if not sizes:
        raise Wrong(f"the plan offers no release with a size: {options}")
    return min(sizes)[1]


def ours(root):
    """The entry an install in ``root`` has to have, written out here to check the installer's.

    Args:
        root: The install's folder in Linux, as text.

    Returns:
        The command and its arguments, as in Claude's settings.
    """
    return {
        "command": "wsl.exe",
        "args": [
            *("-d", nightly.DISTRO, "-u", nightly.USER, "--cd", "/", "--exec", "/usr/bin/env"),
            "EMBEDDINGTON_LIMITED_MODE=1",
            "EMBEDDINGTON_STARTUP_DEADLINE=5",
            f"{root}/.mcp-venv/bin/python",
            f"{root}/mcp/server.py",
        ],
    }


def _settings(file):
    """A settings file of Claude as a dict; empty when there is none."""
    try:
        found = json.loads(file.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        raise Wrong(f"{file} can't be read: {err}") from None
    if not isinstance(found, dict) or not isinstance(found.get("mcpServers", {}), dict):
        raise Wrong(f"{file} isn't a settings file of Claude")
    return found


def servers(file):
    """The servers in a settings file of Claude Code or Claude Desktop.

    Args:
        file: The file. It may not exist.

    Returns:
        ``{name: entry}``.

    Raises:
        Wrong: It can't be read.
    """
    return _settings(file).get("mcpServers", {})


def put(file, entries, **settings):
    """Write entries into a settings file, and keep everything else in it.

    Args:
        file: The file. It and its folder are made when they aren't there.
        entries: ``{name: entry}``; None for an entry takes it out.
        **settings: Other settings to write.
    """
    now = {**_settings(file), **settings}
    kept = {**now.get("mcpServers", {}), **entries}
    now["mcpServers"] = {name: entry for name, entry in kept.items() if entry is not None}
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(now, indent=2), encoding="utf-8")


def _starts(entry):
    """What an entry starts. Claude Code adds more to it, such as its type."""
    return {key: (entry or {}).get(key) for key in ("command", "args")}


def has_ours(file, root):
    """Look that our entry in a settings file is the one for an install in ``root``.

    Args:
        file: The settings file.
        root: The install's folder in Linux, as text.

    Raises:
        Wrong: It isn't, or there is none.
    """
    got = _starts(servers(file).get(NAME))
    if got != ours(root):
        raise Wrong(f"{NAME} in {file} should be {ours(root)}, and is {got}")


def connected(said):
    """Whether ``claude mcp get`` says that it reached the server.

    Args:
        said: What it printed. Its sign in front of the word may have been garbled on the way.

    Returns:
        True only for "Connected" by itself.
    """
    return bool(re.search(r"^\s*Status:\s*(?!Not\b)(?:\S+\s+)?Connected\s*$", said, re.MULTILINE))


_SLOWER = f"Claude Code gives up at {GIVES_UP}, and a person's PC may be slower than GitHub's"


def judge_connect(what, said, seconds):
    """Look that Claude Code reached the server in time.

    Args:
        what: How things were: "awake" or "after stop 1".
        said: What ``claude mcp get`` printed.
        seconds: How long it took.

    Returns:
        A line for the log.

    Raises:
        Wrong: It didn't reach it, or so late that a slower PC would miss Claude Code's limit.
    """
    if not connected(said):
        raise Wrong(f"{what}: Claude Code isn't connected after {seconds:.1f} s: {said[-2000:]}")
    line = f"{what}: connected after {seconds:.1f} s"
    if seconds > MOST_SECONDS:
        raise Wrong(f"{line}, more than {MOST_SECONDS} s. {_SLOWER}")
    if seconds > MANY_SECONDS:
        return f"NOTE {line}, more than {MANY_SECONDS} s. {_SLOWER}"
    return line


def found_in(answer, key):
    """What a search of our server found.

    Args:
        answer: The whole JSON-RPC answer to a ``tools/call``.
        key: The name of the list in it.

    Returns:
        The list, or None for an error, for a server that waits for its databases, and for
        nothing found.
    """
    result = answer.get("result") or {}
    try:
        said = json.loads(result["content"][0]["text"])
        found = None if result.get("isError") else said.get(key)
    except (KeyError, IndexError, ValueError, AttributeError):
        return None
    return found or None


def text_of(answer):
    """What Claude gets to read from an answer to a ``tools/call``, or all of it if that fails."""
    try:
        return " ".join(answer["result"]["content"][0]["text"].split())
    except (KeyError, IndexError, TypeError, AttributeError):
        return json.dumps(answer)


def answer_to(text):
    """What a person who wants all of it types at a question of the uninstall.

    Args:
        text: What the terminal shows since the last answer.

    Returns:
        "y", "delete", or None while there is no question that is known.
    """
    plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text).rstrip(" ")
    if re.search(r"\[(y/N|Y/n)\]$", plain):
        return "y"
    return "delete" if plain.endswith("Type delete to confirm:") else None


# --- The Windows side ---------------------------------------------------------------------------


def claude_exe():
    """Where Claude Code's own installer puts it."""
    return Path.home() / ".local" / "bin" / "claude.exe"


def code_file():
    """Claude Code's settings file."""
    return Path.home() / ".claude.json"


def desktop_file():
    """Claude Desktop's settings file."""
    return Path(os.environ["APPDATA"]) / "Claude" / "claude_desktop_config.json"


def _elsewhere(pc):
    """Claude Code's settings file in another folder, and the environment that names the folder."""
    folder = Path.home() / ELSEWHERE
    return folder / ".claude.json", {**pc.env, "CLAUDE_CONFIG_DIR": str(folder)}


def trust(file):
    """Say in a settings file of Claude Code what a person says at its first start."""
    yes = {"hasTrustDialogAccepted": True, "allowedTools": []}
    projects = {**_settings(file).get("projects", {})}
    projects.update({WORK.as_posix(): yes, str(PureWindowsPath(WORK)): yes})
    put(file, {}, hasCompletedOnboarding=True, projects=projects)


def claude(pc, *args, env=None):
    """Run Windows' Claude Code. Returns what it printed, and only notes a bad exit code."""
    said = pc.run([str(claude_exe()), *args], good=None, limit=120, env=env, cwd=WORK)
    if pc.code:
        note(f"claude.exe ended with exit code {pc.code}")
    return said


def _directly(pc, file, env=None):
    """Start the server of our entry without Claude, and print what it and wsl.exe say."""
    entry = servers(file)[NAME]
    try:
        with Talk([entry["command"], *entry["args"]], env or pc.env) as talk:
            talk.hello()
            note(f"started without Claude, it greets after {talk.seconds():.1f} s: {talk.said()}")
    except (Wrong, OSError) as err:
        note(f"started without Claude: {err}")


def others_stay(*files):
    """Look that somebody else's entry is as it was written.

    Args:
        *files: Settings files. Default: both of Claude's.

    Raises:
        Wrong: It isn't.
    """
    for file in files or (code_file(), desktop_file()):
        got = servers(file).get(OTHER_NAME)
        if got != OTHER:
            raise Wrong(f"{OTHER_NAME} in {file} should be {OTHER}, and is {got}")


def _same(file, before):
    if file.read_bytes() != before:
        raise Wrong(f"{file} changed without a person's yes; its servers are: {servers(file)}")


def claude_code(pc):
    """Install Claude Code in Windows, with an entry of somebody else's."""
    for _ in range(2):
        said = pc.powershell(CLAUDE_INSTALL, "install Claude Code", limit=600, good=None)
        if claude_exe().exists():
            break
        note(f"Claude Code isn't there, exit code {pc.code}: {said[-1500:]}")
    WORK.mkdir(parents=True, exist_ok=True)
    note(f"Claude Code: {pc.run([str(claude_exe()), '--version'], limit=120, cwd=WORK)}")
    trust(code_file())
    put(code_file(), {OTHER_NAME: OTHER})


def claude_desktop(pc):
    """Install Claude Desktop in Windows, with an entry of somebody else's, and close it."""
    folder = desktop_file().parent
    for _ in range(2):
        said = pc.powershell(DESKTOP_INSTALL, "install Claude Desktop", limit=900, good=None)
        note(f"PowerShell's exit code {pc.code}: {said[-1500:]}")
        for _ in range(12):  # it makes its folder when it is opened
            if folder.is_dir():
                break
            pc.pause(5)
        if folder.is_dir():
            break
    else:
        raise Wrong(f"Claude Desktop made no {folder}")
    said = pc.powershell(STOP_DESKTOP, "close Claude Desktop", good=None)
    if "emb-none" not in said.splitlines():
        raise Wrong(f"Claude Desktop can't be closed, exit code {pc.code}: {said}")
    put(desktop_file(), {OTHER_NAME: OTHER})
    nightly._free()


def which_file(pc):
    """Claude Code on Windows and the installer use the same one of two settings files."""
    home = Path.home()
    file, env = _elsewhere(pc)
    for where, newer, older, how in (
        ("here", home / ".claude" / ".config.json", code_file(), None),
        ("elsewhere", file.with_name(".config.json"), file, env),
    ):
        if newer.exists():
            raise Wrong(f"there is a {newer} already, so this proves nothing")
        for one, name in ((newer, NEWER), (older, OLDER)):
            trust(one)
            put(one, {name: OTHER})
        answers = {name: claude(pc, "mcp", "get", name, env=how) for name in (NEWER, OLDER)}
        known = [name for name, said in answers.items() if "Scope:" in said]
        note(f"{where}: with both files there, Claude Code knows {known}")
        if known != [NEWER]:
            raise Wrong(
                f"{where}: the installer takes {newer} for the file that counts, and Claude Code "
                f"on Windows knows {known}, where {NEWER} is in that file and {OLDER} in {older}. "
                f"It said: {answers}"
            )
        pc.step("connect-source", where, env=how)
        has_ours(newer, nightly.SOURCE)
        if NAME in servers(older):
            raise Wrong(f"{where}: our entry is in {older} too")
        pc.step("disconnect-source", where, env=how)
        if NAME in servers(newer):
            raise Wrong(f"{where}: our entry is still in {newer}")
        newer.unlink()
        put(older, {OLDER: None})
    others_stay()


def _move(pc, source, target):
    """Rename a folder. Something may still have it open for a moment."""
    for _ in range(10):
        try:
            return source.rename(target)
        except PermissionError as err:
            note(f"{source} can't be moved yet: {err}")
            pc.pause(3)
    raise Wrong(f"{source} can't be moved to {target}")


def _drop_link(link):
    """Delete a junction, and not what it leads to."""
    os.rmdir(link)


def junction(pc):
    """Claude Desktop's folder is a junction to another place on the drive."""
    folder, away = desktop_file().parent, AWAY / "Claude"
    AWAY.mkdir(exist_ok=True)
    _move(pc, folder, away)
    try:
        pc.run(["cmd.exe", "/c", "mklink", "/J", str(folder), str(away)], limit=60)
        others_stay(desktop_file())
        pc.step("junction")
    finally:
        if os.path.lexists(folder):
            _drop_link(folder)
        _move(pc, away, folder)
    others_stay()


def held_open(pc):
    """Another program of Windows has Claude Desktop's file open and shares it with nobody."""
    pc.step("held-open")
    others_stay()
    if NAME in servers(desktop_file()):
        raise Wrong("our entry is still in Claude Desktop's file")


def _root(moved=False):
    return f"{nightly.HOME}/{NEW_FOLDER if moved else FIRST_FOLDER}/embeddington"


def install(pc):
    """Install with a yes to both Claudes: Claude Code is connected, Desktop waits for a person."""
    before = desktop_file().read_bytes()
    pc.step("install", limit=60 * 60)
    nightly._free()
    has_ours(code_file(), _root())
    _same(desktop_file(), before)
    others_stay()


def approve(pc):
    """A person's yes in a terminal writes Claude Desktop's file, and makes the nightly task."""
    pc.step("approve", limit=900)
    has_ours(desktop_file(), _root())
    others_stay()
    note(str(pc.task()))


def connects(pc):
    """Claude Code says that it reaches the server, while WSL2 is awake and after each stop."""
    pc.step("ready", limit=900)
    lines, fault = [], None
    for number in range(SLEEPS + 1):
        what = f"after stop {number} of WSL2" if number else "with WSL2 awake"
        if number:
            pc.stop_wsl()
        began = time.monotonic()
        said = claude(pc, "mcp", "get", NAME)
        seconds = time.monotonic() - began
        note(said.replace("\n", "\n  "))
        try:
            lines.append(judge_connect(what, said, seconds))
        except Wrong as err:  # all the times are wanted, also for a fault
            lines.append(f"FAULT {err}")
            if not fault and not connected(said):
                _directly(pc, code_file())
            fault = fault or err
        note(lines[-1])
    pc.kept += lines
    if fault:
        raise fault


class Talk:
    """A bare MCP client, which starts a server as Claude does: with the words in its settings.

    Args:
        argv: The command and its arguments.
        env: The environment.
    """

    def __init__(self, argv, env):
        self.began = time.monotonic()
        self._err = tempfile.TemporaryFile()
        self._asked = 0
        self.killed = False  # whether it had to be, because it didn't end with its client
        self._lines = queue.Queue()
        self._proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._err, env=env
        )
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self._proc.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        with contextlib.suppress(OSError):
            self._proc.stdin.close()
        try:
            self._proc.wait(END_SECONDS)
        except subprocess.TimeoutExpired:
            self.killed = True
            self._proc.kill()
            self._proc.wait()
        self._err.close()

    def running(self):
        """Whether the server, or the wsl.exe in front of it, still runs."""
        return self._proc.poll() is None

    def seconds(self):
        """The time since the server was started."""
        return time.monotonic() - self.began

    def send(self, **message):
        """Send one message."""
        try:
            self._proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
            self._proc.stdin.flush()
        except OSError as err:
            raise Wrong(f"the server takes no message: {err}: {self.said()}") from None

    def ask(self, method, params, limit):
        """Send a request and return its whole answer.

        Args:
            method: The method.
            params: Its parameters.
            limit: The seconds it may take.

        Raises:
            Wrong: There was none in time, or the server ended.
        """
        self._asked += 1
        self.send(id=self._asked, method=method, params=params)
        end = time.monotonic() + limit
        while True:
            try:
                line = self._lines.get(timeout=max(0.1, end - time.monotonic()))
            except queue.Empty:
                raise Wrong(f"no answer to {method} in {limit:.0f} s: {self.said()}") from None
            if line is None:
                raise Wrong(f"the server ended before it answered {method}: {self.said()}")
            try:
                got = json.loads(line)
            except ValueError:
                note(f"not JSON from the server: {line[:300]!r}")
                continue
            if isinstance(got, dict) and got.get("id") == self._asked:
                return got

    def hello(self):
        """Greet the server as Claude does."""
        who = {"name": "ci", "version": "1"}
        start = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": who}
        self.ask("initialize", start, 120)
        self.send(method="notifications/initialized")

    def said(self):
        """The end of what it printed for people, and its exit code when it has ended."""
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._proc.wait(2)  # its output can end a moment before it does
        code = self._proc.poll()
        state = "it still runs" if code is None else f"exit code {code}"
        size = self._err.seek(0, os.SEEK_END)
        self._err.seek(max(0, size - 4000))
        return f"{state}, stderr: {nightly.decoded(self._err.read()) or '(nothing)'}"


SEARCHES = (
    ("vector_search", "results", {"query": "How do I create an incident?", "limit": 3}),
    ("kg_find_entities", "entities", {"text": "incident", "limit": 3}),
)


def tool(pc):
    """After a stop of WSL2, the server that Claude starts answers from the databases.

    The server can greet before the databases have started. So this says what a person meets who
    asks at once: when it greets, what the first question gets and when, and when there is a real
    answer. It asks every 2 s. Until the databases are there, the server looks for them at the first
    question and then at most every 20 s, and everything asked in between gets the same answer.
    """
    entry = servers(code_file())[NAME]
    pc.stop_wsl()
    with Talk([entry["command"], *entry["args"]], pc.env) as talk:
        talk.hello()
        lines = [f"after a stop of WSL2 the server greets after {talk.seconds():.1f} s"]
        note(lines[0])
        for name, key, arguments in SEARCHES:
            tries, reasons = 0, set()
            while True:
                left = min(ANSWER_SECONDS - talk.seconds(), pc.deadline - time.monotonic())
                call = {"name": name, "arguments": arguments}
                answer = talk.ask("tools/call", call, max(5, left))
                tries += 1
                found = found_in(answer, key)
                says = text_of(answer)[:1000]
                if len(lines) == 1:
                    came = "has an answer from the databases" if found else f"says: {says}"
                    lines.append(
                        f"the first question, asked at once, {name}, after {talk.seconds():.1f} s "
                        f"{came}"
                    )
                    note(lines[-1])
                    reasons.add(re.sub(r"\d+", "0", says))
                if found:
                    break
                reason = re.sub(r"\d+", "0", says)  # the seconds in it differ each time
                if reason not in reasons:
                    reasons.add(reason)
                    note(f"{name}, after {talk.seconds():.1f} s, at try {tries}, says: {says}")
                if left < 5:
                    raise Wrong(
                        f"{name} has no real answer after {talk.seconds():.0f} s and {tries} "
                        f"tries: {json.dumps(answer)[:2000]}"
                    )
                pc.pause(2)
            lines.append(
                f"{name} answers from the databases after {talk.seconds():.1f} s, at try {tries}, "
                f"with {len(found)} {key}"
            )
            note(lines[-1])
        asked = talk.seconds()
    if talk.killed:
        lines.append(
            f"NOTE the server had to be killed: it still ran {talk.seconds() - asked:.1f} s after "
            f"its client had gone"
        )
        note(lines[-1])
    pc.kept += lines


def others_unchanged(_pc):
    """Somebody else's entry is as it was in both files."""
    others_stay()


def moved(pc):
    """After a move Claude Code's entry is repaired, and Desktop's only reported."""
    before = desktop_file().read_bytes()
    pc.step("moved", limit=40 * 60)
    has_ours(code_file(), _root(moved=True))
    _same(desktop_file(), before)
    has_ours(desktop_file(), _root())
    others_stay()


def elsewhere(pc):
    """With CLAUDE_CONFIG_DIR in Windows, an update repairs the entry in that folder's file."""
    file, env = _elsewhere(pc)
    trust(file)
    put(file, {OTHER_NAME: OTHER, NAME: {"type": "stdio", **ours(_root()), "env": {}}})
    here = servers(code_file())
    pc.step("update-elsewhere", limit=30 * 60, env=env)
    has_ours(file, _root(moved=True))
    began = time.monotonic()
    said = claude(pc, "mcp", "get", NAME, env=env)
    seconds = time.monotonic() - began
    if not connected(said):
        _directly(pc, file, env)
    note(judge_connect("with CLAUDE_CONFIG_DIR", said, seconds))
    pc.step("remove-elsewhere", env=env)
    if NAME in servers(file):
        raise Wrong(f"our entry is still in {file}")
    if servers(code_file()) != here:
        raise Wrong(f"{code_file()} changed too: {servers(code_file())}")
    others_stay(file, code_file(), desktop_file())


def beside(pc):
    """Entries that name another system stay, whatever we run. Then ours go in again."""
    its = ours(_root(moved=True))
    its["args"] = ["Debian" if word == nightly.DISTRO else word for word in its["args"]]
    put(code_file(), {NAME: {"type": "stdio", **its, "env": {}}})
    put(desktop_file(), {NAME: its})
    there, before = servers(code_file()), desktop_file().read_bytes()
    for step, limit in (("update-beside", 30 * 60), ("remove-beside", 300)):
        pc.step(step, limit=limit)
        if servers(code_file()) != there:
            raise Wrong(f"{step} changed another system's entry: {servers(code_file())}")
        _same(desktop_file(), before)
    pc.step("ours-again", limit=900)
    for file in (code_file(), desktop_file()):
        has_ours(file, _root(moved=True))
    others_stay()


def _in_any(settings, name):
    """Whether an entry of this name is among the servers of a person or of a folder."""
    projects = settings.get("projects", {}).values()
    return any(name in (part.get("mcpServers") or {}) for part in (settings, *projects))


def uninstall(pc):
    """A person's yes to everything leaves nothing of embeddington in Windows or in Linux.

    A Claude has a server of ours open when it starts. The uninstall doesn't promise to end that
    one, so what runs is looked at once that Claude is closed.
    """
    entry = servers(code_file())[NAME]
    pc.step("ready", limit=900)
    with Talk([entry["command"], *entry["args"]], pc.env) as talk:
        talk.hello()
        pc.step("uninstall", limit=1800)
        lasted = talk.running()
    if talk.killed:
        raise Wrong("the server of ours that was open didn't end when its client closed it")
    if lasted:
        note("a server of ours ran during the uninstall, and ended with its client")
    else:
        note("a server of ours ran when the uninstall began, and had ended when it was over")
    pc.step("gone")
    for file in (code_file(), desktop_file()):
        if _in_any(_settings(file), NAME):
            raise Wrong(f"{NAME} is still in {file}")
        if "embeddington" in json.dumps(servers(file)).lower():
            raise Wrong(f"something in {file} still starts embeddington: {servers(file)}")
    others_stay()
    nightly.no_tasks(pc, "after the uninstall Windows has no embeddington task")
    for _ in range(5):
        said = pc.powershell(RUNNING, "look for what still runs").splitlines()
        left = [line for line in said if line.startswith("emb-runs ")]
        if "emb-end" not in said:
            raise Wrong(f"Windows' processes can't be read: {said}")
        if not left:
            return
        pc.pause(5)
    raise Wrong(f"something of embeddington still runs in Windows: {left}")


PROOFS = [
    ("a Linux system in WSL2 with an ordinary user", nightly.make_distro),
    ("a container runtime in it", nightly.container_runtime),
    ("Claude Code in Windows, with somebody else's entry", claude_code),
    ("Claude Desktop in Windows, with somebody else's entry", claude_desktop),
    ("the installer uses the settings file that Claude Code on Windows uses", which_file),
    ("Claude Desktop's folder behind a junction isn't taken for none", junction),
    ("a file that another program holds open stays whole, and a person is told", held_open),
    ("an install connects Claude Code, and leaves Claude Desktop to a person", install),
    ("a yes in a terminal connects Claude Desktop", approve),
    ("Claude Code reaches the server by the installer's own words, also after a stop", connects),
    ("a search through the same words answers from the databases after a stop", tool),
    ("somebody else's entry is unchanged in both files", others_unchanged),
    ("after a move Claude Code is repaired, and Claude Desktop only reported", moved),
    ("with CLAUDE_CONFIG_DIR the entry is repaired in that folder's file", elsewhere),
    ("another system's entries stay, and ours go in again", beside),
    ("an uninstall with a server open leaves nothing of ours once that is closed", uninstall),
]


def show_settings():
    """Print the servers in Claude's settings files: this run wrote all of them. Never raises."""
    with contextlib.suppress(KeyError):  # no APPDATA
        for file in (
            code_file(),
            Path.home() / ".claude" / ".config.json",
            Path.home() / ELSEWHERE / ".claude.json",
            Path.home() / ELSEWHERE / ".config.json",
            desktop_file(),
        ):
            try:
                there = json.dumps(servers(file), indent=2) if file.exists() else "(no file)"
            except Wrong as err:
                there = f"({err})"
            print(f"-- the servers in {file}:\n{there}", flush=True)


def run_proofs(pc, proofs):
    """Go through the proofs and stop at the first that fails.

    Args:
        pc: The `nightly.Computer`.
        proofs: What each proves, and its function.

    Returns:
        The exit code: 0 only when all passed.
    """
    began, passed, every = time.monotonic(), 0, len(proofs)
    for number, (what, proof) in enumerate(proofs, 1):
        after = (time.monotonic() - began) / 60
        print(f"== {number} of {every}: {what} (after {after:.1f} min)", flush=True)
        try:
            proof(pc)
        except Exception as err:  # noqa: BLE001 - whatever it is, the evidence has to be shown
            if not isinstance(err, Wrong):
                traceback.print_exc(file=sys.stdout)
            print(f"FAIL {number} of {every}: {what}: {err}", flush=True)
            if not isinstance(err, nightly.NotOurs):
                show_settings()
                nightly.evidence(pc)
            if isinstance(err, nightly.TimeOver):
                print("no fault was found, but the time is over", flush=True)
            break
        passed += 1
        print(f"OK {number} of {every}: {what}", flush=True)
    if pc.made and passed == every:  # after a fault they came with the evidence
        nightly._collect_findings(pc)
    for line in [*pc.kept, *pc.findings]:
        print(line, flush=True)
    minutes = (time.monotonic() - began) / 60
    result = "PASSED" if passed == every else "FAILED"
    print(f"== {result}: {passed} of {every} proofs passed, in {minutes:.1f} min", flush=True)
    return 0 if passed == every else 1


def prove(env):
    """Do the whole run.

    Args:
        env: The environment.

    Returns:
        The exit code.
    """
    return run_proofs(nightly.Computer(env, script=Path(__file__).name), PROOFS)


# --- Inside the distribution --------------------------------------------------------------------


def _machine():
    """The other test's tools and its machine, with the install where it is by now."""
    ci, m = nightly._machine()
    place = m.work / PLACE
    m.clone = m.home / FIRST_FOLDER / "embeddington"
    if place.exists():
        m.clone = Path(place.read_text(encoding="utf-8"))
    return ci, m


def _product():
    """The installer's code for Claude on Windows, and its way to run a command."""
    sys.path.insert(0, str(nightly.CHECKOUT))
    from installer import windows_claude, windows_side
    from installer.runner import run

    return windows_claude, windows_side, _noting(run)


def _noting(run):
    """The product's ``run``, which also keeps what it called and what came of it in `CALLED`.

    Args:
        run: runner.run-compatible callable.

    Returns:
        Another one.
    """

    def short(text, most):
        text = text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text or "")
        text = text.strip()
        return text if len(text) <= most else f"... {text[-most:]}"

    def noting(cmd, **how):
        shown = " ".join(map(str, cmd))
        shown = shown if len(shown) <= 300 else f"{shown[:300]} ..."
        try:
            done = run(cmd, **how)
        except Exception as err:
            out, error = (short(getattr(err, name, ""), 800) for name in ("output", "stderr"))
            said = f"{type(err).__name__}, stdout: {out}, stderr: {error}"
            CALLED.append(f"{shown}: {said}")
            raise
        said = f"stdout: {short(done.out, 800)}, stderr: {short(done.err, 800)}"
        CALLED.append(f"{shown}: exit code {done.rc}, {said}")
        return done

    return noting


def _show_called():
    """Print the last of `CALLED`. All of it is about what this run made itself."""
    for line in CALLED[-8:]:
        note(f"called {line}")


def _telling(step):
    """An inside step that, when it fails, prints what the product called in it."""

    def told(*words):
        try:
            return step(*words)
        except Exception:
            _show_called()
            raise

    return told


def _look(where="here"):
    """What the installer sees of Windows, once it is sure that it sees the right settings."""
    _, windows_side, run = _product()  # first: it makes the installer importable
    from installer.engine.context import this_platform

    seen = windows_side.look(run, platform=this_platform())
    if seen.facts is None:
        from installer import windows_task

        nightly._tell_powershell(windows_task, run)
        raise Wrong(f"Windows doesn't answer the installer: {seen}")
    got = seen.facts.claude_config and PureWindowsPath(seen.facts.claude_config).name
    wanted_name = ELSEWHERE if where == "elsewhere" else None
    if got != wanted_name:
        raise Wrong(f"CLAUDE_CONFIG_DIR should end in {wanted_name}: {seen.facts}")
    return seen


def _windows(m):
    """Claude on Windows, in the words of ``embeddington status``."""
    found = m.document(m.command, "status", "--json")["claude"].get("windows")
    if not found:
        raise Wrong("status says nothing about Claude on Windows")
    note(f"status says: {found}")
    return found


def _status(m, code, desktop, what):
    """Look that ``embeddington status`` has these words for both Claudes."""
    found = _windows(m)
    expect((found.get("code"), found.get("desktop")), (code, desktop), what)


def ready(m):
    """Wait until the containers and the databases answer, which takes a while after a stop.

    Args:
        m: The machine.

    Raises:
        Wrong: They didn't in ten minutes.
    """
    nightly._wait_for_runtime()
    began = time.monotonic()
    while True:
        doc = m.document(m.command, "check", "--json", ok=(0, 1))
        rows = {row["name"]: row for row in [*doc.get("preflight", []), *doc.get("rows", [])]}
        red = {
            name: rows.get(name, {}).get("detail", "no such row")
            for name in ("containers", "embed", "stores")
            if not rows.get(name, {}).get("ok")
        }
        if not red:
            return note(f"the databases answer after {time.monotonic() - began:.0f} s")
        if time.monotonic() - began > 600:
            raise Wrong(f"the databases don't answer: {red}")
        note(f"not yet: {red}")
        time.sleep(10)


def in_ready():
    """The databases answer."""
    _, m = _machine()
    ready(m)


def in_connect_source(where):
    """The installer adds its entry for the commit under test. The server itself isn't started."""
    windows_claude, _, run = _product()
    seen = _look(where)
    done = windows_claude.connect_code(run, seen, nightly.SOURCE)
    entry = windows_claude.code_entry(run, seen, nightly.SOURCE)
    if (done, entry.right) != ("registered", True):
        raise Wrong(f"{where}: the installer couldn't connect Claude Code: {done}, {entry}")


def in_disconnect_source(where):
    """The installer takes it out again."""
    windows_claude, _, run = _product()
    seen = _look(where)
    gone = windows_claude.remove_code(run, seen, nightly.SOURCE)
    entry = windows_claude.code_entry(run, seen, nightly.SOURCE)
    if (gone, entry.whose) != (True, windows_claude.ABSENT):
        raise Wrong(f"{where}: the installer couldn't remove its entry: {gone}, {entry}")


def in_junction():
    """The installer finds the file behind the junction, or says that it didn't look."""
    windows_claude, _, run = _product()
    seen = _look()
    note(f"Claude Desktop's folders: {seen.facts.desktop_dirs}, {seen.facts.desktop_unseen}")
    found = windows_claude.find(run, seen, nightly.SOURCE)[1]
    configs = windows_claude.desktop_configs(run, seen, nightly.SOURCE)
    note(f"the installer says: there {found.there}, {found.entry}")
    if found.there is False:
        raise Wrong("the installer says that Claude Desktop isn't installed")
    plans = [one.plan for one in configs if one.plan and one.plan.ok]
    if any(OTHER_NAME in json.loads(plan.before or "{}").get("mcpServers", {}) for plan in plans):
        return note("it reads the file through the junction")
    if found.entry.whose != windows_claude.UNREADABLE or not found.entry.says:
        raise Wrong(f"it neither reads the file nor says that it couldn't: {configs}")
    return note("it says that it didn't look, and why")


@contextlib.contextmanager
def _held(windows_side, theirs, flag_theirs, flag, share):
    """A Windows program has a file open until the end of the block; ``share`` is of `SHARES`."""
    script = HOLD.replace("<file>", windows_side.to_base64(theirs))
    script = script.replace("<flag>", windows_side.to_base64(flag_theirs))
    script = script.replace("<share>", share)
    flag.unlink(missing_ok=True)
    asked = ["-NoProfile", "-NonInteractive", "-EncodedCommand"]
    holder = subprocess.Popen(
        [windows_side.POWERSHELL, *asked, windows_side.to_base64(script, "utf-16-le")],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=flag.parent,
    )
    alarm = threading.Timer(240, holder.kill)  # a PowerShell that hangs would hold us too
    alarm.start()
    said = []
    try:
        for line in holder.stdout:
            said.append(line.decode("utf-8", "replace").strip())
            if said[-1] == "emb-held":
                break
        else:
            raise Wrong(f"Windows couldn't hold {theirs} open: {said}")
        yield
        if holder.poll() is not None:
            raise Wrong("the file wasn't held open to the end, so this proves nothing")
    finally:
        flag.write_text("let go")
        with contextlib.suppress(subprocess.TimeoutExpired):
            holder.wait(60)
        alarm.cancel()
        holder.kill()
        holder.stdout.close()
        flag.unlink(missing_ok=True)


def _refused(product, seen, config, share, now):
    """Look that a write to a held file fails as it has to, and changes nothing.

    Args:
        product: What `_product` returns.
        seen: What the installer sees of Windows.
        config: The `DesktopConfigFile`.
        share: One of `SHARES`.
        now: The time for the backup's name.

    Raises:
        Wrong: It doesn't.
    """
    windows_claude, windows_side, run = product
    what, folder = f"sharing {share}", config.path.parent
    before, names = config.path.read_bytes(), set(os.listdir(folder))
    changes = [(config.path, config.plan, "add embeddington to")]
    flag = windows_side.to_linux(run, seen.facts.profile) / LET_GO
    refused = None
    with _held(windows_side, config.theirs, rf"{seen.facts.profile}\{LET_GO}", flag, share):
        found = windows_claude.find(run, seen, nightly.SOURCE)[1]
        note(f"{what}: the installer says: there {found.there}, {found.entry}")
        try:
            windows_claude.write_desktop(changes, now=now, again="embeddington propose x")
        except Exception as err:  # noqa: BLE001 - another kind than ours is the fault looked for
            refused = err
    if found.there is not True:
        raise Wrong(f"{what}: the installer takes a file that is held open for no Claude Desktop")
    if refused is None:
        raise Wrong(f"{what}: a file that is held open was written")
    cause = refused.__cause__
    if getattr(refused, "code", None) != "EMB-82":
        raise Wrong(f"{what}: the error isn't one for a person: {refused!r}, from {cause!r}")
    note(f"{what}: it says: {refused.friendly} Fix: {refused.fix} It came from {cause!r}")
    if "didn't change that file" not in refused.friendly or "Quit Claude" not in refused.fix:
        raise Wrong(f"{what}: that doesn't say that the file is unchanged and what to do")
    if config.path.read_bytes() != before:
        raise Wrong(f"{what}: the file changed all the same")
    new = sorted(set(os.listdir(folder)) - names)
    backups = [one for one in new if "embeddington-backup" in one]
    if new != backups:
        raise Wrong(f"{what}: the failed write left {sorted(set(new) - set(backups))}")
    for one in backups:
        if (folder / one).read_bytes() != before or one not in refused.friendly:
            raise Wrong(f"{what}: the backup {one} isn't the whole file, or nobody is told of it")
    if share == "None":
        note(f"{what}: {f'a whole backup stays: {backups}' if backups else 'no backup was made'}")
    elif getattr(cause, "filename2", None) and len(backups) == 1:  # only a swap has two names
        note(f"{what}: the swap itself failed, and a whole backup stays, which the error names")
    else:
        raise Wrong(f"{what}: it didn't fail at the swap: {cause!r}, backups {backups}")


def in_held_open():
    """The installer writes to a file that is held open, in two ways, and then to the free file."""
    product = windows_claude, _, run = _product()
    seen = _look()
    [config] = windows_claude.desktop_configs(run, seen, nightly.SOURCE)
    if not config.plan.ok:
        raise Wrong(f"the file can't be read before it is held open: {config}")
    now = datetime.now(timezone.utc)
    for number, share in enumerate(SHARES):
        _refused(product, seen, config, share, now + timedelta(seconds=number))
    # It was the other program that kept us out, and nothing else.
    changes = [(config.path, config.plan, "add embeddington to")]
    windows_claude.write_desktop(changes, now=now + timedelta(seconds=5))
    has_ours(config.path, nightly.SOURCE)
    others_stay(config.path)
    later = now + timedelta(seconds=6)
    made = windows_claude.remove_desktop(run, seen, nightly.SOURCE, now=later)
    if len(made) != 1 or NAME in servers(config.path):
        raise Wrong(f"our entry wasn't taken out of the free file; backups: {made}")
    note("once the file is free, the same write arrives, and our entry can be taken out again")


def _source(m):
    """What install.sh is told: where the code comes from, and where it goes."""
    return {
        "EMBEDDINGTON_CLONE_URL": f"file://{m.origin}",
        "EMBEDDINGTON_INSTALL_DIR": str(m.clone),
    }


def in_install():
    """Install the smallest release, with a yes to both Claudes on Windows."""
    ci, m = _machine()
    nightly._wait_for_runtime()
    ci.prepare(m)
    m.clone.parent.mkdir(exist_ok=True)
    launcher = m.work / "install.sh"
    plan = m.document("bash", launcher, "--plan", "--json", **_source(m))
    asked = {one["id"]: one for one in plan["questions"]}
    needed = {"releases", "updates", "windows_claude_code", "windows_claude_desktop"}
    if not needed <= set(asked):
        raise Wrong(f"the plan doesn't ask for {sorted(needed - set(asked))}: {sorted(asked)}")
    answers = {
        "releases": smallest(asked["releases"]["options"]),
        "updates": "on",
        "windows_claude_code": "yes",
        "windows_claude_desktop": "config",
    }
    if "path_entry" in asked:
        answers["path_entry"] = "no"
    file = m.work / "answers.json"
    file.write_text(json.dumps(answers))
    note(f"answers: {answers}")
    command = ("bash", launcher, "--answers", file)
    doc = m.document(*command, ok=(0, 1, 3), timeout=55 * 60, **_source(m))
    for line in doc.get("receipt", []):
        note(line)
    nightly.good_result(doc, (3,))
    _status(m, "registered", "not registered", "after the install Desktop waits for a person")
    _disk()


def _disk():
    done = subprocess.run(["df", "-h", "/"], capture_output=True, text=True, timeout=60)
    print(done.stdout, flush=True)


def in_approve():
    """Approve both waiting changes, as a person does in a terminal."""
    _, m = _machine()
    for kind in ("desktop-config", "schedule-install"):
        nightly._approve(m, nightly._waiting(m, kind))
    # Half a day away, or the nightly update could start in the middle of a proof.
    later = datetime.now() + timedelta(hours=12)
    m.run(m.command, "settings", "set", "updates.time", f"{later:%H:%M}")
    _status(m, "registered", "registered", "status has both as registered")


OLD_DESKTOP = f"Claude Desktop on Windows has an old {NAME} entry. I change it only with your yes"


def _says(said, *wanted_lines):
    for one in wanted_lines:
        if one not in said:
            raise Wrong(f"it should say {one!r}, and says: {said[-4000:]}")


def _update(ci, m):
    """An unattended update that went well: its result document."""
    doc = nightly._unattended_update(ci, m)
    for line in doc["receipt"]:
        note(line)
    return doc


def in_moved():
    """Move the folder, and do what docs/updates.md says for a script."""
    ci, m = _machine()
    ready(m)
    old, m.clone = m.clone, m.home / NEW_FOLDER / "embeddington"
    m.clone.parent.mkdir()
    m.run("mv", old, m.clone)
    (m.work / PLACE).write_text(str(m.clone), encoding="utf-8")
    # The launcher repairs the Python environment, runs `embeddington-setup --moved`, and then
    # an unattended update.
    script = 'exec bash "$0" --yes 2>&1'
    launcher = m.work / "install.sh"
    said = m.run("sh", "-c", script, launcher, timeout=25 * 60, **_source(m))
    print(said, flush=True)
    _says(
        said,
        f"embeddington now lives in {m.clone}",
        "Claude Code on Windows uses the new folder",
        OLD_DESKTOP,
    )
    said = m.run(m.clone / ".venv" / "bin" / "embeddington-setup", "--moved")
    print(said, flush=True)
    _says(said, "Claude Code on Windows uses the new folder", OLD_DESKTOP)
    _says("\n".join(_update(ci, m)["receipt"]), OLD_DESKTOP)
    _status(m, "registered", "out of date", "after the move only Desktop's entry is old")


def in_update_elsewhere():
    """An unattended update while Windows names another folder for Claude Code's settings."""
    ci, m = _machine()
    _look("elsewhere")
    found = _update(ci, m)["status"]["claude"]["windows"]
    expect(found["code"], "registered", "the update repaired the entry in the other folder")


def in_remove_elsewhere():
    """The installer takes its entry out of the file in the other folder."""
    windows_claude, _, run = _product()
    seen = _look("elsewhere")
    _, m = _machine()
    if not windows_claude.remove_code(run, seen, m.clone):
        raise Wrong("the entry in the other folder couldn't be removed")


def in_update_beside():
    """An unattended update with entries of another system."""
    ci, m = _machine()
    _update(ci, m)
    _status(m, "another install", "another install", "status calls both somebody else's")


def in_remove_beside():
    """What an uninstall calls, called directly: it leaves another system's entries."""
    windows_claude, _, run = _product()
    _, m = _machine()
    seen = _look()
    expect(windows_claude.remove_code(run, seen, m.clone), True, "nothing of ours is in Code")
    made = windows_claude.remove_desktop(run, seen, m.clone, now=datetime.now(timezone.utc))
    expect(made, [], "nothing was written to Claude Desktop's file")


def in_ours_again():
    """Put ours in the place of another system's, as a person does who said yes to that."""
    windows_claude, _, run = _product()
    _, m = _machine()
    done = windows_claude.connect_code(run, _look(), m.clone, replace=True)
    expect(done, "registered", "ours is in Claude Code again")
    doc = m.document(m.command, "propose", "desktop-config", "--json", ok=(3,))
    nightly._approve(m, doc["proposal"]["id"])
    _status(m, "registered", "registered", "both are ours again")


def converse(argv, folder, env, limit):
    """Run a command in a terminal of its own, and say yes to each question once it is there.

    Args:
        argv: The command.
        folder: Where it starts.
        env: Its environment.
        limit: The seconds it may take.

    Returns:
        What the terminal showed, the exit code, and the questions that were answered.

    Raises:
        Wrong: It took too long, as with a question that isn't known.
    """
    import fcntl  # Windows has none of these
    import pty
    import select
    import struct
    import termios

    ours_end, its = pty.openpty()
    # Wide, or a question would be cut in two lines.
    fcntl.ioctl(its, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 300, 0, 0))
    shown = " ".join(map(str, argv))
    print(f"  $ {shown}  (saying yes to everything)", flush=True)
    said, answered, asked, end = b"", 0, [], time.monotonic() + limit
    try:
        try:
            process = subprocess.Popen(
                [str(word) for word in argv],
                cwd=folder,
                env=env,
                stdin=its,
                stdout=its,
                stderr=its,
                start_new_session=True,
            )
        finally:
            os.close(its)
        try:
            while time.monotonic() < end:
                if select.select([ours_end], [], [], 0.5)[0]:
                    try:
                        chunk = os.read(ours_end, 65536)
                    except OSError:  # Linux says it this way that nothing holds the terminal
                        chunk = b""
                    if not chunk:
                        break
                    said += chunk
                    continue
                # Quiet for half a second: what was typed too early has been thrown away.
                text = said[answered:].decode("utf-8", "replace")
                answer = answer_to(text)
                if answer:
                    asked.append(text.strip().splitlines()[-1])
                    answered = len(said)
                    os.write(ours_end, f"{answer}\n".encode())
                elif process.poll() is not None:
                    break
            text = said.decode("utf-8", "replace")
            try:
                code = process.wait(max(0.1, min(10, end - time.monotonic())))
            except subprocess.TimeoutExpired:
                raise Wrong(
                    f"`{shown}` took more than {limit} seconds, or didn't end: {text[-4000:]}"
                ) from None
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    finally:
        os.close(ours_end)
    return text.replace("\r\n", "\n"), code, asked


def in_uninstall():
    """Uninstall in a terminal, with a yes to everything."""
    ci, m = _machine()
    ready(m)
    if not _processes(SERVERS):
        raise Wrong("no server of ours runs, so nothing is proven about one that is open")
    said, code, asked = converse([m.command, "uninstall"], m.work, m.env, 1200)
    print(said, flush=True)
    note(f"it asked: {asked}")
    if code != 0 or "FAILED (still present" in said:
        raise Wrong(f"the uninstall ended with exit code {code}: {said[-3000:]}")
    for name in ("Claude Code on Windows?", "Claude Desktop on Windows?"):
        if not any(name in question for question in asked):
            raise Wrong(f"it didn't ask about {name.rstrip('?')}: {asked}")
    places = (m.clone, m.command)
    end = time.monotonic() + 60
    while any(os.path.lexists(place) for place in places) and time.monotonic() < end:
        time.sleep(1)  # a script of its own deletes the clone
    left = [*map(str, filter(os.path.lexists, places)), *m.leftovers(), *nightly._our_lines(m)]
    if left:
        raise Wrong(f"the uninstall left: {left}")
    if ci._state_dir(m).exists():
        nightly.finding(f"the uninstall left {sorted(os.listdir(ci._state_dir(m)))} as its records")


def _processes(pattern):
    """The processes in Linux whose command line matches."""
    asked = ["pgrep", "-af", pattern]
    found = subprocess.run(asked, capture_output=True, text=True, timeout=60)
    return found.stdout.splitlines()


def in_gone():
    """After the uninstall, and after the server that was open was closed, nothing runs."""
    for _ in range(20):
        left = _processes(f"{SERVERS}|[e]mbeddington-setup|bin/[e]mbeddington")
        if not left:
            return
        time.sleep(3)
    raise Wrong(f"something of embeddington still runs in Linux: {left}")


def in_evidence():
    """Print what the distribution knows after a fault."""
    nightly.in_evidence(_machine)


INSIDE = {
    "runtime": nightly.in_runtime,
    "connect-source": in_connect_source,
    "disconnect-source": in_disconnect_source,
    "junction": in_junction,
    "held-open": in_held_open,
    "install": in_install,
    "approve": in_approve,
    "ready": in_ready,
    "moved": in_moved,
    "update-elsewhere": in_update_elsewhere,
    "remove-elsewhere": in_remove_elsewhere,
    "update-beside": in_update_beside,
    "remove-beside": in_remove_beside,
    "ours-again": in_ours_again,
    "uninstall": in_uninstall,
    "gone": in_gone,
    "evidence": in_evidence,
    "findings": nightly.in_findings,
}


def main(argv=None, env=None, system=None):
    """Answer ``--wanted``, do the whole run, or with ``--inside`` one step of it.

    Args:
        argv: The arguments. Default: this process's.
        env: The environment. Default: this process's.
        system: What `os.name` says; given in tests.

    Returns:
        The exit code.
    """
    argv = sys.argv[1:] if argv is None else argv
    env = os.environ if env is None else env
    if len(argv) == 2 and argv[0] == "--wanted":
        print(f"wanted={'true' if _wanted_since(argv[1]) else 'false'}")
        return 0
    # Windows' own code page has no sign for much of what is printed, and that would be an error.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    within = argv[:1] == ["--inside"]
    why = nightly.refusal_inside() if within else nightly.refusal(env, system or os.name, DOES)
    if why:
        print(f"FAIL {why}", flush=True)
        return 1
    if within and len(argv) > 1 and argv[1] in INSIDE:
        return nightly.inside(argv[1], argv[2:], {argv[1]: _telling(INSIDE[argv[1]])})
    if argv:
        print("usage: ci_windows_full.py [--wanted BASE_SHA]", flush=True)
        return 2
    return prove(env)


if __name__ == "__main__":
    sys.exit(main())
