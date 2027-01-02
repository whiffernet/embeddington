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
from tests.installer.test_windows_side import small_drive
from tests.installer.test_windows_task import ENV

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


@pytest.mark.parametrize(
    "platform, path, state",
    [
        ("wsl2", "/mnt/c/npm/claude", "MISSING"),
        ("wsl2", "/home/me/.local/bin/claude", "OK"),
        ("linux", "/mnt/d/npm/claude", "OK"),  # a second disk
    ],
)
def test_a_claude_of_windows_is_not_one_inside_wsl2(ctx_factory, platform, path, state):
    ctx = dataclasses.replace(ctx_factory(platform=platform), which=lambda _name: path)
    found = findings._claude_code_finding(ctx)
    assert found.state == state and found.evidence == ({"path": path} if state == "OK" else {})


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


def _seen(ctx_factory, *runtimes):
    """The container runtime rows for these runtimes."""
    return [f for f in _collect(ctx_factory, list(runtimes)) if f.key.startswith("runtime")]


BREW = "/opt/homebrew/bin/docker"


def test_a_mac_with_two_docker_commands_shows_its_one_runtime_once(ctx_factory):
    """Both commands list every context, and `default` has no name of its own (issue 223)."""
    run = Docker({})
    ctx = _ctx(ctx_factory, run, present=[DESKTOP, BREW])
    contexts = {"default": DOWN, "colima": ANSWERS}
    run.table = {DESKTOP: dict(contexts), BREW: dict(contexts)}
    run.current = {DESKTOP: "colima", BREW: "colima"}
    (row,) = _seen(ctx_factory, *find_runtimes(ctx, clock=Tick()))
    assert (row.key, row.label, row.state) == ("runtime:colima", "Container runtime", "OK")
    assert row.value == "Colima, running" and row.ok is True
    # The other command is still on record, for a debug report.
    assert {row.evidence["binary"], row.evidence["also_reached_by"]} == {DESKTOP, BREW}


def test_two_profiles_of_one_runtime_are_told_apart(ctx_factory):
    work = dataclasses.replace(_rt("colima", current=False), context="colima-work")
    home = dataclasses.replace(_rt("colima"), context="colima")
    rows = _seen(ctx_factory, home, work)
    assert [r.value for r in rows] == ["Colima, running", "Colima (colima-work), running"]
    assert len({r.key for r in rows}) == 2


def test_a_context_that_could_not_be_read_adds_no_second_row(ctx_factory):
    hung = dataclasses.replace(_rt(answering=False), context=None, detail="no answer in time")
    (row,) = _seen(ctx_factory, hung, _rt())
    assert row.value == "OrbStack, running"


def test_other_runtimes_are_only_notes_when_one_works(ctx_factory):
    """Nothing is wrong with a machine whose spare runtime is off."""
    silent = dataclasses.replace(_rt("docker-desktop", answering=False), detail="didn't answer")
    podman = _rt("podman", answering=False, supported=False)
    rows = _seen(ctx_factory, _rt(), silent, podman)
    assert [(r.state, r.ok) for r in rows] == [
        ("OK", True),
        ("NOT RUNNING", None),
        ("NOT SUPPORTED", None),
    ]
    assert rows[1].value == "Docker Desktop, didn't answer"
    assert rows[2].value == "Podman, not supported yet"


def test_with_no_runtime_working_the_silent_one_still_counts(ctx_factory):
    podman = _rt("podman", answering=False, supported=False)
    rows = _seen(ctx_factory, _rt("colima", answering=False), podman)
    assert [(r.state, r.ok) for r in rows] == [("NOT RUNNING", False), ("NOT SUPPORTED", False)]


@pytest.mark.parametrize(("works", "ok"), [(False, False), (True, None)])
def test_a_docker_that_refuses_this_user_is_not_called_off(ctx_factory, works, ok):
    said = "permission denied while trying to connect to unix:///var/run/docker.sock"
    run = Docker({"/usr/bin/docker": {"default": RunResult(1, "", said)}})
    found = find_runtimes(
        _ctx(ctx_factory, run, present=["/usr/bin/docker"], platform="linux"), clock=Tick()
    )
    rows = _seen(ctx_factory, *found, *([_rt("docker-desktop")] if works else []))
    (row,) = [r for r in rows if r.key == "runtime:docker-engine"]
    assert (row.state, row.ok) == ("WARN", ok)
    assert row.value == "Docker Engine, refuses your user"


