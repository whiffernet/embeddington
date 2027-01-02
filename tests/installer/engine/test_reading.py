"""The status document under time limits: what hangs ends, and is said to be unknown (#203).

The real step functions run here. Only the programs and the two stores' servers are played.
"""

import dataclasses
import json
from pathlib import Path

import pytest

from installer import (
    cli,
    command,
    mcp_env,
    network_access,
    runner,
    state,
    update_record,
    windows_side,
)
from installer.engine import (
    bundle,
    changes,
    code_news,
    context,
    findings,
    metrics,
    pending,
    plan,
    reading,
    settings,
    verbs,
)
from installer.engine.context import EngineContext
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun, Hangs, StoreWire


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


NO_CONTAINERS = {
    **{f"stack.{name}": "unknown" for name in ("qdrant", "arango", "embed")},
    "stack.stores_populated": None,
    "stack.network_open": None,
}
NO_CLAUDE = {
    "claude.code": "unknown",
    "claude.code_connected": None,
    "claude.mcp_python_ok": None,
}


@pytest.mark.parametrize(
    ("hung", "says", "section", "code", "who"),
    [
        ("docker info", {"stack.docker": "unknown", **NO_CONTAINERS}, "stack", "EMB-21",
         "The container runtime didn't answer within 30 seconds (docker info)."),
        ("docker compose ps", NO_CONTAINERS, "stack", "EMB-21",
         "The container runtime didn't answer within 20 seconds (docker compose ps)."),
        ("claude", NO_CLAUDE, "claude", "EMB-52",
         "Claude Code didn't answer within 30 seconds (claude mcp get embeddington-local)."),
        ("crontab", {"updates.schedule": "unknown"}, "updates", "EMB-62",
         "Your crontab couldn't be read within 30 seconds."),
        ("git", {"version": "unknown"}, "updates", "EMB-99",
         "git didn't answer within 30 seconds."),
    ],
)  # fmt: skip
def test_a_program_that_hangs_is_unknown_and_nothing_else_changes(
    machine, monkeypatch, hung, says, section, code, who
):
    """Unknown isn't missing: ``fix`` stays empty, so nothing is offered as if it weren't there."""
    wire = StoreWire(monkeypatch)
    ctx, _run = machine()
    healthy = bundle.status_document(ctx)
    assert healthy["claude"]["code"] == "registered" and healthy["fix"] == []
    assert healthy["updates"]["schedule"] == "cron 06:00" and healthy["version"] == "v1.2.3"
    assert "unavailable" not in healthy

    wire.asked.clear()
    ctx, run = machine(hung)
    doc = bundle.status_document(ctx)
    cards = doc.pop("unavailable")
    assert changed(doc, healthy) == says and doc["schema"] == 1
    assert set(cards) == {section}
    assert (cards[section]["code"], cards[section]["summary"]) == (code, who)
    assert "try again" in cards[section]["fix"]
    # One wait for one program, and none for stores whose answer couldn't be shown.
    program = hung.split()[0]
    asked = [cmd for cmd, _limit, _own in run.calls if cmd.split()[0] == program]
    assert [cmd.startswith(hung) for cmd in asked] == [False] * (len(asked) - 1) + [True]
    assert any(limit == 60 for _store, limit in wire.asked) is (section != "stack")

    run.hung = ()
    assert bundle.status_document(ctx) == healthy  # the next reading asks again


@pytest.mark.parametrize("line", [True, False], ids=["an old cron line", "no cron line"])
@pytest.mark.parametrize("first", [bundle.status_document, metrics.collect])
def test_a_powershell_that_still_hangs_keeps_its_card(machine, monkeypatch, first, line):
    """A refresh doesn't wait for it again, and says all the same that Windows didn't answer.

    Whoever waited for it: the metrics only ask for the free space.
    """
    StoreWire(monkeypatch)
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-24.04")
    ctx, run = machine(windows_side.POWERSHELL)
    ctx, answers = dataclasses.replace(ctx, platform="wsl2"), run.run
    run.run = lambda cmd, **how: (
        RunResult(1, "", "no crontab") if cmd[0] == "crontab" and not line else answers(cmd, **how)
    )
    first(ctx)
    for _ in range(2):
        doc = bundle.status_document(ctx)
        assert doc["updates"]["schedule"] == ("cron 06:00" if line else "unknown")
        card = doc["unavailable"]["updates"]
        assert card["code"] == "EMB-62"
        assert "Task Scheduler didn't answer within 30 seconds" in card["summary"]
    assert sum("powershell.exe" in cmd for cmd, _limit, _own in run.calls) == 1


