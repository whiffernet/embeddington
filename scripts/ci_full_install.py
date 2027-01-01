#!/usr/bin/env python3
"""Install embeddington for real, use it, update it and uninstall it. For CI only.

Every other test plays the machine: this one is the only proof that a new user ends up with a
working install. It takes the checkout it is started from, installs it the way a person does,
and stops at the first thing that isn't right:

1. the plan, and an install with answers to it (one release, and no to every offer), started
   in the background and followed with ``status --json`` until it is over, as an AI assistant
   does it. A second start right after the first may only say that it is already running, and
   may not make the clone's Python environment again;
2. ``embeddington check``: every row must be ok;
3. a search and a graph lookup, through the MCP server as Claude Code starts it;
4. a second copy in another folder: neither its install nor its start may touch the first one's
   containers, and the first one must still be well;
5. ``embeddington update`` onto a newer commit, which may not ask again, and the check again,
   in the background and followed the same way; then once more, in the foreground, onto one
   that changes the search model, whose container alone is replaced;
6. the same from an older version, v0.14.63, whose update has to start again with the new one:
   ``embeddington update`` and the nightly job's command, which do so at different moments;
7. on a Mac, whether a run that cron starts can see the desktop login, then the move of the
   nightly update from a crontab line to launchd, approved as a person does it, and then one
   run that launchd starts;
8. ``embeddington uninstall`` with the data: nothing may be left.

While a run is followed, the job's log gets a line with the time whenever its step or its last
line changes. When a step fails, it gets the debug bundle (``embeddington bundle``): the run
journal, the background run's output and the containers' logs, all masked. Where there is no
bundle to be had, it gets the end of the run's log and of the containers' logs.

It ends by deleting embeddington's data, so it runs on a throwaway machine and nowhere else: a
GitHub-hosted runner with no embeddington on it. There is no switch to override that. Standard
library only, for whatever ``python3`` the runner has.
"""

from __future__ import annotations

import contextlib
import json
import os
import plistlib
import pty
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[1]
QDRANT_URL = "http://127.0.0.1:6333"
# Compose names the project after the folder its file is in, and labels all it makes with it.
PROJECT = "label=com.docker.compose.project=consumer"
# What the plan may offer that waits for a person's yes (exit code 3), and the "no" to it. The
# last one is only asked where the command's folder isn't on the PATH.
TURNED_DOWN = {"updates": "off", "path_entry": "no"}
CORE_ROWS = {"consumer/.env", "containers", "embed", "stores", "cursor", "mcp deps", "mcp tools"}
CLAUDE_ROW = "mcp reach"
# On a Mac the stores' data is inside a virtual machine, so its free space can't be measured.
MAY_BE_UNKNOWN = "store disk"
CLAUDE_NAME = "embeddington-local"
# The last version whose update goes on with its old code beside the new files, and what the
# new version says when it takes over (installer/handover.py).
OLDER = "v0.14.63"
STARTS_AGAIN = "The new version is in. The update now starts again with it."
# The first start builds the search model's image and downloads the model and the release.
# GitHub's Intel Mac took twelve times as long as its Linux machine to restore the graph.
PATIENCE = 5 if sys.platform == "darwin" else 1
INSTALL_TIMEOUT = PATIENCE * 50 * 60
COMMAND_TIMEOUT = PATIENCE * 15 * 60
SEARCH_TIMEOUT = PATIENCE * 3 * 60
# A second start and a look at a run only ask how things are, and answer at once.
QUICK_TIMEOUT = PATIENCE * 2 * 60
# The seconds between two looks at a run that goes on by itself.
ASK_EVERY = 10
# One look that fails mustn't end a run of hours. This many in a row may.
FAILED_LOOKS = 3
# The uninstall leaves its own folder to a script that starts a second later.
GONE_TIMEOUT = PATIENCE * 30
# cron starts its jobs on the minute: two chances, and some to spare.
CRON_WAIT = 150
# Only a Mac has launchd.
MAC = sys.platform == "darwin"
# The installer's own names, written out here: this script doesn't import it.
LABEL = "com.github.whiffernet.embeddington.update"
RECORD_NAME, HISTORY_NAME = "last_update", "history.jsonl"
# A crontab line that isn't embeddington's: the move may not touch it.
FOREIGN_LINE = "0 5 1 1 * /usr/bin/true"


class Wrong(Exception):
    """Something isn't as a working install would have it. The text says what."""


