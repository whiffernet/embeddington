"""The status document under time limits: what hangs ends, and is said to be unknown (#203).

The real step functions run here. Only the programs and the two stores' servers are played.
"""

import json
from pathlib import Path

import pytest

from installer import cli, mcp_env, network_access, state, status, update_record
from installer.engine import bundle, reading
from installer.runner import RunResult
from tests.installer.conftest import Hangs, StoreWire


@pytest.fixture
def machine(ctx_factory, tmp_path, monkeypatch):
    """A healthy install on this fake machine: ``machine(*hung)`` gives its context and its run."""
    home, repo = tmp_path / "home", tmp_path / "repo"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr("sys.platform", "linux")
    (repo / "consumer").mkdir(parents=True)
    (repo / "consumer" / ".env").write_text(
        f"ARANGO_ROOT_PASSWORD=pw\n{network_access.BIND_KEY}={network_access.THIS_COMPUTER}\n"
    )
    python = mcp_env.mcp_python(repo)
    python.parent.mkdir(parents=True)
    python.write_text("")
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text("")
    claude.chmod(0o755)
    ports = {"Publishers": [{"URL": "127.0.0.1", "PublishedPort": 6333}]}
    said = {
        "docker info": "Server:\n",
        "docker compose ps --services": "qdrant\narango\nembed\n",
        "docker compose ps --format json": json.dumps(ports),
        "claude mcp get": f"embeddington:\n  Scope: User config\n  Command: {python}\n"
        "  Status: ✔ Connected\n",
        "crontab -l": "0 6 * * * embeddington-consume\n",
        f"git -C {repo} describe": "v1.2.3\n",
    }

    def run(cmd, **_how):
        text = " ".join(map(str, cmd))
        return RunResult(0, next((said[k] for k in said if text.startswith(k)), ""), "")

    def make(*hung):
        ran = Hangs(run, *hung)
        env = {"PATH": str(claude.parent), "EMBEDDINGTON_HOME": str(tmp_path / "state")}
        return ctx_factory(run=ran, env=env), ran

    return make


def leaves(doc, at=""):
    """A document as ``{"stack.docker": "running", ...}``; a list counts as one value."""
    if not isinstance(doc, dict):
        return {at: doc}
    found = {}
    for key, value in doc.items():
        found |= leaves(value, f"{at}.{key}".lstrip("."))
    return found


def changed(doc, healthy):
    """What ``doc`` says that the healthy install's document doesn't."""
    before = leaves(healthy)
    return {key: value for key, value in leaves(doc).items() if before.get(key, "-") != value}


NO_RUNTIME = {
    "stack.docker": "not answering",
    **{f"stack.{name}": "unknown" for name in ("qdrant", "arango", "embed")},
    "stack.stores_populated": None,
    "stack.network_open": None,
    "fix": ["Start Docker, then run: embeddington start"],
}
NO_CONTAINERS = {k: v for k, v in NO_RUNTIME.items() if k not in ("stack.docker", "fix")}
NO_CLAUDE = {
    "claude.code": "unknown",
    "claude.code_connected": None,
    "claude.mcp_python_ok": None,
}


@pytest.mark.parametrize(
    ("hung", "says", "section", "code", "who"),
    [
        ("docker info", NO_RUNTIME, "stack", "EMB-21", "The container runtime didn't answer "
         "within 30 seconds (docker info)."),
        ("docker compose ps", NO_CONTAINERS, "stack", "EMB-21", "The container runtime didn't "
         "answer within 20 seconds (docker compose ps)."),
        ("claude", NO_CLAUDE, "claude", "EMB-52", "Claude Code didn't answer within 30 seconds "
         "(claude mcp get embeddington-local)."),
        ("crontab", {"updates.schedule": "unknown"}, "updates", "EMB-62", "Your crontab couldn't "
         "be read within 30 seconds."),
        ("git", {"version": "unknown"}, "updates", "EMB-99", "git didn't answer within 30 "
         "seconds."),
    ],
)  # fmt: skip
def test_a_program_that_hangs_is_unknown_and_nothing_else_changes(
    machine, monkeypatch, hung, says, section, code, who
):
    StoreWire(monkeypatch)
    ctx, _run = machine()
    healthy = bundle.status_document(ctx)
    assert healthy["claude"]["code"] == "registered" and healthy["fix"] == []
    assert healthy["updates"]["schedule"] == "cron 06:00" and healthy["version"] == "v1.2.3"

    ctx, run = machine(hung)
    late = reading.Reading(ctx)
    assert changed(bundle._read_status(late), healthy) == says
    assert set(late.unavailable) == {section}
    card = late.unavailable[section]
    assert (card["code"], card["summary"]) == (code, who)
    assert "try again" in card["fix"]

    run.hung = ()
    assert bundle.status_document(ctx) == healthy  # the next reading asks again