@pytest.mark.parametrize("hung", ["Qdrant", "ArangoDB"])
def test_a_store_that_hangs_leaves_only_the_contents_unknown(machine, monkeypatch, hung):
    wire = StoreWire(monkeypatch)
    ctx, _run = machine()
    healthy = bundle.status_document(ctx)
    assert healthy["stack"]["stores_populated"] is True

    wire.hung, wire.asked = {"Qdrant", "ArangoDB"} if hung == "Qdrant" else {hung}, []
    doc = bundle.status_document(ctx)
    card = doc.pop("unavailable")["stack"]
    assert changed(doc, healthy) == {"stack.stores_populated": None}
    assert card["summary"] == f"{hung} didn't answer within 60 seconds."
    waits = [store for store, limit in wire.asked if limit == 60 and store in wire.hung]
    assert waits == [hung]  # after the first wait the other store isn't asked


def test_a_runtime_that_is_stopped_is_still_told_to_start(machine, monkeypatch):
    """It answers at once that it can't be reached. A slow store changes nothing about that."""
    StoreWire(monkeypatch, "Qdrant")
    ctx, run = machine()
    answers = run.run
    run.run = lambda cmd, **how: (
        RunResult(1, "", "no daemon") if cmd[:2] == ["docker", "info"] else answers(cmd, **how)
    )
    doc = bundle.status_document(ctx)
    assert doc["stack"]["docker"] == "not answering"
    assert doc["fix"] == ["Start Docker, then run: embeddington start"]
    assert "Qdrant" in doc["unavailable"]["stack"]["summary"]


