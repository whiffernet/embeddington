"""Runtime ranking and findings: the runtime that answers wins, evidence stays small."""

import dataclasses
import json
import subprocess
from pathlib import Path

import pytest

from consumer import state_paths
from consumer.releases import state as release_state
from installer.docker_probe import Runtime, find_runtimes, rank_runtimes
from installer.engine import findings
from installer.runner import RunResult
from tests.installer.conftest import FakeRun

WORDS = {"OK", "WARN", "MISSING", "NOT RUNNING", "NOT SUPPORTED"}
ORB = "~/.orbstack/bin/docker"
DESKTOP = "/usr/local/bin/docker"


class Docker(FakeRun):
    """Answers docker probes from a table: {binary: {context: info result}}."""

    def __init__(self, table, current=None, compose="2.29.0"):
        super().__init__()
        self.table, self.current, self.compose = table, current or {}, compose

    def __call__(self, cmd, **kw):
        super().__call__(cmd, **kw)
        binary, rest = cmd[0], cmd[1:]
        contexts = self.table.get(binary)
        if contexts is None:
            return RunResult(127, "", "not found")
        if rest[:2] == ["context", "ls"]:
            now = self.current.get(binary, next(iter(contexts)))
            return RunResult(0, "".join(f"{c}\t{str(c == now).lower()}\n" for c in contexts), "")
        if rest[:1] == ["--context"] and "info" in rest:
            return contexts.get(rest[1], RunResult(1, "", "no such context"))
        if rest[:2] == ["compose", "version"]:
            return RunResult(0, f"{self.compose}\n", "")
        if rest[:1] == ["info"]:
            return RunResult(1, "", "no")
        return RunResult(1, "", "unexpected")


ANSWERS = RunResult(0, "27.1.1\n", "")
DOWN = RunResult(1, "", "Cannot connect to the Docker daemon")