@pytest.mark.parametrize("hung", ["Qdrant", "ArangoDB"])
def test_a_store_that_hangs_leaves_only_the_contents_unknown(machine, monkeypatch, hung):
    wire = StoreWire(monkeypatch)
    ctx, _run = machine()
    healthy = bundle.status_document(ctx)
    assert healthy["stack"]["stores_populated"] is True

    wire.hung, wire.asked = {hung}, []
    late = reading.Reading(ctx)
    assert changed(bundle._read_status(late), healthy) == {"stack.stores_populated": None}
    assert late.unavailable["stack"]["summary"] == f"{hung} didn't answer within 60 seconds."
    assert wire.asked.count((hung, 60)) == 1


def test_the_card_is_about_what_ran_out_first(machine, monkeypatch):
    """With the runtime stuck the stores don't answer either; the runtime is what to look at."""
    StoreWire(monkeypatch, "Qdrant", "ArangoDB")
    ctx, _run = machine("docker")
    late = reading.Reading(ctx)
    bundle._read_status(late)
    assert "docker info" in late.unavailable["stack"]["summary"]


def test_git_that_hangs_while_new_code_is_stuck_claims_no_edits(machine, monkeypatch):
    StoreWire(monkeypatch)
    stuck = {"at": "2026-12-05T00:00:00Z", "pull": "failed"}
    monkeypatch.setattr(update_record, "read_record", lambda *_, **__: stuck)
    ctx, _run = machine("git")
    doc = bundle.status_document(ctx)
    assert doc["updates"]["code_stuck"] == "other"
    assert [line for line in doc["fix"] if "new code" in line] == [
        "The last update couldn't bring new code. To try again, run: embeddington update"
    ]


def test_every_command_of_the_status_has_a_limit_and_takes_its_children_along(machine, monkeypatch):
    StoreWire(monkeypatch)
    stuck = {"at": "2026-12-05T00:00:00Z", "pull": "failed"}
    monkeypatch.setattr(update_record, "read_record", lambda *_, **__: stuck)
    ctx, run = machine()
    bundle.status_document(ctx)
    asked = {cmd.split()[0].rpartition("/")[2] for cmd, _limit, _own in run.calls}
    assert asked == {"docker", "claude", "crontab", "git", "python"}
    assert {cmd: limit for cmd, limit, _own in run.calls if not limit or limit > 30} == {}
    assert all(own for _cmd, _limit, own in run.calls)


def test_the_flows_give_their_steps_no_limit(machine, monkeypatch):
    """An install must wait for a slow runtime, not take it for one that isn't there."""
    wire = StoreWire(monkeypatch)
    ctx, run = machine()
    args = type("Args", (), {"yes": True})()
    found = cli._production_deps(ctx.repo_root, args, ctx.run)["detect_state"](None)
    assert isinstance(found, state.InstallState) and found.stores_populated
    limits = {" ".join(cmd.split()[:2]): (limit, own) for cmd, limit, own in run.calls}
    assert limits["docker info"] == limits["claude mcp"] == (None, False)
    assert {(store, limit) for store, limit in wire.asked if limit > 5} == {
        ("Qdrant", 300),
        ("ArangoDB", 1800),
    }


def test_status_in_a_terminal_reads_as_before(machine, monkeypatch):
    StoreWire(monkeypatch)
    ctx, _run = machine()
    args = type("Args", (), {"yes": False})()
    deps = cli._production_deps(ctx.repo_root, args, ctx.run)
    where = {"env": ctx.env, "home": ctx.home, "platform": "linux"}
    direct = status.collect_status(deps, run=ctx.run, repo_root=ctx.repo_root, **where)
    assert direct == bundle.status_document(ctx)
