#!/usr/bin/env python3
"""Install embeddington for real, use it, update it and uninstall it. For CI only.

Every other test plays the machine: this one is the only proof that a new user ends up with a
working install. It takes the checkout it is started from, installs it the way a person does,
and stops at the first thing that isn't right:

1. the plan, and an install with answers to it (one release, and no to every offer);
2. ``embeddington check``: every row must be ok;
3. a search and a graph lookup, through the MCP server as Claude Code starts it;
4. ``embeddington update`` onto a newer commit, which may not ask again, and the check again;
   then once more onto one that changes the search model, whose container alone is replaced;
5. ``embeddington uninstall`` with the data: nothing may be left.

It ends by deleting embeddington's data, so it runs on a throwaway machine and nowhere else: a
GitHub-hosted runner with no embeddington on it. There is no switch to override that. Standard
library only, for whatever ``python3`` the runner has.
"""

from __future__ import annotations

import json
import os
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
CLAUDE_NAME = "embeddington-local"
# The first start builds the search model's image and downloads the model and the release.
# GitHub's Intel Mac took twelve times as long as its Linux machine to restore the graph.
PATIENCE = 5 if sys.platform == "darwin" else 1
INSTALL_TIMEOUT = PATIENCE * 50 * 60
COMMAND_TIMEOUT = PATIENCE * 15 * 60
SEARCH_TIMEOUT = PATIENCE * 3 * 60
# The uninstall leaves its own folder to a script that starts a second later.
GONE_TIMEOUT = PATIENCE * 30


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
        self.has_claude = shutil.which("claude", path=self.env.get("PATH")) is not None

    def run(self, *cmd, timeout=COMMAND_TIMEOUT, ok=(0,), **env):
        """Run a command, its stderr straight into the job's log, and return its stdout."""
        shown = " ".join(map(str, cmd))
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
    command = ("bash", m.work / "install.sh", "--answers", answers, "--json")
    m.document(*command, timeout=INSTALL_TIMEOUT, **source)


def check(m):
    """Every row of the health check must be ok, and the ones that matter must be there."""
    doc = m.document(m.command, "check", "--json", ok=(0, 1))
    rows = [*doc.get("preflight", []), *doc.get("rows", [])]
    for row in rows:
        print(f"    {'ok ' if row['ok'] else 'RED'} {row['name']}: {row['detail']}")
    missing = CORE_ROWS - {row["name"] for row in rows}
    if missing:
        raise Wrong(f"the check says nothing about: {', '.join(sorted(missing))}")
    excused = set() if m.has_claude else {CLAUDE_ROW}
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


def update(m):
    """Update onto a commit that changes no file, then onto one that changes the search model.

    Only the second may replace the search model's container: search doesn't work until the
    new one has loaded the model again.
    """
    before = _embed(m)
    _update_onto(m, "a newer commit")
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


def _update_onto(m, message, changed=None):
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
    m.document(m.command, "update", "--yes", "--json", timeout=INSTALL_TIMEOUT)
    if m.git(m.clone, "rev-parse", "HEAD") != newer:
        raise Wrong("the update didn't pull the newer commit")
    check(m)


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
    ("update", update),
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
    """What the containers said last, for whoever reads the job. It hides passwords and keys."""
    if m.command.exists():
        try:
            print(m.embeddington("logs", "--lines", "60"))
        except Wrong as exc:
            print(f"(no container logs: {exc})")


if __name__ == "__main__":
    sys.exit(main())