def test_a_docker_without_a_name_is_left_out_beside_one_with_a_name(ctx_factory):
    spare = dataclasses.replace(_rt("unknown", current=False), context="default")
    assert [r.value for r in _seen(ctx_factory, _rt(), spare)] == ["OrbStack, running"]
    off = dataclasses.replace(_rt("unknown", answering=False), context="default")
    colima = _rt("colima", answering=False)
    assert [r.key for r in _seen(ctx_factory, off, colima)] == ["runtime:colima"]


def test_a_docker_without_a_name_that_is_the_one_in_use_is_called_docker(ctx_factory):
    used = dataclasses.replace(_rt("unknown"), context="default")
    spare = _rt("colima", current=False)
    rows = _seen(ctx_factory, used, spare)
    assert [r.value for r in rows] == ["docker, running", "Colima, running"]
    alone = dataclasses.replace(_rt("unknown", answering=False), detail="didn't answer")
    assert [r.value for r in _seen(ctx_factory, alone)] == ["docker, didn't answer"]


@pytest.mark.parametrize(
    ("platform", "name"),
    [("darwin", "macOS"), ("linux", "Linux"), ("wsl2", "Linux on Windows (WSL)")],
)
def test_the_system_is_named_the_way_people_name_it(ctx_factory, platform, name):
    row = findings._os_finding(ctx_factory(platform=platform))
    assert row.value.startswith(f"{name} ") and row.evidence["platform"] == platform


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
    assert not any("exec" in c["cmd"] for c in ctx.run.calls)
    assert any(f.key == "runtime" and f.state == "MISSING" for f in rows)


@pytest.mark.parametrize(
    "ps, state, ok, value",
    [
        (RunResult(0, "qdrant\n", ""), "OK", True, "free or already ours"),
        (RunResult(0, "", ""), "WARN", False, "taken: 6333"),
        (RunResult(1, "", "no daemon"), "WARN", None, "couldn't check whose: 6333"),
    ],
    ids=["ours", "a-strangers", "nobody-can-say"],
)
def test_the_ports_row_asks_whose_a_lookalike_is(ctx_factory, ps, state, ok, value):
    """Another Qdrant (a tunnel, say) answers on 6333 just as this install's does."""
    ctx = dataclasses.replace(
        ctx_factory(run=lambda cmd, **_kw: ps if "ps" in cmd else RunResult(0, "", "")),
        which=lambda _n: None,
        http_get=lambda _url, timeout=5: (200, '{"result": {}}'),
    )
    rows = findings.collect_findings(
        ctx,
        runtimes=[],
        connect=lambda p: p == 6333,
        disk_usage=lambda _p: type("U", (), {"free": 50 * 2**30})(),
    )
    row = next(f for f in rows if f.key == "ports")
    assert (row.state, row.ok, row.value) == (state, ok, value)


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


@pytest.mark.parametrize(
    ("free", "state", "ok"), [(500, "OK", True), (20, "WARN", None), (5, "WARN", False)]
)
def test_plenty_of_disk_is_fine_and_not_only_a_note(ctx_factory, free, state, ok):
    ctx = dataclasses.replace(ctx_factory(platform="darwin"), which=lambda _n: None)
    rows = findings.collect_findings(
        ctx,
        runtimes=[],
        connect=lambda _p: False,
        disk_usage=lambda _p: type("U", (), {"free": free * 2**30})(),
    )
    disk = next(f for f in rows if f.key == "disk")
    assert (disk.state, disk.ok) == (state, ok)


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


# --- WSL2: the Windows drive counts (#215) ---------------------------------------------


def _disk_finding_of(ctx):
    rows = findings.collect_findings(ctx, runtimes=[], connect=lambda _p: False)
    return next(f for f in rows if f.key == "disk")


def test_wsl2_counts_the_windows_drive(ctx_factory, monkeypatch):
    played = small_drive(monkeypatch)

    def run(cmd, **how):
        windows = cmd[0] == "wslpath" or cmd[0].endswith("powershell.exe")
        return played(cmd, **how) if windows else RunResult(0, "", "")

    disk = _disk_finding_of(ctx_factory(run=run, platform="wsl2", env=ENV))
    assert disk.ok is False and disk.value.startswith("2 GB free on the Windows drive")


def test_off_wsl2_no_powershell_is_started_for_the_disk(ctx_factory, monkeypatch):
    played = small_drive(monkeypatch)
    ctx = ctx_factory(platform="linux", env=ENV)
    disk = _disk_finding_of(ctx)
    assert disk.ok is True and disk.value == "900 GB free (want 12+ for comfort)"
    assert not played.calls
    assert not any(call["cmd"][0].endswith("powershell.exe") for call in ctx.run.calls)
