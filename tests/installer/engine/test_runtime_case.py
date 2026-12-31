"""What the plan, the wizard, `status`, `logs` and `metrics` say when no container runtime answers.

The case itself is `docker_case.case_of` (`tests/installer/test_docker_case.py`). These start
from a made-up computer: its files, and what docker says there.
"""

import argparse
import dataclasses
import io

import pytest
from rich.console import Console

from installer import docker_case, docker_ladder, docker_probe, state, status
from installer.engine import appliers, metrics, pending, plan, verbs
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun
from tests.installer.engine.test_approve_runtime import ANSWERS, Computer
from tests.installer.test_docker_case import (
    DESKTOP_MAC,
    ENGINE,
    REFUSAL,
    REFUSAL_20,
    WSL,
    down,
)

DOCKER, DESKTOP_DOCKER = "/usr/bin/docker", "/usr/local/bin/docker"
DOCKERD, APP = "/usr/bin/dockerd", "/Applications/OrbStack.app"
# `info` with a format: 20.10 keeps the reason to itself, and 23 to 28.0 end with 0.
SILENT_20 = RunResult(1, "\n", "errors pretty printing info")


class Docker(FakeRun):
    """A docker command with one context, whose `info` says ``said``."""

    def __init__(self, said, *, context="default", with_format=None, binary=DOCKER):
        super().__init__()
        self.plain = said if isinstance(said, RunResult) else RunResult(1, "", said)
        self.with_format = with_format or self.plain
        self.context, self.binary = context, binary

    def __call__(self, cmd, **kw):
        super().__call__(cmd, **kw)
        if cmd[0] not in ("docker", self.binary) or self.binary is None:
            return RunResult(127, "", f"command not found: {cmd[0]}")
        if cmd[1:3] == ["context", "ls"] and "--format" in cmd:
            row = f"{self.context}\ttrue" if "Current" in cmd[-1] else self.context
            return RunResult(0, f"{row}\n", "")
        if cmd[1:2] == ["context"]:
            return RunResult(1, "", "unknown command")
        if "info" in cmd:
            return self.with_format if "--format" in cmd else self.plain
        if cmd[1:3] == ["compose", "version"]:
            return RunResult(0, "2.29.0\n", "")
        return self.plain

    def said(self):
        return [" ".join(c["cmd"]) for c in self.calls]


def computer(ctx_factory, run, platform, *files):
    have = {run.binary, *files}
    on_path = {"docker": run.binary} if run.binary else {}
    if platform == "darwin":
        on_path["brew"] = "/opt/homebrew/bin/brew"
    return dataclasses.replace(
        ctx_factory(run=run, platform=platform),
        which=on_path.get,
        exists=lambda path: str(path) in have,
    )


COMPUTERS = {
    "healthy": (lambda: Docker(ANSWERS), "linux", [DOCKERD]),
    "stopped": (lambda: Docker(down(ENGINE)), "linux", [DOCKERD]),
    "client-only": (lambda: Docker(down(ENGINE)), "linux", []),
    "left-context": (
        lambda: Docker(down(DESKTOP_MAC), context="desktop-linux", binary=DESKTOP_DOCKER),
        "darwin",
        [],
    ),
    "other-is-here": (
        lambda: Docker(down(DESKTOP_MAC), context="desktop-linux", binary=DESKTOP_DOCKER),
        "darwin",
        [APP],
    ),
    "refused": (lambda: Docker(REFUSAL), "linux", [DOCKERD]),
    "refused-20.10": (lambda: Docker(REFUSAL_20, with_format=SILENT_20), "linux", [DOCKERD]),
    "wsl-desktop": (lambda: Docker(down(ENGINE)), "wsl2", [WSL]),
    "wsl-desktop-gone-from-path": (lambda: Docker("", binary=None), "wsl2", [WSL]),
    "unsure": (lambda: Docker(down(ENGINE)), "linux", ["/var/run/docker.sock"]),
    "service": (lambda: Docker(down(ENGINE)), "linux", ["/lib/systemd/system/docker.service"]),
}
REFUSED = ["refused", "refused-20.10"]
WINDOWS = ["wsl-desktop", "wsl-desktop-gone-from-path"]
OFF = [name for name in COMPUTERS if name != "healthy"]