class Machine:
    """The machine the test runs on, and what the steps hand on to each other."""

    def __init__(self, checkout, env, work):
        self.checkout, self.env, self.work = Path(checkout), dict(env), Path(work)
        self.home = Path(self.env.get("HOME", "/nonexistent"))
        self.clone = self.home / "embeddington"
        self.command = self.home / ".local" / "bin" / "embeddington"
        self.origin = self.work / "origin.git"
        self.release = None
        self.run_log = None  # where a background run keeps its log, once one has said so
        self.has_claude = shutil.which("claude", path=self.env.get("PATH")) is not None

    def run(self, *cmd, timeout=COMMAND_TIMEOUT, ok=(0,), quiet=False, **env):
        """Run a command, its stderr straight into the job's log, and return its stdout.

        ``quiet`` leaves the command itself out of the log.
        """
        shown = " ".join(map(str, cmd))
        if not quiet:
            print(f"  $ {shown}", flush=True)
        try:
            done = subprocess.run(
                [str(part) for part in cmd],
                cwd=self.work,
                env={**self.env, **env},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise Wrong(f"`{shown}` took more than {timeout} seconds") from None
        except OSError as exc:
            raise Wrong(f"`{shown}` didn't start: {exc}") from None
        if done.returncode not in ok:
            raise Wrong(f"`{shown}` ended with exit code {done.returncode}: {done.stdout[-2000:]}")
        return done.stdout.strip()

    def answer(self, answer, *cmd, timeout=QUICK_TIMEOUT):
        """Run a command in a terminal of its own and type one line at it.

        Args:
            answer: What to type, once, without its newline.
            *cmd: The command. Its stdin, stdout and stderr are the terminal.
            timeout: The seconds it may take.

        Returns:
            What the terminal showed, the typed line included.

        Raises:
            Wrong: As `run` does: it didn't start, took too long or ended with a failure.
        """
        shown = " ".join(map(str, cmd))
        print(f"  $ {shown}  (answering {answer})", flush=True)
        ours, its = pty.openpty()
        try:
            try:
                process = subprocess.Popen(
                    [str(part) for part in cmd],
                    cwd=self.work,
                    env=self.env,
                    stdin=its,
                    stdout=its,
                    stderr=its,
                    start_new_session=True,
                )
            except OSError as exc:
                raise Wrong(f"`{shown}` didn't start: {exc}") from None
            finally:
                os.close(its)
            try:
                line = f"{answer}\n".encode()
                said, ended = _talk(ours, process, line, time.monotonic() + timeout)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        finally:
            os.close(ours)
        print(said, flush=True)
        if not ended:
            raise Wrong(f"`{shown}` took more than {timeout} seconds")
        if process.returncode != 0:
            raise Wrong(f"`{shown}` ended with exit code {process.returncode}: {said[-2000:]}")
        return said

    def document(self, *cmd, **kw):
        """Run a command that prints one JSON document, and return it."""
        said = self.run(*cmd, **kw)
        try:
            return json.loads(said)
        except ValueError:
            raise Wrong(f"`{cmd[-1]}` printed something that isn't JSON: {said[:500]}") from None

    def git(self, folder, *args):
        """Run git in ``folder``, with an author for the commit this makes."""
        who = ["-c", "user.name=ci", "-c", "user.email=ci@example.invalid"]
        return self.run("git", "-C", folder, *who, *args)

    def embeddington(self, *args, **kw):
        """Run the installed command, as a person would."""
        return self.run(self.command, *args, **kw)

    def leftovers(self):
        """The names of embeddington's containers and volumes on this machine."""
        try:
            seen = self.run("docker", "ps", "-a", "--filter", PROJECT, "--format", "{{.Names}}")
            kept = self.run("docker", "volume", "ls", "--filter", PROJECT, "--format", "{{.Name}}")
        except Wrong as exc:
            raise Wrong(f"no container runtime answers: {exc}") from None
        return [*seen.split(), *kept.split()]


def _talk(terminal, process, line, end):
    """Type ``line`` and read until the command ends or it is ``end``.

    Returns what the terminal showed, and whether the command ended.
    """
    said, ended = b"", False
    with contextlib.suppress(OSError):  # it may be over before it was typed at
        os.write(terminal, line)
    while not ended and time.monotonic() < end:
        if select.select([terminal], [], [], 0.1)[0]:
            try:
                chunk = os.read(terminal, 4096)
            except OSError:  # Linux says it this way that nothing holds the terminal
                chunk = b""
            if chunk:
                said += chunk
                continue
        elif process.poll() is None:
            continue
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(max(0, end - time.monotonic()))
            ended = True
    return said.decode(errors="replace"), ended


def is_throwaway(env):
    """Whether this is a GitHub-hosted runner, which is thrown away after the job."""
    return env.get("GITHUB_ACTIONS") == "true" and env.get("RUNNER_ENVIRONMENT") == "github-hosted"


def prepare(m):
    """Look that nothing of embeddington is here, and make the repo it will be installed from.

    A pull request is checked out on no branch, which leaves an update nothing to pull. So the
    install gets a copy in which the checkout's commit is ``main``.
    """
    left = m.leftovers()
    if m.clone.exists():
        left.append(str(m.clone))
    if left:
        raise Wrong(f"there is an embeddington here already: {', '.join(left)}")
    m.run("git", "init", "-q", "--bare", m.origin)
    # --update-shallow: CI checks out one commit, without its history.
    source = f"file://{m.checkout}"
    m.git(m.origin, "fetch", "-q", "--update-shallow", source, "HEAD:refs/heads/main")
    m.git(m.origin, "symbolic-ref", "HEAD", "refs/heads/main")
    # Run from outside the checkout, or the launcher would find it and use it as it is.
    shutil.copy(m.checkout / "install.sh", m.work)


def install(m):
    """Read the plan, answer it with one release and no to every offer, and install."""
    source = {"EMBEDDINGTON_CLONE_URL": f"file://{m.origin}"}
    plan = m.document("bash", m.work / "install.sh", "--plan", "--json", **source)
    offered = next((q["options"] for q in plan["questions"] if q["id"] == "releases"), [])
    names = [option["value"] for option in offered if option["value"] != "all"]
    if not names:
        raise Wrong("the plan offers no single release: the list of releases can't be read")
    m.release = names[0]
    asked = {question["id"] for question in plan["questions"]}
    said = {question: no for question, no in TURNED_DOWN.items() if question in asked}
    answers = m.work / "answers.json"
    answers.write_text(json.dumps({"releases": m.release, **said}))
    command = ("bash", m.work / "install.sh", "--answers", answers, "--background")
    started = _start(m, *command, **source)
    # Again while it goes, as after a start that was cut off: it may not start another.
    # Every `python -m venv` writes this file, so it tells whether the second start got as far.
    venv = m.clone / ".venv" / "pyvenv.cfg"
    made = _written(venv)
    again = m.document(*command, timeout=QUICK_TIMEOUT, **source)
    same = again.get("check_with") == started["check_with"]
    if again.get("already_running") is not True or not same:
        raise Wrong(
            "a second start didn't say that the install is already running "
            f"(the first may have ended already): {again}"
        )
    if _written(venv) != made:
        raise Wrong("a second start made its Python environment again under the running install")
    _follow(m, "install", started)


def _written(path):
    """When a file was last written, to the nanosecond."""
    try:
        return path.stat().st_mtime_ns
    except OSError as exc:
        raise Wrong(f"{path} can't be looked at: {exc}") from None


def _start(m, *cmd, **env):
    """Run a command that starts a background run, and return its ``run-started`` document."""
    started = m.document(*cmd, **env)
    if started.get("kind") != "run-started":
        raise Wrong(f"`{cmd[-1]}` didn't answer with a run-started document: {started}")
    m.run_log = Path(started["log"])
    return started


def _follow(m, flow, started):
    """Ask after a background run until it is over, and look that it went well."""
    ask = shlex.split(started["check_with"])
    print(f"  $ {started['check_with']}  (every {ASK_EVERY} s)", flush=True)
    start, seen, failed = time.monotonic(), (None, None), 0
    while True:
        try:
            run = m.document(*ask, timeout=QUICK_TIMEOUT, quiet=True).get("run")
        except Wrong as exc:
            failed += 1
            said = " ".join(str(exc).split())
            if failed > FAILED_LOOKS:
                raise Wrong(f"{failed} looks in a row failed, the last: {said}") from None
            print(f"    a look failed ({failed} of {FAILED_LOOKS} allowed): {said}", flush=True)
        else:
            failed = 0
            if not run or run["flow"] != flow:
                raise Wrong(f"status shows no {flow} run any more; it was at {_where(seen[0])}")
            now = (run["step"], run["last_line"])
            if now != seen:
                seen = now
                took = time.monotonic() - start
                print(f"    {took:5.0f} s  {now[0] or '-'}: {now[1] or '-'}", flush=True)
            if run["state"] != "running":
                break
        if time.monotonic() - start > INSTALL_TIMEOUT:
            raise Wrong(
                f"the {flow} took more than {INSTALL_TIMEOUT} seconds; it is at {_where(*seen)}"
            )
        time.sleep(ASK_EVERY)
    if run["state"] != "finished":
        state = run["state"] or "cannot be read"
        raise Wrong(f"the {flow} run {state} at {_where(run['step'])}")
    if run["result"] is None:
        raise Wrong(f"the {flow} finished, and status holds no result of it")
    _judge(flow, run["result"])


def _where(step, last_line=None):
    """The step a run is at, with its last line when there is one."""
    at = step or "no step yet"
    return f"{at}: {last_line}" if last_line else at


def _judge(flow, result):
    """The result of a run that is over must be a good one, with a receipt."""
    code, receipt = result.get("exit_code"), result.get("receipt")
    cards = [*result.get("errors", []), *filter(None, [result.get("error")])]
    if code == 0 and not cards and receipt:
        return
    said = [f"{card['code']} {card['summary']}" for card in cards]
    said += [waiting["title"] for waiting in result.get("pending", [])]
    # An error document holds its card and nothing else.
    if code is None and cards:
        raise Wrong(f"the {flow} ended with an error: {'; '.join(said)}")
    if not receipt:
        said.append("an empty receipt")
    raise Wrong(f"the {flow} ended with exit code {code}: {'; '.join(said)}")


def check(m):
    """Every row of the health check must be ok, and the ones that matter must be there.

    A row that couldn't be checked counts as not ok, except `MAY_BE_UNKNOWN`.
    """
    doc = m.document(m.command, "check", "--json", ok=(0, 1))
    rows = [*doc.get("preflight", []), *doc.get("rows", [])]
    excused = {r["name"] for r in rows if r["name"] == MAY_BE_UNKNOWN and r.get("unknown")}
    if not m.has_claude:
        excused.add(CLAUDE_ROW)
    for row in rows:
        mark = "ok " if row["ok"] else "?  " if row["name"] in excused else "RED"
        print(f"    {mark} {row['name']}: {row['detail']}")
    missing = CORE_ROWS - {row["name"] for row in rows}
    if missing:
        raise Wrong(f"the check says nothing about: {', '.join(sorted(missing))}")
    red = [r for r in rows if not r["ok"] and r["name"] not in excused]
    if red or not doc.get("healthy"):
        raise Wrong(
            "the check isn't all ok: " + "; ".join(f"{r['name']}: {r['detail']}" for r in red)
        )


class Server:
    """The MCP server, started from the clone's own ``.mcp.json`` the way Claude Code does."""

    def __init__(self, m):
        config = json.loads((m.clone / ".mcp.json").read_text())["mcpServers"]["embeddington"]
        self._proc = subprocess.Popen(
            [str(m.clone / config["command"]), *config["args"]],
            cwd=m.clone,
            env={**m.env, **config["env"]},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self._asked = 0
        self._alarm = threading.Timer(SEARCH_TIMEOUT, self._proc.kill)

    def __enter__(self):
        self._alarm.start()
        hello = {"name": "ci", "version": "1"}
        start = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": hello}
        self.ask("initialize", start)
        self._send({"method": "notifications/initialized"})
        return self

    def __exit__(self, *_exc):
        self._alarm.cancel()
        self._proc.kill()
        self._proc.wait()
        self._proc.stdin.close()
        self._proc.stdout.close()

    def _send(self, message):
        self._proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self._proc.stdin.flush()

    def ask(self, method, params):
        """Send a request and return its result, skipping what the server says in between."""
        self._asked += 1
        try:
            self._send({"id": self._asked, "method": method, "params": params})
            for line in self._proc.stdout:
                answer = json.loads(line)
                if answer.get("id") == self._asked:
                    return answer.get("result") or {"isError": True, "content": answer}
        except (OSError, ValueError) as exc:
            raise Wrong(f"the MCP server stopped making sense at {method}: {exc}") from None
        raise Wrong(f"the MCP server stopped before it answered {method} {params.get('name', '')}")

    def tool(self, name, key, **arguments):
        """Call a tool and return the list under ``key``; an error or nothing found is wrong."""
        result = self.ask("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise Wrong(f"{name} answered with an error: {str(result.get('content'))[:1000]}")
        said = json.loads(result["content"][0]["text"])
        if not said.get(key):
            raise Wrong(f"{name} found nothing: {str(said)[:1000]}")
        return said[key]


def search(m):
    """Search the docs and the graph through the server, and look that Qdrant wants its key."""
    with Server(m) as server:
        found = server.tool(
            "vector_search", "results", query="How do I create an incident?", limit=3
        )
        print(f"    vector_search: {len(found)} results")
        known = server.tool("kg_find_entities", "entities", text="incident", limit=3)
        print(f"    kg_find_entities: {[entity.get('name') for entity in known]}")
    try:
        with urllib.request.urlopen(f"{QDRANT_URL}/collections", timeout=10) as answer:
            raise Wrong(f"Qdrant answers without the key (HTTP {answer.status})")
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            raise Wrong(f"Qdrant answered HTTP {exc.code} without the key, not 401") from None
    except OSError as exc:
        raise Wrong(f"Qdrant doesn't answer: {exc}") from None


def second_copy(m):
    """Clone and install a second time, and look that it leaves the first one's containers alone."""
    folder, before = m.home / "second-copy", _containers(m)
    where = {
        "EMBEDDINGTON_CLONE_URL": f"file://{m.origin}",
        "EMBEDDINGTON_INSTALL_DIR": str(folder),
    }
    said = m.run(
        "bash", m.work / "install.sh", "--yes", ok=(0, 1), timeout=INSTALL_TIMEOUT, **where
    )
    env = folder / "consumer" / ".env"
    if "EMB-39" not in said or env.exists():
        raise Wrong(f"the install of a second copy didn't stop with EMB-39: {said[-2000:]}")
    env.write_text("ARANGO_ROOT_PASSWORD=not-the-first-ones\n")
    start = (folder / ".venv" / "bin" / "embeddington-setup", "--start", "--yes")
    said = m.run(*start, ok=(0, 1), timeout=INSTALL_TIMEOUT)
    if "EMB-39" not in said:
        raise Wrong(f"the start of a second copy didn't stop with EMB-39: {said[-2000:]}")
    if _containers(m) != before:
        raise Wrong("the second copy changed the first one's containers")
    shutil.rmtree(folder)
    check(m)


def _containers(m):
    """The ids of all of embeddington's running containers."""
    return sorted(m.run("docker", "ps", "-q", "--no-trunc", "--filter", PROJECT).split())


def update(m):
    """Update onto a commit that changes no file, then onto one that changes the search model.

    Only the second may replace the search model's container: search doesn't work until the
    new one has loaded the model again.
    """
    before = _embed(m)
    _update_onto(m, "a newer commit", background=True)
    if _embed(m) != before:
        raise Wrong("the update replaced the embed container, and nothing in it had changed")
    _update_onto(m, "a newer search model", "consumer/embed/app.py")
    if _embed(m) == before:
        raise Wrong("the update kept the embed container, and consumer/embed had changed")


def _embed(m):
    """The id of the search model's running container."""
    service = "label=com.docker.compose.service=embed"
    found = m.run("docker", "ps", "-q", "--no-trunc", "--filter", PROJECT, "--filter", service)
    if not found:
        raise Wrong("there is no container of the search model (embed)")
    return found


def _update_onto(m, message, changed=None, background=False):
    """Put a newer commit in the repo, update, and look that the install is on it and well."""
    edit = m.work / "edit"
    if not edit.exists():
        m.run("git", "clone", "-q", f"file://{m.origin}", edit)
    if changed is not None:
        with open(edit / changed, "a", encoding="utf-8") as file:
            file.write(f"# {message}\n")
    m.git(edit, "commit", "-q", "-a", "--allow-empty", "-m", message)
    m.git(edit, "push", "-q", "origin", "HEAD:main")
    newer = m.git(edit, "rev-parse", "HEAD")
    # Not 3 (an offer is waiting for a person): the install's answers turned them all down.
    if background:
        _follow(m, "update", _start(m, m.command, "update", "--background", "--json"))
    else:
        m.document(m.command, "update", "--yes", "--json", timeout=INSTALL_TIMEOUT)
    if m.git(m.clone, "rev-parse", "HEAD") != newer:
        raise Wrong("the update didn't pull the newer commit")
    check(m)


def update_from_older(m):
    """Have an older version's own updates bring the newest one: by hand, and the nightly job's.

    The first hands over when it gets to the data, and the second directly after its pull.

    Its pull only goes forward, so the newest commit has to come after it. CI's checkout has no
    history, and a pull request's commit is on no branch. So ``main`` moves to a commit with
    the same files that has both as its parents.
    """
    tag = f"refs/tags/{OLDER}"
    published = m.git(m.checkout, "remote", "get-url", "origin")
    m.git(m.origin, "fetch", "-q", "--depth", "1", published, f"{tag}:{tag}")
    both = ("-p", "refs/heads/main", "-p", tag)
    newest = m.git(m.origin, "commit-tree", "refs/heads/main^{tree}", *both, "-m", "the newest")
    m.git(m.origin, "update-ref", "refs/heads/main", newest)
    m.git(m.clone, "fetch", "-q", "--update-shallow", "origin", f"{tag}:{tag}")
    _older_run(m, newest, f"{OLDER}'s update", m.command, "update", "--yes")
    # As cron starts it: the line of `nightly`, without its log.
    line = (
        f"cd {shlex.quote(str(m.clone))} && set -a && . consumer/.env && set +a "
        "&& .venv/bin/embeddington-setup --yes"
    )
    _older_run(m, newest, f"{OLDER}'s nightly update", "/bin/sh", "-c", line)


def _older_run(m, newest, name, *cmd):
    """Put the clone back on `OLDER`, run its update, and look that the new version took over.

    The clone stays on ``main``, which follows the repo it was installed from, and its data and
    settings stay where they are. ``name`` is what to call the run, and ``newest`` the commit it
    has to bring.
    """
    m.git(m.clone, "reset", "-q", "--hard", f"refs/tags/{OLDER}")
    before = _text(_state_dir(m) / RECORD_NAME)
    said = m.run(*cmd, timeout=INSTALL_TIMEOUT)
    print(said, flush=True)
    if m.git(m.clone, "rev-parse", "HEAD") != newest:
        raise Wrong(f"{name} didn't pull the newer commit")
    if said.count(STARTS_AGAIN) != 1:
        raise Wrong(f"{name} didn't start again with the new version, once")
    _judge_run(m, before, name)
    check(m)


def nightly(m):
    """On a Mac, move the nightly update from cron to launchd and have launchd run it.

    The crontab is first made what an older version leaves behind: our line, beside a line
    that isn't ours. Before that, cron itself is asked what it sees. On Linux cron stays, and
    its job isn't tried.
    """
    if not MAC:
        print("    nothing to do on this machine: cron's job isn't tried")
        return
    domain = f"gui/{os.getuid()}"
    try:
        m.run("launchctl", "print", domain, quiet=True, timeout=QUICK_TIMEOUT)
    except Wrong:
        raise Wrong(
            "nobody is logged in on this Mac's desktop, so launchd can't be tried"
        ) from None
    tab = m.work / "crontab"
    _cron_sees_the_login(m, domain, tab)
    tab.write_text(
        f"{FOREIGN_LINE}\n30 3 * * * PATH=/usr/local/bin:$PATH; cd {shlex.quote(str(m.clone))} "
        "&& set -a && . consumer/.env && set +a && .venv/bin/embeddington-setup --yes "
        ">> $HOME/embeddington-update.log 2>&1\n"
    )
    m.run("crontab", tab, timeout=QUICK_TIMEOUT)
    proposed = m.document(m.command, "propose", "schedule-move", "--json", ok=(3,))
    m.answer("y", m.command, "approve", proposed["proposal"]["id"])
    _moved(m, f"{domain}/{LABEL}")
    _run_by_launchd(m, f"{domain}/{LABEL}")
    check(m)


def _cron_sees_the_login(m, domain, tab):
    """Look that a run cron starts can tell whether somebody is logged in on the desktop.

    An older Mac is offered the move only by a run that can, and most of its runs are cron's.
    On a machine where cron starts nothing this isn't tried.
    """
    answer = m.work / "seen-by-cron"
    tab.write_text(
        f"{FOREIGN_LINE}\n* * * * * /bin/launchctl print {domain} > /dev/null 2>&1; "
        f"echo $? > {shlex.quote(str(answer))}\n"
    )
    m.run("crontab", tab, timeout=QUICK_TIMEOUT)
    end = time.monotonic() + CRON_WAIT
    while not (code := (_text(answer) or "").strip()):  # the file is there before its text is
        left = end - time.monotonic()
        if left <= 0:
            print("    cron didn't run here, so whether it sees the desktop login isn't tried")
            return
        time.sleep(min(ASK_EVERY, left))
    if code != "0":
        raise Wrong(
            "a run that cron starts can't see the desktop login, so an older Mac is never "
            "offered the move"
        )


def _agent(m):
    return m.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _moved(m, job):
    """The agent is there and loaded, at the old line's time, and only that line is gone."""
    path = _agent(m)
    if not path.exists():
        raise Wrong(f"the agent's file isn't there: {path}")
    m.run("plutil", "-lint", path, timeout=QUICK_TIMEOUT)
    try:
        when = plistlib.loads(path.read_bytes())["StartCalendarInterval"]
    except (OSError, ValueError, KeyError) as exc:
        raise Wrong(f"{path} can't be read: {exc}") from None
    if when != {"Hour": 3, "Minute": 30}:
        raise Wrong(f"the agent runs at {when}, not at 03:30 as the crontab line did")
    if not _loaded(m, job):
        raise Wrong(f"launchd has no job {job}")
    lines = m.run("crontab", "-l", timeout=QUICK_TIMEOUT).splitlines()
    if FOREIGN_LINE not in lines:
        raise Wrong(f"the crontab line that isn't embeddington's is gone: {lines}")
    if any("embeddington" in line for line in lines):
        raise Wrong(f"the old crontab line is still there: {lines}")


def _loaded(m, job):
    """Whether launchd has the job. Only the exit code of `launchctl print` is read."""
    try:
        m.run("launchctl", "print", job, quiet=True, timeout=QUICK_TIMEOUT)
    except Wrong:
        return False
    return True


def _run_by_launchd(m, job):
    """Have launchd start the update, wait until it is over, and look that it went well.

    The job's process is waited for, not a file: the run records the update and writes its
    history before it is done, and the log is complete only when the process has ended.
    Without a process id, the run history is what tells that it is over.
    """
    state = _state_dir(m)
    record, history = state / RECORD_NAME, state / HISTORY_NAME
    updated, ran = _text(record), _text(history)
    said = m.run("launchctl", "kickstart", "-p", job, timeout=QUICK_TIMEOUT)
    numbers = re.findall(r"\b\d+\b", said)
    pid = int(numbers[-1]) if numbers else 0
    end = time.monotonic() + COMMAND_TIMEOUT
    while _alive(pid) if pid else _text(history) == ran:
        if time.monotonic() > end:
            _show_end(m)
            raise Wrong(f"the run launchd started didn't end in {COMMAND_TIMEOUT} seconds")
        time.sleep(ASK_EVERY)
    try:
        if _text(history) == ran:
            raise Wrong("the run launchd started ended before it recorded anything")
        _judge_run(m, updated)
    except Wrong:
        _show_end(m)
        raise


def _alive(pid):
    """Whether there is still a process with this id."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _judge_run(m, updated, run="the run launchd started"):
    """The run that is over must be an update that worked, got new code and read the crontab.

    ``updated`` is the text of the update record from before the run, and ``run`` what to call it.
    """
    state = _state_dir(m)
    entries = (_text(state / HISTORY_NAME) or "").strip().splitlines()
    last = _object(entries[-1] if entries else "", HISTORY_NAME)
    # A run that sees no containers takes the machine for a new one and records an install.
    if last.get("flow") != "update":
        raise Wrong(f'{run} was recorded as "{last.get("flow")}", not as an update')
    if last.get("ok") is not True:
        raise Wrong(f"{run} failed: {last.get('code')}")
    record = _text(state / RECORD_NAME)
    if record in (updated, None):
        raise Wrong(f"{run} ended and recorded no update")
    # git, like the container runtime, is what the agent's PATH has to supply.
    if _object(record, RECORD_NAME).get("pull") != "ok":
        raise Wrong(f"{run} couldn't pull the new code")
    if "EMB-62" in (_text(_log(m)) or ""):
        raise Wrong(f"{run} couldn't read the crontab (EMB-62)")


def _object(text, name):
    """The JSON object in ``text``, a line or the whole of the file called ``name``."""
    try:
        found = json.loads(text)
    except ValueError:
        found = None
    if not isinstance(found, dict):
        raise Wrong(f"{name} isn't JSON: {text[:200]!r}")
    return found


def _state_dir(m):
    """Where the install keeps its records, as the installer finds it."""
    if m.env.get("EMBEDDINGTON_HOME"):
        return Path(m.env["EMBEDDINGTON_HOME"])
    base = m.env.get("XDG_DATA_HOME") or m.home / ".local" / "share"
    return Path(base) / "embeddington"


def _text(path):
    """A file's text, or None without one."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _log(m):
    return m.home / "embeddington-update.log"


def _show_end(m):
    """Put the last 40 lines of the nightly log in the job's log, which is public."""
    log = _log(m)
    text = _text(log) or "(nothing)"
    for secret in _secrets(m):
        text = text.replace(secret, "***")
    print("\n".join([f"-- the end of {log}", *text.splitlines()[-40:]]), flush=True)


def _secrets(m):
    """The passwords and keys in the clone's ``.env`` files, the longest first."""
    found = set()
    for env_file in ("consumer/.env", "mcp/.env"):
        for line in (_text(m.clone / env_file) or "").splitlines():
            name, _, value = line.partition("=")
            value = value.strip().strip("\"'")
            if value and re.search("PASSWORD|KEY|TOKEN|SECRET", name.upper()):
                found.add(value)
    return sorted(found, key=len, reverse=True)


def uninstall(m):
    """Uninstall with the data, and look that nothing of embeddington is left."""
    print(m.embeddington("uninstall", "--yes", "--really-delete-data"))
    end = time.monotonic() + GONE_TIMEOUT
    while m.clone.exists() and time.monotonic() < end:
        time.sleep(0.2)
    left = m.leftovers()
    left += [str(path) for path in (m.clone, m.command) if path.exists() or path.is_symlink()]
    if m.has_claude and _registered(m):
        left.append(f"{CLAUDE_NAME} in Claude Code")
    if MAC:
        if _agent(m).exists():
            left.append(str(_agent(m)))
        if _loaded(m, f"gui/{os.getuid()}/{LABEL}"):
            left.append(f"the launchd job {LABEL}")
    if left:
        raise Wrong(f"the uninstall left: {', '.join(left)}")


def _registered(m):
    try:
        m.run("claude", "mcp", "get", CLAUDE_NAME)
    except Wrong:
        return False
    return True


STEPS = [
    ("prepare", prepare),
    ("install", install),
    ("check", check),
    ("search", search),
    ("second copy", second_copy),
    ("update", update),
    ("update from an older version", update_from_older),
    ("nightly", nightly),
    ("uninstall", uninstall),
]


def main(checkout=CHECKOUT, env=None):
    """Run every step and stop at the first that isn't right.

    Args:
        checkout: The repo to install, at the commit under test.
        env: The environment for everything it starts. Default: this process's own.

    Returns:
        The exit code: 0 when all of it worked, else 1.
    """
    env = os.environ if env is None else env
    if not is_throwaway(env):
        print(
            "FAIL This deletes embeddington's data at the end, so it runs on a throwaway "
            "machine only: a GitHub-hosted runner. Nothing was done."
        )
        return 1
    with tempfile.TemporaryDirectory(prefix="emb-full-install-") as work:
        m = Machine(checkout, env, work)
        for name, step in STEPS:
            print(f"== {name}", flush=True)
            start = time.monotonic()
            try:
                step(m)
            except Wrong as exc:
                print(f"FAIL {name}: {' '.join(str(exc).split())}", flush=True)
                _show_logs(m)
                return 1
            took, free = time.monotonic() - start, shutil.disk_usage(m.home).free // 2**30
            print(f"ok   {name} ({took:.0f} s, {free} GB free)", flush=True)
    return 0


def _show_logs(m):
    """What the product says happened, for whoever reads the job.

    The debug bundle, or without one the end of the run's log and of the containers' logs.
    They all hide passwords and keys. A background run's raw output doesn't, so only the
    product reads it.
    """
    # An install links the first of these only near its end; the clone's own is there early.
    own = m.clone / ".venv" / "bin" / "embeddington"
    command = next((path for path in (m.command, own) if path.exists()), None)
    if command is not None:
        try:
            bundle = m.document(command, "bundle", "--no-copy", "--json")
            print(Path(bundle["path"]).read_text(encoding="utf-8", errors="replace"))
            return
        except (Wrong, KeyError, OSError) as exc:
            print(f"(no debug bundle: {exc})")
    if m.run_log is not None:
        try:
            lines = m.run_log.read_text(encoding="utf-8", errors="replace").splitlines()
            print("\n".join([f"-- the end of {m.run_log}", *lines[-60:]]))
        except OSError as exc:
            print(f"(no run log: {exc})")
    if command is not None:
        try:
            print(m.run(command, "logs", "--lines", "60"))
        except Wrong as exc:
            print(f"(no container logs: {exc})")


if __name__ == "__main__":
    sys.exit(main())
