"""scripts/ci_full_install.py, against stand-ins for the installer, docker and the server.

The real thing downloads gigabytes and ends by deleting embeddington's data, so it runs on a
throwaway CI machine only. Here git and bash are real, and everything the script judges is
played by small programs that can be told to go wrong: each fault must turn the run red.
"""

import http.server
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from tests.installer.engine.conftest import ctx_factory  # noqa: F401 - a fixture
from tests.installer.engine.test_json_purity import machine, run_json  # noqa: F401 - a fixture

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "ci_full_install", ROOT / "scripts" / "ci_full_install.py"
)
ci = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci)

ON_A_RUNNER = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}

# One program plays them all; FAULT names what goes wrong, WORLD is where it keeps its state.
STAND_IN = r"""#!{python}
import json, os, pathlib, plistlib, shlex, shutil, subprocess, sys, time
fault, world = os.environ.get("FAULT", ""), pathlib.Path(os.environ["WORLD"])
home = pathlib.Path(os.environ["HOME"]); clone = home / "embeddington"
me, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
with open(world / "calls", "a") as calls:
    calls.write(json.dumps([me, *args]) + "\n")
stack = world / "stack"

def say(doc, rc=0):
    print(json.dumps(doc)); sys.exit(rc)

# What a background run says at each look: its step and its last line. The second is the first
# again, and the last two differ only in one of the two.
LOOKS = [("check", "looking"), ("check", "looking"), ("stack", "pulling"), ("stack", "starting"),
         ("receipt", "starting")]
going, run_log = world / "run", home / ".local/share/embeddington/run.log"

def start(flow, result):
    # Leaves a run behind for `status` to tell of, and says that it has started.
    again = going.exists() and json.loads(going.read_text())["looks"] == 0
    if not again:
        going.write_text(json.dumps({{"flow": flow, "looks": 0, "result": result}}))
        (run_log.parent / "background").mkdir(parents=True, exist_ok=True)
        run_log.write_text("".join(f"run log line {{n}};\n" for n in range(100)))
        (run_log.parent / "background/output.log").write_text("CANARY-not-masked\n")
    command = str(home / "embeddington/.venv/bin/embeddington")
    if again and fault == "second-elsewhere":
        command += "-other"
    say({{"kind": "nothing" if fault == "not-a-start" else "run-started", "flow": flow,
         "already_running": again and fault != "second-run", "log": str(run_log),
         "check_with": shlex.join([command, "status", "--json"])}})

def look():
    # The `run` of a status document, one look further on.
    run = json.loads(going.read_text())
    looks = run["looks"]
    going.write_text(json.dumps({{**run, "looks": looks + 1}}))
    over = looks >= len(LOOKS) - 1 and fault != "run-never-ends"
    step, last_line = LOOKS[min(looks, len(LOOKS) - 1)]
    state = "finished" if over else "running"
    if fault == "stops-at-once":
        step, last_line, state = None, None, "stopped"
    if fault == "never-a-step":
        step, last_line, state = None, None, "running"
    if fault == "run-stops" and looks >= 2:
        step, last_line, state = "stack", "pulling", "stopped"
    if fault == "no-run" and looks >= 2:
        return None
    result = run["result"] if state == "finished" and fault != "no-result" else None
    shim = home / ".local/bin/embeddington"
    if result and run["flow"] == "install" and result.get("exit_code") == 0:
        shim.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(__file__, shim); shim.chmod(0o755)
    return {{"flow": "update" if fault == "other-run" and looks >= 2 else run["flow"],
             "state": state, "step": step, "last_line": last_line, "result": result}}

# A Mac's own: the crontab, launchctl, and the file and job of the agent that replaces the line.
tab, loaded = world / "crontab", world / "loaded"
label = "com.github.whiffernet.embeddington.update"
plist = home / "Library/LaunchAgents" / (label + ".plist")
record = home / ".local/share/embeddington/last_update"

if me == "crontab":
    if args == ["-l"]:
        if not tab.exists():
            sys.exit(1)
        print(tab.read_text(), end="")
    else:
        tab.write_text(pathlib.Path(args[0]).read_text())
        # cron's part: a job of every minute has run, and what it writes is there. Its program
        # is never started: it is named by its full path, so it would be a Mac's real one.
        for line in tab.read_text().splitlines():
            if line.startswith("* * * * * ") and fault != "cron-idle":
                (world / "every-minute").write_text(tab.read_text())
                code = "125" if fault == "cron-blind" else "0"
                pathlib.Path(shlex.split(line)[-1]).write_text(code + "\n")
elif me == "plutil":
    sys.exit(1 if fault == "plist-refused" else 0)
elif me == "launchctl":
    if args[0] == "print" and args[1].count("/") == 1:
        sys.exit(125 if fault == "no-desktop" else 0)
    if args[0] == "print":
        sys.exit(0 if loaded.exists() else 113)
    if args[0] == "kickstart":
        if fault == "kickstart-fails":
            sys.exit(3)
        if fault != "run-never-starts":
            # Goes on by itself, as launchd's job does: the record first, its last steps later.
            job = [sys.executable, str(pathlib.Path(__file__).with_name("nightly-run"))]
            gone = subprocess.Popen(job, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
            if "-p" in args and fault != "no-pid":
                print(f"service spawned with pid: {{gone.pid}}")
elif me == "nightly-run":
    log = open(home / "embeddington-update.log", "a")
    def say_lines():
        secrets = {{90: " using CANARY-pass-long now;", 91: " and CANARY-pass now;",
                   92: " token CANARY-token now;", 93: " bind visible-value now;"}}
        log.write("".join(f"nightly line {{n}};{{secrets.get(n, '')}}\n" for n in range(100)))
        log.flush()
    def refused():
        log.write("[EMB-62] Couldn't read your crontab\n")
        log.flush()
    if fault == "dies-early":
        say_lines()
        sys.exit(1)
    if fault == "run-hangs":
        time.sleep(4)
        sys.exit(0)
    time.sleep(0.05)
    record.parent.mkdir(parents=True, exist_ok=True)
    stamp = {{"at": "2030-01-01T03:30:00Z", "version": "v1", "mode": "none", "pull": "ok"}}
    if fault == "pull-failed":
        stamp["pull"] = "failed"
    if fault != "record-unchanged":
        record.write_text("not json" if fault == "record-garbled" else json.dumps(stamp))
    time.sleep(0.3)
    say_lines()
    if fault == "crontab-refused":
        refused()
    entry = {{"at": "2030-01-01T03:31:00+00:00", "flow": "update", "ok": True, "code": None}}
    if fault == "history-not-ok":
        entry.update(ok=False, code="EMB-31")
    if fault == "history-install":
        entry["flow"] = "install"
    with open(record.parent / "history.jsonl", "a") as history:
        history.write(("not json" if fault == "history-garbled" else json.dumps(entry)) + "\n")
    if fault == "late-log":
        time.sleep(0.5)
        refused()
elif me == "docker":
    if fault == "no-runtime":
        sys.exit(1)
    if "label=com.docker.compose.service=embed" in args:
        def rev(what):
            return subprocess.check_output(["git", "-C", clone, "rev-parse", what], text=True)
        if fault != "embed-gone":
            same = "" if fault == "embed-never-new" else rev("HEAD:consumer/embed")
            print("embed-" + same.strip() + (rev("HEAD") if fault == "embed-restarts" else ""))
        sys.exit(0)
    if stack.exists() or fault == "somebody-elses":
        print("consumer-qdrant-1" if args[0] == "ps" else "consumer_qdrant_storage")
        if (world / "taken-over").exists():
            print("consumer-qdrant-2")
elif me == "claude":
    sys.exit(0 if (world / "registered").exists() else 1)
elif (me == "embeddington-setup" and args != ["--yes"]) or "EMBEDDINGTON_INSTALL_DIR" in os.environ:
    if me == "installer":
        folder = pathlib.Path(os.environ["EMBEDDINGTON_INSTALL_DIR"])
        (folder / "consumer").mkdir(parents=True)
        (folder / ".venv/bin").mkdir(parents=True)
        shutil.copy(__file__, folder / ".venv/bin/embeddington-setup")
        if fault == "second-copy-password":
            (folder / "consumer/.env").touch()
    elif fault == "second-copy-takes-over":
        (world / "taken-over").touch()
    if fault != ("second-copy-installs" if me == "installer" else "second-copy-starts"):
        print("EMB-39 another copy")
        sys.exit(1)
elif me == "installer":
    if args[:1] == ["--plan"]:
        names = ["all"] if fault == "no-release-list" else ["all", "zurich", "brazil"]
        options = [{{"value": n}} for n in names]
        path = {{"id": "path_entry", "options": [{{"value": "yes"}}, {{"value": "no"}}]}}
        say({{"kind": "install-plan", "questions": [{{"id": "releases", "options": options}},
             {{"id": "updates", "options": [{{"value": "on"}}, {{"value": "off"}}]}},
             *([path] if fault == "not-on-path" else [])]}})
    answers = json.loads(pathlib.Path(args[args.index("--answers") + 1]).read_text())
    (world / "answers").write_text(json.dumps(answers))
    venv = clone / ".venv/pyvenv.cfg"
    if going.exists():
        if fault == "second-rebuilds":
            venv.write_text("made again\n")
        start("install", None)
    if fault == "install-fails":
        say({{"kind": "install-result", "error": {{"code": "EMB-31", "summary": "compose"}}}}, 1)
    if ("path_entry" in answers) != (fault == "not-on-path"):
        say({{"kind": "install-result", "error": {{"code": "EMB-73", "summary": "answers"}}}}, 1)
    subprocess.run(["git", "clone", "-q", os.environ["EMBEDDINGTON_CLONE_URL"], clone], check=True)
    for place in (clone / ".venv/bin/embeddington", clone / ".venv/bin/embeddington-setup",
                  clone / "mcp/run-server"):
        place.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(__file__, place); place.chmod(0o755)
    venv.write_text("made\n")
    (clone / "consumer" / ".env").write_text(
        'ARANGO_ROOT_PASSWORD="CANARY-pass"\nQDRANT_API_KEY=CANARY-pass-long\n'
        "EMPTY_SECRET=\nBIND_ADDRESS=visible-value\n")
    (clone / "mcp").mkdir(exist_ok=True)
    (clone / "mcp" / ".env").write_text("export MCP_TOKEN='CANARY-token'\n")
    stack.touch(); (world / "registered").touch()
    result = {{"kind": "install-result", "exit_code": 0, "errors": [], "pending": [],
              "receipt": [] if fault == "no-receipt" else ["Installed."]}}
    if fault == "install-waits":
        result.update(exit_code=3, pending=[{{"title": "Update every night"}}])
    if fault == "run-fails":
        card = {{"code": "EMB-35", "summary": "compose broke"}}
        result.update(exit_code=1, errors=[card])
    if fault == "error-document":
        card = {{"code": "EMB-99", "summary": "it broke"}}
        result = {{"kind": "install-result", "error": card}}
    start("install", result)
elif me in ("embeddington", "embeddington-setup"):
    updated = (world / "updated").exists()
    if args[0] == "propose":
        say({{"kind": "propose", "proposal": {{"id": "schedule-move-0a1b2c"}}}}, 3)
    if args[0] == "approve":
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            sys.exit(3)
        print("Apply this change? [y/N] ", end="", flush=True)
        if input() != "y" or fault == "approve-fails":
            print("not applied")
            sys.exit(3)
        (world / "crontab-before").write_text(tab.read_text())
        lines = [ln for ln in tab.read_text().splitlines(True) if "embeddington" not in ln]
        if fault == "foreign-line-gone":
            lines = []
        if fault == "old-line-left":
            lines = tab.read_text().splitlines(True)
        tab.write_text("".join(lines))
        if fault != "no-plist":
            plist.parent.mkdir(parents=True, exist_ok=True)
            hour = 6 if fault == "wrong-time" else 3
            when = {{"Hour": hour, "Minute": 30}}
            plist.write_bytes(plistlib.dumps({{"Label": label, "StartCalendarInterval": when}}))
        if fault != "not-loaded":
            loaded.touch()
        sys.exit(0)
    if args[0] == "bundle":
        if os.environ.get("BUNDLE") == "fails":
            say({{"kind": "bundle", "error": {{"code": "EMB-74"}}}}, 1)
        path = world / "bundle.md"
        path.write_text("# the debug bundle\nwhat the run said last\n")
        say({{"kind": "bundle", "path": str(path)}})
    if args[0] == "status":
        asked = sum('"status"' in line for line in (world / "calls").read_text().splitlines())
        if str(asked) in os.environ.get("BROKEN_LOOKS", "").split():
            say({{"broken": asked}}, 1)
        say({{"run": look()}})
    if args[0] == "check":
        rows = [{{"name": n, "ok": True, "detail": ""}} for n in
                ("consumer/.env", "containers", "embed", "stores", "cursor", "mcp deps",
                 "mcp tools")]
        reach = shutil.which("claude") is not None and fault != "not-registered"
        rows.append({{"name": "mcp reach", "ok": reach, "detail": "this clone only"}})
        if fault == "row-red" or (fault == "red-after-update" and updated):
            rows[3].update(ok=False, detail="empty")
        if (world / "lost").exists():
            rows[3].update(ok=False, detail="lost")
        if fault == "row-missing":
            del rows[3]
        if fault == "row-unknown":
            rows[3].update(ok=False, unknown=True, detail="not checked")
        disk = {{"name": "store disk", "ok": fault not in ("disk-unknown", "disk-short"),
                "detail": "a word on the space"}}
        rows.append(disk | ({{"unknown": True}} if fault == "disk-unknown" else {{}}))
        preflight = [{{"name": "disk", "ok": fault != "preflight-red", "detail": ""}}]
        say({{"healthy": True, "preflight": preflight, "rows": rows}})
    if args in (["update", "--yes"], ["--yes"]):  # the older version's, by hand and by night
        if args == ["--yes"]:
            if os.environ.get("BIND_ADDRESS") != "visible-value" or os.getcwd() != str(clone):
                sys.exit("not as cron starts it")
            fault = fault.removeprefix("nightly-")
        if fault != "old-pulls-nothing":
            subprocess.run(["git", "-C", clone, "pull", "-q", "--ff-only"], check=True)
        if fault != "old-goes-on":
            print("The new version is in. The update now starts again with it.")
        record.parent.mkdir(parents=True, exist_ok=True)
        if fault != "old-unrecorded":
            record.write_text(json.dumps({{"at": time.time_ns(), "pull": "ok"}}))
        ok = fault != "old-recorded-failed"
        entry = {{"flow": "update", "ok": ok, "code": None if ok else "EMB-31"}}
        with open(record.parent / "history.jsonl", "a") as history:
            history.write(json.dumps(entry) + "\n")
        if fault == "old-loses-data":
            (world / "lost").touch()
        sys.exit(1 if fault == "old-fails" else 0)
    if args[0] == "update":
        if fault != "update-pulls-nothing":
            subprocess.run(["git", "-C", clone, "pull", "-q", "--ff-only"], check=True)
        (world / "updated").touch()
        result = {{"kind": "update-result", "exit_code": 0, "errors": [], "pending": [],
                  "receipt": ["Updated."]}}
        if fault == "asks-again":
            waiting = [{{"id": "schedule-install-1", "title": "Update every night"}}]
            result.update(exit_code=3, pending=waiting)
        if fault == "update-fails":
            result.update(exit_code=1)
        if "--background" in args:
            going.unlink()
            start("update", result)
        say(result, result["exit_code"])
    if args[0] == "uninstall":
        if fault != "agent-stays":
            plist.unlink(missing_ok=True)
        if fault != "job-stays":
            loaded.unlink(missing_ok=True)
        if fault != "data-stays":
            stack.unlink()
        if fault != "registration-stays":
            (world / "registered").unlink()
        if fault != "command-stays":
            (home / ".local/bin/embeddington").unlink()
        if fault != "clone-stays":
            shutil.rmtree(clone)
elif me == "run-server":
    for line in sys.stdin:
        ask = json.loads(line)
        if "id" not in ask:
            continue
        if fault == "server-dies" and ask["method"] == "tools/call":
            sys.exit(1)
        if fault == "server-hangs" and ask["method"] == "tools/call":
            time.sleep(60)
        name = ask.get("params", {{}}).get("name")
        if name == "vector_search":
            found = [] if fault == "search-empty" else [{{"text": "An incident is..."}}]
            got = {{"results": found, "count": len(found)}}
        elif name == "kg_find_entities":
            got = {{"entities": [] if fault == "graph-empty" else [{{"name": "Incident"}}]}}
        else:
            got = {{}}
        result = {{"content": [{{"type": "text", "text": json.dumps(got)}}],
                  "isError": fault == "search-error" and name == "vector_search"}}
        print(json.dumps({{"jsonrpc": "2.0", "method": "notifications/message", "params": {{}}}}))
        print(json.dumps({{"jsonrpc": "2.0", "id": ask["id"], "result": result}}), flush=True)
"""