@pytest.fixture(autouse=True)
def _ubuntu(monkeypatch):
    monkeypatch.setattr(appliers, "_read_os_release", lambda: "ID=ubuntu\n")


@pytest.fixture
def at(ctx_factory):
    def at(name):
        run, platform, files = COMPUTERS[name]
        return computer(ctx_factory, run(), platform, *files)

    return at


# --- the plan -------------------------------------------------------------------------------


def runtime_question(ctx):
    doc = plan.build_install_plan(ctx, launcher=False)
    return doc, next(q for q in doc["questions"] if q["id"] == "runtime")


@pytest.mark.parametrize(
    ("name", "default", "installs"),
    [
        ("stopped", "use", []),
        ("client-only", "install:docker-engine", ["install:docker-engine"]),
        ("left-context", "install:orbstack", ["install:orbstack", "install:colima"]),
        ("other-is-here", "use", ["install:colima"]),
        ("refused", "use", []),
        ("refused-20.10", "use", []),
        ("unsure", "use", ["install:docker-engine"]),
        ("service", "use", ["install:docker-engine"]),
        ("wsl-desktop", "use", ["install:docker-engine"]),
        ("wsl-desktop-gone-from-path", "use", ["install:docker-engine"]),
    ],
)
def test_the_plan_offers_an_install_only_where_the_runtime_is_gone(at, name, default, installs):
    doc, question = runtime_question(at(name))
    values = [o["value"] for o in question["options"]]
    assert question["default"] == default
    assert [v for v in values if v.startswith("install:")] == installs
    # The answers of the first run, once more: only an install that isn't needed becomes "use".
    for answer in installs[:1]:
        again = plan.parse_answers(doc, [f"runtime={answer}"])
        assert again["runtime"] == answer


def test_an_approved_install_goes_ahead_where_only_the_command_was(at):
    ctx = at("client-only")
    preview = appliers.RuntimeInstall().preview(ctx, {"runtime": "docker-engine"})
    assert preview.steps == ["sudo apt-get install -y docker.io docker-compose-v2"]
    with pytest.raises(SetupError) as caught:
        appliers.RuntimeInstall().preview(at("stopped"), {"runtime": "docker-engine"})
    assert caught.value.code == "EMB-72"


@pytest.mark.parametrize("name", WINDOWS)
def test_docker_desktop_on_windows_is_named_in_the_plan(at, name):
    doc, question = runtime_question(at(name))
    assert question["options"][0]["label"] == "Use Docker Desktop (start it first)"
    assert "runtime:docker-desktop" in [f["key"] for f in doc["findings"]]


def test_a_docker_20_that_refuses_is_said_to_refuse(at):
    _doc, question = runtime_question(at("refused-20.10"))
    assert "refuses your user" in question["options"][0]["label"]


# --- the wizard -----------------------------------------------------------------------------


def wizard(ctx, *answers, unattended=False):
    """(what it printed, the card it ended with) for a person who gives these answers."""
    out = Console(file=io.StringIO(), width=400)
    left = iter(answers)
    queued = []

    def propose(kind, params, _why):
        queued.append((kind, params))
        return "p1"

    with pytest.raises(SetupError) as caught:
        docker_ladder.ensure_docker(
            out, ctx.run, platform="macos" if ctx.platform == "darwin" else ctx.platform,
            assume_yes=unattended, which=ctx.which, exists=ctx.exists, home=ctx.home, env={},
            input_fn=lambda *_a: next(left), sleep=lambda _s: None, wait_seconds=6,
            propose=propose, os_release_text="ID=ubuntu\n",
        )  # fmt: skip
    return out.file.getvalue(), caught.value, queued