class Tick:
    """A clock that moves 40 ms each time it is read."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 0.04
        return self.t


def _ctx(ctx_factory, run, *, present=(), platform="darwin", which=None):
    ctx = ctx_factory(run=run, platform=platform)
    have = {str(p).replace("~", str(ctx.home)) for p in present}
    return dataclasses.replace(
        ctx,
        exists=lambda p: str(p) in have,
        which=which or (lambda _n: None),
    )


def _bins(ctx):
    return str(ctx.home / ".orbstack/bin/docker"), DESKTOP


def test_rank_prefers_answering_over_first_on_disk(ctx_factory):
    run = Docker({})
    ctx = _ctx(ctx_factory, run, present=[ORB, DESKTOP])
    orb, desk = _bins(ctx)
    run.table = {orb: {"orbstack": DOWN}, desk: {"desktop-linux": ANSWERS}}
    ranked = rank_runtimes(find_runtimes(ctx, clock=Tick()))
    assert [r.name for r in ranked[:2]] == ["docker-desktop", "orbstack"]
    assert ranked[0].answering and not ranked[1].answering
    assert ranked[0].server_version == "27.1.1"
    assert ranked[0].answer_ms == 40
    assert ranked[0].compose_version == "2.29.0"


def test_current_context_wins_among_answering(ctx_factory):
    run = Docker({})
    ctx = _ctx(ctx_factory, run, present=[DESKTOP])
    run.table = {DESKTOP: {"orbstack": ANSWERS, "desktop-linux": ANSWERS}}
    run.current = {DESKTOP: "desktop-linux"}
    ranked = rank_runtimes(find_runtimes(ctx, clock=Tick()))
    assert [r.name for r in ranked] == ["docker-desktop", "orbstack"]
    assert ranked[0].current and not ranked[1].current


def test_podman_listed_not_supported(ctx_factory):
    ctx = _ctx(
        ctx_factory, Docker({}), which=lambda n: "/usr/bin/podman" if n == "podman" else None
    )
    runtimes = find_runtimes(ctx, clock=Tick())
    assert [(r.name, r.supported, r.detail) for r in runtimes] == [
        ("podman", False, "not supported yet")
    ]
    ranked = rank_runtimes(
        [
            runtimes[0],
            Runtime("orbstack", "b", "orbstack", False, False, None, None, None, True, ""),
        ]
    )
    assert ranked[-1].name == "podman"


def test_probe_budget_is_six_info_calls(ctx_factory):
    run = Docker({})
    ctx = _ctx(ctx_factory, run, present=[ORB, DESKTOP, "/opt/homebrew/bin/docker"])
    orb, desk = _bins(ctx)
    many = {f"colima-{i}": ANSWERS for i in range(4)}
    run.table = {orb: dict(many), desk: dict(many), "/opt/homebrew/bin/docker": dict(many)}
    runtimes = find_runtimes(ctx, clock=Tick())
    infos = [c for c in run.calls if "info" in c["cmd"]]
    assert len(infos) == 6
    assert all(c["timeout"] if "timeout" in c else True for c in infos)
    assert sum(r.answering for r in runtimes) == 6


def test_info_probe_is_bounded_and_asks_only_the_server_version(ctx_factory):
    seen = {}

    class Spy(Docker):
        def __call__(self, cmd, **kw):
            if "info" in cmd:
                seen["cmd"], seen["timeout"] = list(cmd), kw.get("timeout")
            return super().__call__(cmd, **kw)

    run = Spy({})
    ctx = _ctx(ctx_factory, run, present=[DESKTOP])
    run.table = {DESKTOP: {"desktop-linux": ANSWERS}}
    find_runtimes(ctx, clock=Tick())
    assert seen["timeout"] == 5
    assert seen["cmd"][-2:] == ["--format", "{{.ServerVersion}}"]


def _rt(name="orbstack", answering=True, supported=True, current=True, ms=40):
    return Runtime(
        name, "/b/docker", "orbstack", current, answering, ms if answering else None,
        "27.1.1" if answering else None, "2.29.0", supported,
        "ok" if supported else "not supported yet",
    )  # fmt: skip


def _collect(ctx_factory, runtimes, **kw):
    ctx = ctx_factory(platform="darwin")
    ctx = dataclasses.replace(ctx, which=lambda n: f"/usr/bin/{n}" if n == "git" else None)
    return findings.collect_findings(
        ctx,
        runtimes=runtimes,
        connect=lambda _p: False,
        disk_usage=lambda _p: type("U", (), {"free": 50 * 2**30})(),
        **kw,
    )


def test_findings_words_not_colours(ctx_factory):
    rows = _collect(
        ctx_factory,
        [_rt(), _rt("colima", answering=False), _rt("podman", answering=False, supported=False)],
    )
    assert rows and all(f.state in WORDS for f in rows)
    keys = [f.key for f in rows]
    assert keys[:3] == ["os", "memory", "disk"]
    assert keys[3:6] == ["runtime:orbstack", "runtime:colima", "runtime:podman"]
    assert keys[6:] == [
        "existing_install", "claude_code", "claude_desktop", "ports", "git", "python",
    ]  # fmt: skip
    by = {f.key: f for f in rows}
    assert by["runtime:orbstack"].state == "OK"
    assert by["runtime:colima"].state == "NOT RUNNING"
    assert by["runtime:podman"].state == "NOT SUPPORTED"
    assert by["claude_code"].state == "MISSING"
    assert by["ports"].state == "OK"


def test_evidence_is_small_plain_strings(ctx_factory):
    rows = {f.key: f for f in _collect(ctx_factory, [_rt()])}
    ev = rows["runtime:orbstack"].evidence
    assert ev == {
        "binary": "/b/docker",
        "context": "orbstack",
        "answered_in": "40 ms",
        "server": "27.1.1",
        "compose": "2.29.0",
    }
    for f in rows.values():
        assert all(isinstance(k, str) and isinstance(v, str) for k, v in f.evidence.items())


def test_findings_to_json_round_trips(ctx_factory):
    out = findings.findings_to_json(_collect(ctx_factory, [_rt()]))
    again = json.loads(json.dumps(out))
    assert again[0]["key"] == "os"
    assert set(again[0]) == {"key", "label", "state", "value", "ok", "evidence"}


def test_port_taken_is_a_warning_with_the_port_in_evidence(ctx_factory):
    ctx = dataclasses.replace(ctx_factory(), which=lambda _n: None)
    rows = findings.collect_findings(
        ctx,
        runtimes=[],
        connect=lambda p: p == 8529,
        disk_usage=lambda _p: type("U", (), {"free": 50 * 2**30})(),
    )
    ports = next(f for f in rows if f.key == "ports")
    assert ports.state == "WARN" and ports.ok is False
    assert "8529" in ports.evidence
    assert any(f.key == "runtime" and f.state == "MISSING" for f in rows)


def test_existing_install_reads_presence_only(ctx_factory, tmp_path):
    ctx = ctx_factory()
    (ctx.repo_root / "consumer").mkdir(parents=True)
    (ctx.repo_root / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=hunter2hunter2\n")
    ctx = dataclasses.replace(ctx, exists=lambda p: Path(p).exists(), which=lambda _n: None)
    rows = findings.collect_findings(
        ctx,
        runtimes=[],
        connect=lambda _p: False,
        disk_usage=lambda _p: type("U", (), {"free": 50 * 2**30})(),
    )
    row = next(f for f in rows if f.key == "existing_install")
    assert row.evidence["consumer_env"] == "present"
    assert "hunter2" not in json.dumps(findings.findings_to_json(rows))


@pytest.mark.parametrize(
    ("there", "value", "ok"),
    [
        ((), "none yet", None),
        (("env",), "started, not finished", None),
        (("cursor",), "started, not finished", None),
        (("env", "cursor"), "found", True),
        (("env", "releases"), "found", True),
    ],
)
def test_an_install_counts_once_it_has_settings_and_data(ctx_factory, there, value, ok):
    """The rule EMB-34 goes by: without both there is nothing to update."""
    ctx = ctx_factory()
    places = {
        "env": ctx.repo_root / "consumer" / ".env",
        "cursor": state_paths.default_cursor_path(ctx.env, ctx.home),
        "releases": release_state.state_path(state_paths.resolve_state_dir(ctx.env, ctx.home)),
    }
    found = {str(places[name]) for name in there}
    row = findings._existing_install_finding(
        dataclasses.replace(ctx, exists=lambda p: str(p) in found)
    )
    assert (row.value, row.ok) == (value, ok)


class Hung(Docker):
    """Raises TimeoutExpired for chosen subcommands."""

    def __init__(self, table, hang):
        super().__init__(table)
        self.hang = hang

    def __call__(self, cmd, **kw):
        if self.hang in cmd:
            super().__call__(cmd, **kw)
            raise subprocess.TimeoutExpired(cmd, 5)
        return super().__call__(cmd, **kw)


def test_hung_context_ls_does_not_crash_and_spends_no_probe(ctx_factory):
    run = Hung({}, "context")
    ctx = _ctx(ctx_factory, run, present=[DESKTOP])
    run.table = {DESKTOP: {"desktop-linux": ANSWERS}}
    runtimes = find_runtimes(ctx, clock=Tick())
    assert [(r.name, r.answering) for r in runtimes] == [("unknown", False)]
    assert not [c for c in run.calls if "info" in c["cmd"]]
    assert rank_runtimes(runtimes)[0].answering is False
    keys = [f.key for f in _collect(ctx_factory, runtimes)]
    assert keys[3] == "runtime:unknown" and keys[-1] == "python"


def test_hung_compose_version_is_unknown_not_a_crash(ctx_factory):
    run = Hung({}, "compose")
    ctx = _ctx(ctx_factory, run, present=[DESKTOP])
    run.table = {DESKTOP: {"desktop-linux": ANSWERS}}
    (rt,) = find_runtimes(ctx, clock=Tick())
    assert rt.answering and rt.compose_version is None


def test_on_path_symlink_to_a_binary_on_disk_is_one_runtime(ctx_factory, tmp_path):
    real = tmp_path / "real-docker"
    real.write_text("")
    link = tmp_path / "docker"
    link.symlink_to(real)
    run = Docker({str(link): {"default": ANSWERS}, str(real): {"default": ANSWERS}})
    ctx = dataclasses.replace(
        ctx_factory(run=run, platform="linux"),
        which=lambda n: str(link) if n == "docker" else None,
        exists=lambda p: str(p) == str(real),
        env={"EMBEDDINGTON_DOCKER_BIN": str(real)},
    )
    runtimes = find_runtimes(ctx, clock=Tick())
    assert len(runtimes) == 1
    assert len([c for c in run.calls if "info" in c["cmd"]]) == 1


def _memory(ctx_factory, monkeypatch, gib):
    monkeypatch.setattr(findings.stack, "detect_total_ram_bytes", lambda _run: gib * 2**30)
    return next(f for f in _collect(ctx_factory, []) if f.key == "memory")


def test_memory_warns_below_six_gib(ctx_factory, monkeypatch):
    low = _memory(ctx_factory, monkeypatch, 4)
    assert (low.state, low.ok) == ("WARN", None)
    assert "6-8 GB" in low.evidence["wanted"] and low.evidence["detected"] == "4.0 GB"
    assert _memory(ctx_factory, monkeypatch, 16).state == "OK"
    assert findings.MIN_RAM_GIB == 6


def test_a_mac_with_14_gb_free_is_told_it_needs_more_before_a_first_install(ctx_factory):
    ctx = dataclasses.replace(ctx_factory(platform="darwin"), which=lambda _n: None)

    def disk():
        rows = findings.collect_findings(
            ctx,
            runtimes=[],
            connect=lambda _p: False,
            disk_usage=lambda _p: type("U", (), {"free": 14 * 2**30})(),
        )
        return next(f for f in rows if f.key == "disk")

    first = disk()
    assert first.ok is False and "needs at least 15" in first.evidence["detail"]
    cursor = findings.state_paths.default_cursor_path(ctx.env, ctx.home)
    cursor.parent.mkdir(parents=True, exist_ok=True)
    cursor.write_text("x")
    again = disk()  # it already holds data: an update must not be held up
    assert again.state == "OK" and again.ok is not False