def _git(folder, *args):
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    done = subprocess.run(
        ["git", "-C", folder, *who, *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A machine to try it on: a checkout as CI makes one (shallow, on no branch), a home."""
    source, checkout = tmp_path / "source", tmp_path / "checkout"
    (source / "mcp").mkdir(parents=True)
    (source / "consumer" / "embed").mkdir(parents=True)
    (source / "consumer" / "embed" / "app.py").write_text("app = None\n")
    _git(tmp_path, "init", "-q", "-b", "feature", source)
    tool = tmp_path / "bin" / "installer"
    (source / "install.sh").write_text(f'exec "{tool}" "$@"\n')
    server = {"command": "mcp/run-server", "args": [], "env": {}}
    (source / ".mcp.json").write_text(json.dumps({"mcpServers": {"embeddington": server}}))
    (source / ".gitignore").write_text(".venv\nmcp/run-server\n")
    for message in ("one", "two"):
        _git(source, "add", "-A")
        _git(source, "commit", "-q", "--allow-empty", "-m", message)
        if message == "one":
            _git(source, "tag", ci.OLDER)
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{source}", checkout)
    _git(checkout, "checkout", "-q", "--detach")
    _git(checkout, "branch", "-q", "-D", "feature")
    tool.parent.mkdir()
    # The last four stand in for a Mac's own programs: the real `crontab` must never be found.
    mac_tools = ("crontab", "launchctl", "plutil", "nightly-run")
    for name in ("installer", "docker", "claude", *mac_tools):
        (tool.parent / name).write_text(STAND_IN.format(python=sys.executable))
        (tool.parent / name).chmod(0o755)
    # A space: `check_with` is quoted for a shell, and only splits back as one would do it.
    home, state = tmp_path / "my home", tmp_path / "state"
    home.mkdir()
    state.mkdir()

    class Keyed(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if (state / "open").exists() else 401)
            self.end_headers()

        def log_message(self, *_args):
            pass

    qdrant, stop = http.server.HTTPServer(("127.0.0.1", 0), Keyed), threading.Event()
    qdrant.timeout = 0.05

    def serve():
        while not stop.is_set():
            qdrant.handle_request()

    serving = threading.Thread(target=serve, daemon=True)
    serving.start()
    monkeypatch.setattr(ci, "QDRANT_URL", f"http://127.0.0.1:{qdrant.server_port}")
    monkeypatch.setattr(ci, "SEARCH_TIMEOUT", 5)
    monkeypatch.setattr(ci, "GONE_TIMEOUT", 0.3)
    monkeypatch.setattr(ci, "ASK_EVERY", 0.01)
    env = {"HOME": str(home), "WORLD": str(state), "PATH": f"{tool.parent}:{os.defpath}"}
    for name in ("crontab", "launchctl", "plutil"):
        assert shutil.which(name, path=env["PATH"]) == str(tool.parent / name)
    yield type("World", (), dict(checkout=checkout, home=home, state=state, env=env))
    # Closing the socket under a server that still runs leaves its thread spinning: it slowed
    # every later test so much that CI ran out of time.
    stop.set()
    serving.join(10)
    assert not serving.is_alive()
    qdrant.server_close()


def _run(world, fault="", **env):
    return ci.main(checkout=world.checkout, env={**world.env, **ON_A_RUNNER, "FAULT": fault, **env})


def _calls(world, who):
    lines = (world.state / "calls").read_text().splitlines()
    return [args for me, *args in map(json.loads, lines) if me == who]


def test_a_good_install_passes_every_step(world, capfd):
    assert _run(world) == 0
    out = capfd.readouterr().out
    for name, _step in ci.STEPS:
        assert re.search(rf"^ok   {name} \(\d+ s, \d+ GB free\)$", out, re.M)
    assert json.loads((world.state / "answers").read_text()) == {
        "releases": "zurich",
        "updates": "off",
    }
    mine = [args[0] for args in _calls(world, "embeddington")]
    looks = ["status"] * 5
    again = ["update", "check", "update", "check", "check", "uninstall"]
    # The second check comes after the attempt with a second copy.
    assert mine == [*looks, "check", "check", "update", *looks, "check", *again]
    updates = [args for args in _calls(world, "embeddington") if args[0] == "update"]
    assert updates == [
        ["update", "--background", "--json"],
        ["update", "--yes", "--json"],
        ["update", "--yes"],
    ]
    # The second copy's start, and then the older version's nightly run.
    assert _calls(world, "embeddington-setup") == [["--start", "--yes"], ["--yes"]]
    starts = [args for args in _calls(world, "installer") if "--answers" in args]
    assert len(starts) == 2 and starts[0] == starts[1] and starts[0][-1] == "--background"
    assert _calls(world, "embeddington")[-1] == ["uninstall", "--yes", "--really-delete-data"]


def test_following_prints_what_changed_with_the_time_and_not_every_look(world, capfd):
    assert _run(world) == 0
    out = capfd.readouterr().out
    said = re.findall(r"^ +\d+ s  (\w+): (\w+)$", out, re.M)
    changes = [("check", "looking"), ("stack", "pulling"), ("stack", "starting")]
    assert said == [*changes, ("receipt", "starting")] * 2  # the install, then the update
    assert "status --json" in out and out.count("status --json") == 2  # not once per look


def test_space_that_cannot_be_measured_is_no_failure(world, capfd):
    """On a Mac the stores' data is in a virtual machine, where the check can't look."""
    assert _run(world, "disk-unknown") == 0
    assert "    ?   store disk: a word on the space\n" in capfd.readouterr().out


def test_it_waits_between_two_looks(world, monkeypatch):
    waited = []
    sleep = time.sleep
    monkeypatch.setattr(ci, "ASK_EVERY", 0.0123)
    monkeypatch.setattr(ci.time, "sleep", lambda s: waited.append(s) or sleep(s))
    assert _run(world) == 0
    assert waited.count(0.0123) == 8  # four waits for five looks, in two runs


@pytest.mark.parametrize("fault", ["run-fails", "run-stops"])
def test_a_failed_run_shows_the_debug_bundle(world, capfd, fault):
    """Such an install never got as far as putting the command on the PATH."""
    assert _run(world, fault) == 1
    assert not (world.home / ".local/bin/embeddington").exists()
    out = capfd.readouterr().out
    assert "# the debug bundle\nwhat the run said last\n" in out
    asked = _calls(world, "embeddington")
    assert asked[-1] == ["bundle", "--no-copy", "--json"]
    # The bundle holds both logs, and the raw output is for the product alone to read.
    assert "run log line" not in out and ["logs", "--lines", "60"] not in asked
    assert "CANARY-not-masked" not in out


def test_without_a_bundle_it_shows_the_end_of_the_logs(world, capfd):
    assert _run(world, "run-fails", BUNDLE="fails") == 1
    out = capfd.readouterr().out
    assert "EMB-74" in out  # why there is none
    assert "run log line 99;" in out and "run log line 40;" in out
    assert "run log line 39;" not in out
    assert "CANARY-not-masked" not in out
    assert ["logs", "--lines", "60"] in _calls(world, "embeddington")


def test_without_the_command_it_shows_the_end_of_the_run_log(world, capfd):
    assert _run(world, "data-stays") == 1  # the uninstall took both commands with it
    out = capfd.readouterr().out
    assert "run log line 99;" in out
    assert not [a for a in _calls(world, "embeddington") if a[0] in ("bundle", "logs")]


def test_up_to_three_looks_in_a_row_may_fail(world, capfd):
    # Two such runs of three, with one look that works between them.
    assert _run(world, BROKEN_LOOKS="2 3 4 6 7 8") == 0
    out = capfd.readouterr().out
    failed = [ln for ln in out.splitlines() if "a look failed" in ln]
    assert len(failed) == 6 and "exit code 1" in failed[0] and '{"broken": 2}' in failed[0]


def test_a_fourth_failed_look_in_a_row_turns_the_run_red(world, capfd):
    assert _run(world, BROKEN_LOOKS="2 3 4 5") == 1
    out = capfd.readouterr().out
    failed = [ln for ln in out.splitlines() if ln.startswith("FAIL ")]
    assert "4 looks in a row failed" in failed[0] and '{"broken": 5}' in failed[0]
    assert sum("a look failed" in ln for ln in out.splitlines()) == 3


def test_the_time_limit_holds_while_looks_fail(world, capfd, monkeypatch):
    monkeypatch.setattr(ci, "INSTALL_TIMEOUT", 0)
    assert _run(world, BROKEN_LOOKS="1") == 1
    assert "more than 0 seconds; it is at no step yet" in capfd.readouterr().out


def test_an_error_document_is_named_without_an_exit_code(world, capfd):
    assert _run(world, "error-document") == 1
    out = capfd.readouterr().out
    assert "FAIL install: the install ended with an error: EMB-99 it broke\n" in out


def test_the_fields_it_reads_are_in_documents_the_real_code_makes(
    machine,  # noqa: F811
    monkeypatch,
    tmp_path,
    capfd,
):
    """The stand-in's documents are made up, so have the real code make each of them."""
    from installer import background
    from installer.engine import cards, pending
    from installer.errors import SetupError

    monkeypatch.setattr(background, "_REPO_ROOT", tmp_path / "clone")
    m = machine()
    pending.propose(m.ctx, "path-entry", {}, why="because")
    update = run_json(["update", "--json", "--yes"], m.deps, capfd)[1]
    answers = tmp_path / "answers.json"
    answers.write_text("{}")
    install = run_json(["install", "--answers", str(answers), "--json"], m.deps, capfd)[1]
    for result in (update, install):
        assert {"exit_code", "errors", "receipt", "pending"} <= set(result)
        assert result["receipt"] and result["pending"][0]["title"]
    assert {"code", "summary"} <= set(cards.card(SetupError("EMB-31", "compose", "again")))
    answers.write_text('{"releases": "nowhere"}')
    refused = run_json(["install", "--answers", str(answers), "--json"], m.deps, capfd)[1]
    assert refused["error"]["code"] == "EMB-73"

    from installer.engine import bundle

    monkeypatch.setattr(bundle, "build_bundle", lambda _ctx: "the bundle")
    wrote = run_json(["bundle", "--no-copy", "--json"], m.deps, capfd)[1]
    assert Path(wrote["path"]).read_text() == "the bundle"

    printed = tmp_path / "printed.json"
    printed.write_text(json.dumps(update))
    command = [sys.executable, "-c", "import sys; print(open(sys.argv[1]).read())", str(printed)]
    started = background.start(m.ctx, "update", command)
    assert started["kind"] == "run-started" and started["already_running"] is False
    assert started["log"] and shlex.split(started["check_with"])[1:] == ["status", "--json"]
    deadline = time.monotonic() + 30
    while background.read(m.ctx.state_dir())["state"] == "running":
        assert time.monotonic() < deadline, "the run never ended"
        time.sleep(0.02)
    run = run_json(["status", "--json"], m.deps, capfd)[1]["run"]
    assert (run["flow"], run["state"]) == ("update", "finished")
    assert {"step", "last_line"} <= set(run)
    assert run["result"]["receipt"] == update["receipt"]


def test_it_says_no_to_the_path_line_where_the_plan_asks_about_it(world):
    """Which it does only on a machine whose PATH doesn't have the command's folder."""
    assert _run(world, "not-on-path") == 0
    assert json.loads((world.state / "answers").read_text())["path_entry"] == "no"


def test_the_answers_it_gives_are_ones_the_real_plan_takes(ctx_factory):  # noqa: F811
    """The stand-in's questions are made up, so ask the real plan for its own."""
    from installer.engine import plan
    from tests.installer.engine.test_plan import with_index

    doc = plan.build_install_plan(with_index(ctx_factory), launcher=False, runtimes=[])
    options = {q["id"]: [o["value"] for o in q["options"]] for q in doc["questions"]}
    assert all(answer in options[question] for question, answer in ci.TURNED_DOWN.items())


def test_the_rows_it_insists_on_are_the_ones_the_real_check_prints():
    """The stand-in prints whatever it is told to, so ask the real check for its names."""
    from installer import cli
    from tests.installer.test_cli import Recorder, make_deps

    _preflight, rows, _healthy = cli._doctor_rows(make_deps(Recorder()))
    names = {ci.CLAUDE_ROW, ci.MAY_BE_UNKNOWN}
    assert ci.CORE_ROWS | names <= {name for name, _ok, _detail in rows}


def test_the_installed_command_takes_every_option_the_script_gives_it(world):
    """The stand-in takes anything, so ask the real parser: a renamed option must show here."""
    from installer import command

    # Fails at the very end, then asks for the bundle, and for the logs when it gets none.
    assert _run(world, "command-stays", BUNDLE="fails") == 1
    asked = _calls(world, "embeddington")
    assert {args[0] for args in asked} == {
        "status",
        "check",
        "update",
        "uninstall",
        "bundle",
        "logs",
    }
    asked += [["install", *args] for args in _calls(world, "installer")]
    for args in asked:
        command._build_parser().parse_args(args)  # exits when it doesn't know one


FAULTS = {
    "no-runtime": "container runtime",
    "somebody-elses": "already",
    "no-release-list": "release",
    "install-fails": "EMB-31",
    "install-waits": "exit code 3: Update every night",
    "not-a-start": "run-started",
    "second-run": "already running (the first may have ended already)",
    "second-rebuilds": "made its Python environment again under the running install",
    "stops-at-once": "the install run stopped at no step yet",
    "never-a-step": "more than 1 seconds; it is at no step yet",
    "no-result": "the install finished, and status holds no result of it",
    "second-elsewhere": "already running",
    "run-stops": "the install run stopped at stack",
    "run-fails": "exit code 1: EMB-35 compose broke",
    "run-never-ends": "more than 1 seconds; it is at receipt: starting",
    "no-receipt": "empty receipt",
    "no-run": "no install run any more; it was at check",
    "other-run": "no install run any more; it was at check",
    "row-red": "stores: empty",
    "row-missing": "stores",
    "row-unknown": "stores: not checked",
    "disk-short": "store disk: a word on the space",
    "preflight-red": "disk",
    "not-registered": "mcp reach",
    "search-empty": "vector_search",
    "search-error": "vector_search",
    "graph-empty": "kg_find_entities",
    "server-dies": "stopped",
    "server-hangs": "stopped",
    "second-copy-installs": "the install of a second copy didn't stop",
    "second-copy-password": "the install of a second copy didn't stop",
    "second-copy-starts": "the start of a second copy didn't stop",
    "second-copy-takes-over": "changed the first one's containers",
    "update-fails": "the update ended with exit code 1",
    "asks-again": "Update every night",
    "update-pulls-nothing": "pull",
    "embed-gone": "no container",
    "embed-restarts": "nothing in it had changed",
    "embed-never-new": "consumer/embed had changed",
    "red-after-update": "stores: empty",
    "old-fails": "`{command} update --yes` ended with exit code 1",
    "old-goes-on": "didn't start again with the new version",
    "old-pulls-nothing": "didn't pull the newer commit",
    "old-unrecorded": "ended and recorded no update",
    "old-recorded-failed": "v0.14.63's update failed: EMB-31",
    "old-loses-data": "stores: lost",
    "nightly-old-fails": ".venv/bin/embeddington-setup --yes` ended with exit code 1",
    "nightly-old-goes-on": "nightly update didn't start again with the new version",
    "nightly-old-pulls-nothing": "nightly update didn't pull the newer commit",
    "nightly-old-unrecorded": "nightly update ended and recorded no update",
    "nightly-old-recorded-failed": "v0.14.63's nightly update failed: EMB-31",
    "data-stays": "consumer_qdrant_storage",
    "clone-stays": "embeddington",
    "command-stays": ".local/bin/embeddington",
    "registration-stays": "Claude Code",
}


@pytest.mark.parametrize(("fault", "said"), FAULTS.items())
def test_each_fault_turns_the_run_red_and_is_named(world, capfd, monkeypatch, fault, said):
    if fault == "server-hangs":
        monkeypatch.setattr(ci, "SEARCH_TIMEOUT", 1)
    if fault in ("run-never-ends", "never-a-step"):
        monkeypatch.setattr(ci, "INSTALL_TIMEOUT", 1)
    assert _run(world, fault) == 1
    failed = [ln for ln in capfd.readouterr().out.splitlines() if ln.startswith("FAIL ")]
    said = said.replace("{command}", str(world.home / ".local/bin/embeddington"))
    assert len(failed) == 1 and said in failed[0]


def test_the_older_version_is_the_one_that_runs_its_update(world, capfd):
    """The clone is put back onto it, on the branch that its pull needs."""
    assert _run(world, "old-pulls-nothing") == 1
    clone = world.home / "embeddington"
    older = _git(world.checkout.parent / "source", "rev-parse", ci.OLDER)
    assert _git(clone, "rev-parse", "HEAD") == older
    assert _git(clone, "rev-parse", "--abbrev-ref", "HEAD@{upstream}") == "origin/main"


def test_the_sentence_it_looks_for_is_the_installers_own():
    assert f'"{ci.STARTS_AGAIN}"' in (ROOT / "installer" / "handover.py").read_text()


def test_a_qdrant_that_answers_without_the_key_turns_it_red(world, capfd):
    (world.state / "open").touch()
    assert _run(world) == 1
    assert "without the key" in capfd.readouterr().out


OTHER_MACHINES = [
    {"GITHUB_ACTIONS": ""},
    {"RUNNER_ENVIRONMENT": "self-hosted"},
    {"RUNNER_ENVIRONMENT": ""},
]


@pytest.mark.parametrize("env", OTHER_MACHINES)
def test_it_refuses_a_machine_that_isnt_thrown_away(world, capfd, env):
    """It deletes embeddington's data at the end. Nothing at all may run on such a machine."""
    assert _run(world, **env) == 1
    assert "throwaway" in capfd.readouterr().out
    assert not (world.state / "calls").exists()


def test_it_refuses_a_home_that_has_an_embeddington(world, capfd):
    (world.home / "embeddington").mkdir()
    assert _run(world) == 1
    assert "already" in capfd.readouterr().out
    assert not _calls(world, "installer")


def test_without_claude_code_the_registration_isnt_asked_for(world):
    (Path(world.env["PATH"].split(":")[0]) / "claude").unlink()
    assert _run(world) == 0


def test_the_script_says_what_it_does_to_someone_who_runs_it_by_hand():
    env = {"PATH": os.defpath, "HOME": "/nonexistent"}
    done = subprocess.run(
        [sys.executable, ROOT / "scripts" / "ci_full_install.py"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert done.returncode == 1 and "throwaway" in textwrap.dedent(done.stdout)


def test_a_mac_gets_more_time(monkeypatch):
    limits = {}
    for platform in ("linux", "darwin"):
        monkeypatch.setattr(sys, "platform", platform)
        spec = importlib.util.spec_from_file_location("ci_on_" + platform, ci.__file__)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        limits[platform] = [getattr(module, n) for n in dir(module) if n.endswith("_TIMEOUT")]
    assert len(limits["linux"]) == 5
    assert limits["darwin"] == [5 * seconds for seconds in limits["linux"]]


# --- a Mac: the nightly update ------------------------------------------------------------

LABEL = "com.github.whiffernet.embeddington.update"
FOREIGN = "0 5 1 1 * /usr/bin/true\n"


@pytest.fixture
def mac(world, monkeypatch):
    """The same machine, taken for a Mac."""
    monkeypatch.setattr(ci, "MAC", True)
    monkeypatch.setattr(ci, "COMMAND_TIMEOUT", 20)
    monkeypatch.setattr(ci, "CRON_WAIT", 5)
    return world


def _failure(capfd):
    out = capfd.readouterr().out
    failed = [ln for ln in out.splitlines() if ln.startswith("FAIL ")]
    assert len(failed) == 1, out
    return failed[0], out


def test_on_linux_crons_job_isnt_tried(world, capfd, monkeypatch):
    monkeypatch.setattr(ci, "MAC", False)
    assert _run(world) == 0
    assert "cron's job isn't tried" in capfd.readouterr().out
    for program in ("crontab", "launchctl", "plutil"):
        assert not _calls(world, program)


def test_a_mac_moves_from_cron_and_launchd_runs_the_update(mac, capfd):
    assert _run(mac) == 0
    out = capfd.readouterr().out
    for name, _step in ci.STEPS:
        assert re.search(rf"^ok   {name} \(", out, re.M)
    uid = os.getuid()
    clone = shlex.quote(str(mac.home / "embeddington"))
    old = (
        f"30 3 * * * PATH=/usr/local/bin:$PATH; cd {clone} && set -a && . consumer/.env && "
        "set +a && .venv/bin/embeddington-setup --yes >> $HOME/embeddington-update.log 2>&1\n"
    )
    asks = f"{FOREIGN}* * * * * /bin/launchctl print gui/{uid} > /dev/null 2>&1; echo $? > "
    probe = (mac.state / "every-minute").read_text()
    assert probe.startswith(asks) and probe.count("\n") == 2
    assert "cron didn't run here" not in out
    assert (mac.state / "crontab-before").read_text() == FOREIGN + old
    assert (mac.state / "crontab").read_text() == FOREIGN
    asked = _calls(mac, "embeddington")
    moving = asked.index(["propose", "schedule-move", "--json"])
    assert asked[moving + 1] == ["approve", "schedule-move-0a1b2c"]
    assert asked[moving + 2][0] == "check"  # after the run that launchd started
    assert ["kickstart", "-p", f"gui/{uid}/{LABEL}"] in _calls(mac, "launchctl")
    assert ["print", f"gui/{uid}/{LABEL}"] in _calls(mac, "launchctl")
    plist = mac.home / "Library/LaunchAgents" / f"{LABEL}.plist"
    assert _calls(mac, "plutil") == [["-lint", str(plist)]]


def test_a_mac_whose_cron_never_runs_goes_on_without_that_check(mac, capfd, monkeypatch):
    monkeypatch.setattr(ci, "CRON_WAIT", 0.05)
    assert _run(mac, "cron-idle") == 0
    assert "cron didn't run here, so whether it sees the desktop login isn't tried" in (
        capfd.readouterr().out
    )
    assert (mac.state / "crontab").read_text() == FOREIGN


def test_crons_answer_is_waited_for_and_an_empty_file_is_none_yet(tmp_path, monkeypatch):
    m = ci.Machine(ROOT, {"PATH": os.defpath}, tmp_path)
    monkeypatch.setattr(m, "run", lambda *_a, **_k: "")
    answer, waited = tmp_path / "seen-by-cron", []

    def sleep(seconds):
        waited.append(seconds)
        answer.write_text("" if len(waited) == 1 else "0\n")

    monkeypatch.setattr(ci.time, "sleep", sleep)
    ci._cron_sees_the_login(m, "gui/501", tmp_path / "crontab")
    assert waited == [ci.ASK_EVERY] * 2


def test_cron_is_given_150_seconds_and_no_more(tmp_path, monkeypatch, capsys):
    m = ci.Machine(ROOT, {"PATH": os.defpath}, tmp_path)
    monkeypatch.setattr(m, "run", lambda *_a, **_k: "")
    now = [1000.0]
    monkeypatch.setattr(ci, "ASK_EVERY", 40)
    monkeypatch.setattr(ci.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ci.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    ci._cron_sees_the_login(m, "gui/501", tmp_path / "crontab")
    assert now[0] == 1150 and "cron didn't run here" in capsys.readouterr().out


NIGHTLY_FAULTS = {
    "no-desktop": "nobody is logged in on this Mac's desktop, so launchd can't be tried",
    "cron-blind": "a run that cron starts can't see the desktop login, so an older Mac is never "
    "offered the move",
    "approve-fails": "exit code 3",
    "no-plist": "the agent's file isn't there",
    "plist-refused": "plutil -lint",
    "wrong-time": "not at 03:30",
    "not-loaded": "launchd has no job",
    "foreign-line-gone": "the crontab line that isn't embeddington's is gone",
    "old-line-left": "the old crontab line is still there",
    "kickstart-fails": "kickstart",
    "run-never-starts": "didn't end in",
    "run-hangs": "didn't end in",
    "dies-early": "ended before it recorded anything",
    "history-not-ok": "failed: EMB-31",
    "history-install": 'recorded as "install"',
    "history-garbled": "history.jsonl isn't JSON",
    "record-unchanged": "recorded no update",
    "record-garbled": "last_update isn't JSON",
    "pull-failed": "couldn't pull the new code",
    "crontab-refused": "couldn't read the crontab (EMB-62)",
    "late-log": "couldn't read the crontab (EMB-62)",
}
# Those where the run got as far as the launchd job: the log's end is shown.
RUN_FAULTS = list(NIGHTLY_FAULTS)[list(NIGHTLY_FAULTS).index("run-never-starts") :]


@pytest.mark.parametrize(("fault", "said"), NIGHTLY_FAULTS.items())
def test_each_way_the_nightly_update_can_be_wrong_is_named(mac, capfd, monkeypatch, fault, said):
    if fault in ("run-never-starts", "run-hangs"):
        monkeypatch.setattr(ci, "COMMAND_TIMEOUT", 1)
    if fault == "dies-early":
        monkeypatch.setattr(ci, "COMMAND_TIMEOUT", 10)
    start = time.monotonic()
    if fault in ("run-never-starts", "run-hangs"):
        (mac.home / "embeddington-update.log").write_text(
            "".join(f"nightly line {n};\n" for n in range(100))
        )
    assert _run(mac, fault) == 1
    took = time.monotonic() - start
    failed, out = _failure(capfd)
    assert failed.startswith("FAIL nightly: ") and said in failed
    if fault == "dies-early":
        assert took < 10  # a run that is over isn't waited for until the limit
    if fault == "no-desktop":
        assert not _calls(mac, "crontab")
    if fault == "run-hangs":
        assert "-- the end of" in out
    elif fault in RUN_FAULTS:
        assert "nightly line 99;" in out and "nightly line 65;" in out
        assert "nightly line 55;" not in out
    else:
        assert "nightly line" not in out


@pytest.mark.parametrize(
    "fault, said", [("agent-stays", f"{LABEL}.plist"), ("job-stays", "launchd job")]
)
def test_an_uninstall_that_leaves_the_agent_turns_a_mac_red(mac, capfd, fault, said):
    assert _run(mac, fault) == 1
    failed, _out = _failure(capfd)
    assert failed.startswith("FAIL uninstall: the uninstall left: ") and said in failed


def test_a_run_without_a_process_id_is_waited_for_by_its_history(mac, capfd):
    assert _run(mac, "no-pid") == 0


def test_no_secret_of_the_clone_reaches_the_jobs_log(mac, capfd):
    assert _run(mac, "crontab-refused") == 1
    out = capfd.readouterr().out
    assert "CANARY" not in out
    for line in ("using *** now;", "and *** now;", "token *** now;", "bind visible-value now;"):
        assert line in out


def test_the_macs_programs_get_a_short_time_limit(mac, monkeypatch):
    limits, real = {}, ci.Machine.run

    def noted(self, *cmd, **kw):
        limits.setdefault(str(cmd[0]), set()).add(kw.get("timeout"))
        return real(self, *cmd, **kw)

    monkeypatch.setattr(ci.Machine, "run", noted)
    assert _run(mac) == 0
    for program in ("crontab", "launchctl", "plutil"):
        assert limits[program] == {ci.QUICK_TIMEOUT}


def test_it_judges_the_records_the_installer_writes(tmp_path):
    """The stand-in's records are made up, so have the installer's own code write them."""
    from datetime import datetime, timezone

    from installer import update_record
    from installer.engine import history
    from installer.runner import RunResult

    env = {"HOME": str(tmp_path), "PATH": os.defpath}
    m = ci.Machine(ROOT, env, tmp_path)
    state = ci._state_dir(m)
    state.mkdir(parents=True)

    def write(ok, pull_ok):
        now = datetime.now(timezone.utc)
        history.record(
            state,
            flow="update",
            ok=ok,
            code=None if ok else "EMB-31",
            started=now,
            finished=now,
            actor="an unattended run",
            points=None,
            entities=None,
        )
        update_record.record_update(
            ROOT,
            "none",
            lambda *_a, **_k: RunResult(0, "v1", ""),
            pull_ok=pull_ok,
            env=env,
            home=tmp_path,
        )

    write(True, True)
    ci._judge_run(m, None)
    write(False, True)
    with pytest.raises(ci.Wrong, match="failed: EMB-31"):
        ci._judge_run(m, None)
    write(True, False)
    with pytest.raises(ci.Wrong, match="couldn't pull"):
        ci._judge_run(m, None)


def test_the_names_it_looks_for_are_the_installers_own():
    from installer import launchd, update_record
    from installer.engine import history

    assert ci.LABEL == launchd.LABEL
    assert (ci.RECORD_NAME, ci.HISTORY_NAME) == (update_record.RECORD_NAME, history.NAME)


def test_the_real_parser_and_documents_fit_the_move(
    machine,  # noqa: F811
    capfd,
):
    from installer import command

    command._build_parser().parse_args(["propose", "schedule-move", "--json"])
    command._build_parser().parse_args(["approve", "schedule-move-0a1b2c"])
    m = machine()
    code, doc = run_json(["propose", "path-entry", "--json"], m.deps, capfd)[:2]
    assert code == 3 and doc["proposal"]["id"].startswith("path-entry-")


# --- answering at a terminal --------------------------------------------------------------

ASKS_A_TERMINAL = """
import sys
if not all(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)):
    sys.exit(9)
print("Apply this change?", end=" ", flush=True)
said = input()
print("got", repr(said), file=sys.stderr)
"""


def _plain(tmp_path):
    return ci.Machine(ROOT, {"HOME": str(tmp_path), "PATH": os.defpath}, tmp_path)


def test_answer_types_at_a_command_that_asks_only_a_terminal(tmp_path, capfd):
    said = _plain(tmp_path).answer("y", sys.executable, "-c", ASKS_A_TERMINAL)
    assert "Apply this change?" in said and "got 'y'" in said
    assert "got 'y'" in capfd.readouterr().out  # the job's log has it too


def test_answer_fails_as_run_does(tmp_path):
    m = _plain(tmp_path)
    with pytest.raises(ci.Wrong, match="(?s)exit code 4: .*not today"):
        m.answer("y", sys.executable, "-c", "print('not today'); raise SystemExit(4)")
    with pytest.raises(ci.Wrong, match="didn't start"):
        m.answer("y", tmp_path / "no-such-program")


def test_answer_never_waits_longer_than_its_limit(tmp_path):
    began = time.monotonic()
    with pytest.raises(ci.Wrong, match="took more than 1 seconds"):
        _plain(tmp_path).answer("y", sys.executable, "-c", "import time; time.sleep(30)", timeout=1)
    assert time.monotonic() - began < 10


def test_answer_shows_what_was_said_before_it_ran_out_of_time(tmp_path, capfd):
    code = "import time; print('half a ' + 'question', flush=True); time.sleep(30)"
    with pytest.raises(ci.Wrong, match="took more than"):
        _plain(tmp_path).answer("y", sys.executable, "-c", code, timeout=1)
    assert "half a question" in capfd.readouterr().out


def test_answer_ends_with_its_command_though_a_child_holds_the_terminal(tmp_path):
    code = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'])\n"
        "print('done')\n"
    )
    began = time.monotonic()
    assert "done" in _plain(tmp_path).answer("y", sys.executable, "-c", code)
    assert time.monotonic() - began < 4