@pytest.mark.parametrize("name", REFUSED)
def test_the_wizard_offers_the_group_and_no_start_to_a_refused_user(at, name):
    ctx = at(name)
    said, err, _ = wizard(ctx, "", "n")
    assert err.friendly.startswith(docker_ladder.REFUSES) and "usermod -aG docker" in err.fix
    assert "usermod -aG docker" in said
    assert "systemctl" not in said + err.fix and "service docker start" not in said + err.fix
    assert not any("sudo" in line for line in ctx.run.said())


@pytest.mark.parametrize("unattended", [True, False])
@pytest.mark.parametrize("name", WINDOWS)
def test_the_wizard_sends_a_person_to_docker_desktop_on_windows(at, name, unattended):
    ctx = at(name)
    said, err, queued = wizard(ctx, "", unattended=unattended)
    assert err.code == "EMB-21" and "Docker Desktop on Windows" in err.fix and queued == []
    assert "Docker Desktop on Windows" in said
    assert "systemctl" not in said + err.fix and "sudo" not in said + err.fix


def test_the_wizard_offers_an_engine_where_only_the_command_is(at):
    said, err, _ = wizard(at("client-only"), "n")
    assert "apt-get install" in said and "systemctl" not in said and err.code == "EMB-20"
    _said, err, queued = wizard(at("client-only"), unattended=True)
    assert err.code == "EMB-20" and queued == [("runtime-install", {"runtime": "docker-engine"})]


def test_the_wizard_names_the_runtime_that_is_here(at):
    _said, err, _ = wizard(at("other-is-here"), "")
    assert "docker context use orbstack" in err.fix


def test_the_wizard_does_not_wait_for_what_it_cannot_see(ctx_factory):
    """DOCKER_HOST stays in its own environment, whatever is unset in another terminal."""
    run = Docker(down("tcp://10.0.0.2:2375"))
    ctx = computer(ctx_factory, run, "linux", DOCKERD)
    out = Console(file=io.StringIO(), width=400)
    with pytest.raises(SetupError) as caught:
        docker_ladder.ensure_docker(
            out, run, platform="linux", assume_yes=False, which=ctx.which, exists=ctx.exists,
            home=ctx.home, env={"DOCKER_HOST": "tcp://10.0.0.2:2375"},
            input_fn=lambda: pytest.fail("nobody is asked to press Enter"),
        )  # fmt: skip
    assert caught.value.code == "EMB-21" and "unset DOCKER_HOST" in caught.value.fix


@pytest.mark.parametrize("name", ["stopped", "service"])
def test_the_wizard_still_offers_to_start_an_engine_that_may_only_be_stopped(at, name):
    said, err, _ = wizard(at(name), "n", "")
    assert "sudo service docker start" in said and "apt-get" not in said and err.code == "EMB-21"


# --- status, logs and metrics ---------------------------------------------------------------


def detected(ctx):
    def case(info):
        return docker_probe.case_for(ctx, info)

    def nothing():
        raise OSError("down")

    return state.detect_state(
        ctx.repo_root, ctx.run, nothing, nothing, env={}, home=ctx.home, docker_case=case
    )


def says_status(ctx):
    return status._docker_fix(detected(ctx))


def says_logs(ctx):
    args = argparse.Namespace(service="qdrant", lines=5, json=False)
    assert verbs.logs_verb(args, ctx) == 1
    return " ".join(ctx.console.file.getvalue().replace("│", " ").split())


def says_metrics(ctx):
    with pytest.raises(SetupError) as caught:
        metrics.read_services(ctx)
    err = caught.value
    assert (err.fix_command is None) == (err.friendly == docker_ladder.REFUSES)
    return f"{err.friendly} {err.fix}"


SAYS = {"status": says_status, "logs": says_logs, "metrics": says_metrics}