def test_git_that_hangs_while_new_code_is_stuck_gives_no_reason(machine, monkeypatch):
    """The last update brought no code: that is known. Whose fault it was isn't."""
    StoreWire(monkeypatch)
    stuck = {"at": "2026-12-05T00:00:00Z", "pull": "failed"}
    monkeypatch.setattr(update_record, "read_record", lambda *_, **__: stuck)
    ctx, _run = machine("git")
    doc = bundle.status_document(ctx)
    assert doc["updates"]["code_stuck"] == "unknown"
    assert [line for line in doc["fix"] if "new code" in line] == [
        "The last update couldn't bring new code. To see why, run: embeddington news"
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


# ---- the commands that print the document ------------------------------------------------


@pytest.fixture
def commands(machine, monkeypatch, capsys):
    """``commands(argv, *hung)`` runs ``embeddington`` here: what it printed, and its run."""
    StoreWire(monkeypatch)
    monkeypatch.setattr(cli, "main", lambda *_, **__: 0)  # the update or start itself

    def go(argv, *hung):
        ctx, run = machine(*hung)
        monkeypatch.setattr(EngineContext, "production", classmethod(lambda *_, **__: ctx))
        monkeypatch.setattr(runner, "run", run)  # nothing here may ask the real computer
        monkeypatch.setattr(cli, "_repo_root", lambda: ctx.repo_root)
        code = command.main(argv)
        assert code == 0
        return capsys.readouterr().out, run

    return go


@pytest.mark.parametrize(
    "argv", [["status", "--json"], ["stop", "--json"], ["start", "--json"], ["update", "--json"]]
)
def test_every_command_prints_the_apps_document(commands, machine, argv):
    printed, run = commands(argv, "claude")
    doc = json.loads(printed)
    assert doc.get("status", doc) == bundle.status_document(machine("claude")[0])
    assert set(doc.get("status", doc)["unavailable"]) == {"claude"}
    # What does something has no limit: stopping the containers may take a while.
    assert [cmd for cmd, limit, _own in run.calls if limit is None] == (
        ["docker compose stop"] if argv[0] == "stop" else []
    )


def test_status_in_a_terminal_says_what_did_not_answer_and_what_to_do(commands):
    printed = " ".join(commands(["status"], "crontab")[0].split())
    assert "Schedule: unknown" in printed and "not scheduled" not in printed
    assert "Your crontab couldn't be read within 30 seconds. It may only be busy" in printed
    assert "run `crontab -l` in a terminal" in printed
    assert "couldn't be read within" not in commands(["status"])[0]


def test_a_reader_that_has_left_asks_nothing(ctx_factory):
    ran = FakeRun()
    reader = reading.Reader()
    ctx = reader.context(ctx_factory(run=ran))
    ctx.go_on()
    ctx.run(["crontab", "-l"])
    assert [call["own_session"] for call in ran.calls] == [True]
    reader.leave()
    for ask in (lambda: ctx.run(["true"]), lambda: ctx.http_get("http://x"), ctx.go_on):
        with pytest.raises(reading.Left):
            ask()
    assert len(ran.calls) == 1


@pytest.mark.parametrize("read", [bundle.status_document, metrics.collect])
def test_a_reader_that_left_during_a_store_call_makes_no_other(machine, monkeypatch, read):
    """A call to a store can't be ended, so the one that is going has to be the last."""
    wire = StoreWire(monkeypatch)
    read(machine()[0])
    whole = [store for store, _limit in wire.asked]
    assert set(whole) == {"Qdrant", "ArangoDB"}
    reader = reading.Reader()

    class Asked(list):
        def append(self, request):
            super().append(request)
            if len(self) == whole.index("ArangoDB"):  # Qdrant is asked its last question
                reader.leave()

    wire.asked = Asked()
    with pytest.raises(reading.Left):
        read(reader.context(machine()[0]))
    assert {store for store, _limit in wire.asked} == {"Qdrant"}


# ---- the settings, the news, the plan and the first look -------------------------------

CRONTAB_LATE = "Your crontab couldn't be read within 30 seconds."


def test_settings_say_which_values_are_unknown_when_the_crontab_hangs(machine):
    healthy = {v.key: v for v in settings.view(machine()[0])}
    ctx, run = machine("crontab")
    shown = {v.key: v for v in settings.view(ctx)}
    late = {key for key, v in shown.items() if v != healthy[key]}
    assert late == {"updates.enabled", "updates.time"}
    assert {(shown[k].value, shown[k].source, shown[k].evidence) for k in late} == {
        ("unknown", "unknown", CRONTAB_LATE)
    }
    assert [cmd for cmd, *_ in run.calls].count("crontab -l") == 1  # nobody waits twice


@pytest.mark.parametrize(
    ("read", "hung", "code", "says"),
    [
        (code_news.look, "git", "EMB-99", "git didn't answer within 30 seconds."),
        (lambda ctx: plan.build_install_plan(ctx, launcher=False), "crontab", "EMB-62",
         CRONTAB_LATE),
    ],
    ids=["news", "plan"],
)  # fmt: skip
def test_a_document_that_cant_do_without_an_answer_says_what_did_not_come(
    machine, monkeypatch, read, hung, code, says
):
    monkeypatch.setattr(plan, "_existing_install", lambda _findings: True)
    ctx, run = machine(hung)
    with pytest.raises(SetupError) as late:
        read(ctx)
    assert (late.value.code, late.value.friendly) == (code, says)
    assert all(own for cmd, limit, own in run.calls if cmd.startswith(hung))


def test_a_git_that_hangs_costs_the_first_look_only_its_version(machine, monkeypatch):
    ctx, _run = machine()
    monkeypatch.setattr(findings, "find_runtimes", lambda _ctx: [])
    ctx = dataclasses.replace(
        ctx,
        which=lambda name: "/bin/git" if name == "git" else None,
        run=Hangs(lambda *_a, **_k: RunResult(0, "", ""), "/bin/git"),
    )
    [git] = [f for f in findings.collect_findings(ctx) if f.key == "git"]
    assert (git.state, git.value) == (findings.WARN, "didn't answer in time")


def test_whatever_a_reader_reads_has_a_limit(ctx_factory):
    ran = FakeRun()
    ctx = reading.Reader().context(ctx_factory(run=ran))
    ctx.run(["crontab", "-l"])
    ctx.run(["docker", "system", "df"], timeout=120)
    assert [call["timeout"] for call in ran.calls] == [reading.COMMAND_SECONDS, 120]


def test_the_plan_of_a_run_waits_for_a_slow_crontab(machine, monkeypatch):
    """A Mac may be asking the person whether the terminal may read it."""
    monkeypatch.setattr(plan, "_existing_install", lambda _findings: True)
    ctx, run = machine()
    args = type("Args", (), {"answers": None, "answer": ["mode=repair"]})()
    verbs._checked_answers(args, ctx)
    limits = [(limit, own) for cmd, limit, own in run.calls if cmd == "crontab -l"]
    assert limits and set(limits) == {(None, False)}


@pytest.mark.parametrize(
    ("cmd", "says"),
    [
        (["launchctl", "print", "gui/501"], "launchctl didn't answer within 9 seconds."),
        (["/usr/bin/security", "find-certificate"], "security didn't answer within 9 seconds."),
        (["/opt/bin/docker", "info"],
         "The container runtime didn't answer within 9 seconds (docker info)."),
    ],
)  # fmt: skip
def test_whatever_ran_out_of_time_is_named(cmd, says):
    assert reading.ran_out(runner.TimeoutExpired(cmd, 9)).friendly == says


def test_a_change_that_is_looked_at_again_has_a_limit_and_its_applying_has_none(
    ctx_factory, monkeypatch
):
    ran = FakeRun()
    ctx = ctx_factory(run=ran, interactive=True)
    done = []

    class Change:
        def is_done(self, _ctx, _params):
            return bool(done)

        def preview(self, ctx, _params):
            ctx.run(["crontab", "-l"])
            return changes.Preview("A change", [], [], [], None, "Take it back.")

        def apply(self, ctx, _params):
            ctx.run(["crontab", "new"])
            done.append(True)
            return "changed"

    monkeypatch.setitem(changes.REGISTRY, "a-change", Change())
    waiting = pending.propose(ctx, "a-change", {}, why="")
    prepared = pending.prepare_approval(ctx, waiting.id)
    ran.calls.clear()
    assert pending.apply_prepared(ctx, prepared).status == "applied"
    assert [(c["cmd"][1], c["timeout"]) for c in ran.calls] == [("-l", 30), ("new", None)]
