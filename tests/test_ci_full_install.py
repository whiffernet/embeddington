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
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from tests.installer.engine.conftest import ctx_factory  # noqa: F401 - a fixture

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "ci_full_install", ROOT / "scripts" / "ci_full_install.py"
)
ci = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci)

ON_A_RUNNER = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}

# One program plays them all; FAULT names what goes wrong, WORLD is where it keeps its state.
STAND_IN = r"""#!{python}
import json, os, pathlib, shutil, subprocess, sys
fault, world = os.environ.get("FAULT", ""), pathlib.Path(os.environ["WORLD"])
home = pathlib.Path(os.environ["HOME"]); clone = home / "embeddington"
me, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
with open(world / "calls", "a") as calls:
    calls.write(json.dumps([me, *args]) + "\n")
stack = world / "stack"

def say(doc, rc=0):
    print(json.dumps(doc)); sys.exit(rc)

if me == "docker":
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
elif me == "claude":
    sys.exit(0 if (world / "registered").exists() else 1)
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
    if fault == "install-fails":
        say({{"kind": "install-result", "error": {{"code": "EMB-31", "summary": "compose"}}}}, 1)
    if ("path_entry" in answers) != (fault == "not-on-path"):
        say({{"kind": "install-result", "error": {{"code": "EMB-73", "summary": "answers"}}}}, 1)
    if fault == "install-waits":
        say({{"kind": "install-result", "pending": ["schedule"]}}, 3)
    subprocess.run(["git", "clone", "-q", os.environ["EMBEDDINGTON_CLONE_URL"], clone], check=True)
    for place in (clone / ".venv/bin/embeddington", home / ".local/bin/embeddington",
                  clone / "mcp/run-server"):
        place.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(__file__, place); place.chmod(0o755)
    stack.touch(); (world / "registered").touch()
    say({{"kind": "install-result"}})
elif me == "embeddington":
    updated = (world / "updated").exists()
    if args[0] == "check":
        rows = [{{"name": n, "ok": True, "detail": ""}} for n in
                ("consumer/.env", "containers", "embed", "stores", "cursor", "mcp deps",
                 "mcp tools")]
        reach = shutil.which("claude") is not None and fault != "not-registered"
        rows.append({{"name": "mcp reach", "ok": reach, "detail": "this clone only"}})
        if fault == "row-red" or (fault == "red-after-update" and updated):
            rows[3].update(ok=False, detail="empty")
        if fault == "row-missing":
            del rows[3]
        preflight = [{{"name": "disk", "ok": fault != "preflight-red", "detail": ""}}]
        say({{"healthy": True, "preflight": preflight, "rows": rows}})
    if args[0] == "update":
        if fault != "update-pulls-nothing":
            subprocess.run(["git", "-C", clone, "pull", "-q", "--ff-only"], check=True)
        (world / "updated").touch()
        if fault == "asks-again":
            waiting = [{{"id": "schedule-install-1", "title": "Update every night"}}]
            say({{"kind": "update-result", "pending": waiting}}, 3)
        say({{"kind": "update-result", "pending": []}}, 1 if fault == "update-fails" else 0)
    if args[0] == "uninstall":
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
            import time; time.sleep(60)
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
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{source}", checkout)
    _git(checkout, "checkout", "-q", "--detach")
    _git(checkout, "branch", "-q", "-D", "feature")
    tool.parent.mkdir()
    for name in ("installer", "docker", "claude"):
        (tool.parent / name).write_text(STAND_IN.format(python=sys.executable))
        (tool.parent / name).chmod(0o755)
    home, state = tmp_path / "home", tmp_path / "state"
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
    env = {"HOME": str(home), "WORLD": str(state), "PATH": f"{tool.parent}:{os.defpath}"}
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
    assert mine == ["check", "update", "check", "update", "check", "uninstall"]
    assert _calls(world, "embeddington")[-1] == ["uninstall", "--yes", "--really-delete-data"]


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
    assert ci.CORE_ROWS | {ci.CLAUDE_ROW} <= {name for name, _ok, _detail in rows}


def test_the_installed_command_takes_every_option_the_script_gives_it(world):
    """The stand-in takes anything, so ask the real parser: a renamed option must show here."""
    from installer import command

    assert _run(world, "command-stays") == 1  # fails at the very end, then asks for the logs
    asked = _calls(world, "embeddington")
    assert {args[0] for args in asked} == {"check", "update", "uninstall", "logs"}
    asked += [["install", *args] for args in _calls(world, "installer")]
    for args in asked:
        command._build_parser().parse_args(args)  # exits when it doesn't know one


FAULTS = {
    "no-runtime": "container runtime",
    "somebody-elses": "already",
    "no-release-list": "release",
    "install-fails": "EMB-31",
    "install-waits": "exit code 3",
    "row-red": "stores: empty",
    "row-missing": "stores",
    "preflight-red": "disk",
    "not-registered": "mcp reach",
    "search-empty": "vector_search",
    "search-error": "vector_search",
    "graph-empty": "kg_find_entities",
    "server-dies": "stopped",
    "server-hangs": "stopped",
    "update-fails": "exit code 1",
    "asks-again": "Update every night",
    "update-pulls-nothing": "pull",
    "embed-gone": "no container",
    "embed-restarts": "nothing in it had changed",
    "embed-never-new": "consumer/embed had changed",
    "red-after-update": "stores: empty",
    "data-stays": "consumer_qdrant_storage",
    "clone-stays": "embeddington",
    "command-stays": ".local/bin/embeddington",
    "registration-stays": "Claude Code",
}


@pytest.mark.parametrize(("fault", "said"), FAULTS.items())
def test_each_fault_turns_the_run_red_and_is_named(world, capfd, monkeypatch, fault, said):
    if fault == "server-hangs":
        monkeypatch.setattr(ci, "SEARCH_TIMEOUT", 1)
    assert _run(world, fault) == 1
    failed = [ln for ln in capfd.readouterr().out.splitlines() if ln.startswith("FAIL ")]
    assert len(failed) == 1 and said in failed[0]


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
    assert len(limits["linux"]) == 4
    assert limits["darwin"] == [5 * seconds for seconds in limits["linux"]]