@pytest.mark.parametrize("who", SAYS)
@pytest.mark.parametrize("name", OFF)
def test_each_says_what_the_one_place_says(at, name, who):
    ctx = at(name)
    said = SAYS[who](ctx)
    what, todo = docker_case.words(detected(ctx).docker_case)
    assert what in said and todo.removesuffix(".") in said
    if name in REFUSED:
        assert "embeddington start" not in said and "systemctl" not in said
        assert "Start" not in said.replace("Started", "")
    else:
        assert "embeddington start" in said
    if name in WINDOWS:
        assert "systemctl" not in said


# --- a healthy computer ---------------------------------------------------------------------


def test_a_runtime_that_answers_is_asked_nothing_more(at, monkeypatch):
    """Not one file is looked at for the case, and not one more command is run."""

    def never(*_args, **_kwargs):
        raise AssertionError("nothing is wrong here")

    monkeypatch.setattr(docker_case, "case_of", never)
    ctx = at("healthy")
    [found] = docker_probe.find_runtimes(ctx)
    assert (found.name, found.detail, found.case) == ("docker-engine", "answering", None)
    assert ctx.run.said() == [
        f"{DOCKER} context ls --format {{{{.Name}}}}\\t{{{{.Current}}}}",
        f"{DOCKER} compose version --short",
        f"{DOCKER} --context default info --format {{{{.ServerVersion}}}}",
    ]

    ctx = at("healthy")
    state.detect_state(ctx.repo_root, ctx.run, lambda: 1, lambda: 1, env={}, home=ctx.home)
    assert [line for line in ctx.run.said() if line.startswith("docker")] == [
        "docker info",
        "docker compose ps --services --status running",
    ]

    ctx = at("healthy")
    docker_ladder.ensure_docker(
        ctx.console, ctx.run, platform="linux", assume_yes=True, which=ctx.which,
        exists=ctx.exists, home=ctx.home, env={},
    )  # fmt: skip
    assert ctx.run.said() == ["docker info", "docker compose version"]
    assert ctx.console.file.getvalue() == ""

    ctx = at("healthy")
    assert verbs.logs_verb(argparse.Namespace(service="qdrant", lines=5, json=False), ctx) == 0
    assert ctx.run.said() == ["docker compose logs --tail 5 qdrant"]
    ctx = at("healthy")
    metrics.read_services(ctx)
    assert ctx.run.said() == ["docker stats --no-stream --format {{json .}}"]


# --- OrbStack in the Trash ------------------------------------------------------------------


class Trashed(Computer):
    """A Mac whose OrbStack app is in the Trash: Homebrew warns, and ends as if all were well."""

    def __init__(self, platform, info):
        super().__init__(platform, info)
        self.docker = "/Users/t/.Trash/OrbStack.app/Contents/MacOS/xbin/docker"  # nobody looks here

    def files(self):
        return ()


def test_an_orbstack_in_the_trash_is_not_installed(ctx_factory):
    mac = Trashed("darwin", RunResult(127, "", ""))
    ctx = mac.context(ctx_factory)
    proposal = pending.propose(ctx, "runtime-install", {"runtime": "orbstack"}, why="")
    with pytest.raises(SetupError) as caught:
        pending.approve(ctx, proposal.id)
    assert caught.value.code == "EMB-22" and "Trash" in caught.value.fix
    assert pending.get(ctx, proposal.id).status == "failed" and mac.waits == 0


def test_the_wizard_sees_it_too(at, ctx_factory):
    mac = Trashed("darwin", RunResult(127, "", ""))
    said, err, _ = wizard(mac.context(ctx_factory), "o", "y")
    assert err.code == "EMB-22" and "Trash" in err.fix and "keep polling" not in said


def test_an_orbstack_in_another_apps_folder_counts():
    env = {"HOMEBREW_CASK_OPTS": "--appdir=/Volumes/apps"}
    for place, env_ in (("/home/t/Applications", {}), ("/Volumes/apps", env)):
        there = f"{place}/OrbStack.app"
        missing = docker_ladder.orbstack_missing(
            which=lambda _name: None,
            exists=lambda path, there=there: str(path) == there,
            home="/home/t",
            env=env_,
        )
        assert missing is None
