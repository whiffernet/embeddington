"""One table of made-up computers: the plan's default and the wizard's way must agree on each.

An install is the default only when nothing on the computer points to another runtime. The
computers are files, links, and what docker says for each of its contexts. Nothing is asked.
"""

import dataclasses
import io
from dataclasses import dataclass, field

import pytest
from rich.console import Console

from installer import docker_case, docker_ladder, docker_probe, state, status
from installer.docker_case import _in_a_subfolder
from installer.engine import appliers, plan
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun
from tests.installer.engine.test_runtime_case import says_logs, says_metrics

ENGINE = "unix:///var/run/docker.sock"
ROOTLESS = "unix:///run/user/1000/docker.sock"
DESKTOP = "unix:///home/t/.docker/desktop/docker.sock"
DESKTOP_MAC = "unix:///Users/t/.docker/run/docker.sock"
FAR = "ssh://t@far.example"
UP, REFUSES = "up", "refuses"
DOCKER, LOCAL = "/usr/bin/docker", "/usr/local/bin/docker"
DOCKERD = "/usr/bin/dockerd"
RANCHER = "/mnt/c/Program Files/Rancher Desktop"
RANCHER_DOCKER = f"{RANCHER}/resources/resources/linux/bin/docker"
DESKTOP_LINK = "/mnt/wsl/docker-desktop/cli-tools/usr/bin/docker"
USE, INSTALL_ENGINE, INSTALL_ORB = "use", "install:docker-engine", "install:orbstack"
INSTALL_COLIMA = "install:colima"


@dataclass
class Computer:
    """What is on it: docker's contexts (the first is current) with their address or answer."""

    platform: str
    default: str  # the plan's answer
    reads: str = ""  # what a person reads somewhere in the option or the card
    contexts: dict = field(default_factory=lambda: {"default": ENGINE})
    files: tuple = ()
    docker: str | None = DOCKER
    links: dict = field(default_factory=dict)
    env: dict = field(default_factory=dict)
    on_path: tuple = ()

    @property
    def answers(self):
        return next(iter(self.contexts.values())) == UP


C = Computer
COMPUTERS = {
    # Nothing but the command, or what a removed runtime left: the brief's cases.
    "linux-client-only": C("linux", INSTALL_ENGINE, "no container runtime was found"),
    "linux-nothing": C("linux", INSTALL_ENGINE, docker=None),
    "linux-desktop-removed": C(
        "linux", INSTALL_ENGINE, "wasn't found", {"desktop-linux": DESKTOP, "default": ENGINE}
    ),
    "wsl-client-only": C("wsl2", INSTALL_ENGINE, "no container runtime was found"),
    "mac-client-only": C("darwin", INSTALL_ORB, "no container runtime was found", docker=LOCAL),
    "mac-desktop-removed": C(
        "darwin", INSTALL_ORB, "wasn't found", {"desktop-linux": DESKTOP_MAC, "default": ENGINE},
        docker=LOCAL,
    ),
    # The engine.
    "linux-up": C("linux", USE, contexts={"default": UP}, files=(DOCKERD,)),
    "linux-stopped": C("linux", USE, "start", files=(DOCKERD,)),
    "linux-refused": C("linux", USE, "refuses", {"default": REFUSES}, (DOCKERD,)),
    "linux-socket-only": C("linux", USE, "start", files=("/var/run/docker.sock",)),
    # Another context than the engine's.
    "linux-far-context": C("linux", USE, "`far`", {"far": FAR, "default": ENGINE}),
    "linux-far-not-current": C("linux", USE, "`far`", {"default": ENGINE, "far": FAR}),
    "linux-far-up": C("linux", USE, contexts={"far": UP, "default": ENGINE}),
    # The context alone: how to start it isn't known, so no command is named.
    "linux-rootless": C(
        "linux", USE, "start your own docker without root",
        {"rootless": ROOTLESS, "default": ENGINE},
    ),
    "linux-rootless-not-current": C(
        "linux", USE, "start your own docker without root",
        {"default": ENGINE, "rootless": ROOTLESS},
    ),
    "linux-rootless-by-its-service": C(
        "linux", USE, "systemctl --user start docker",
        files=("/home/t/.config/systemd/user/docker.service",),
    ),
    "linux-docker-host": C(
        "linux", USE, "DOCKER_HOST", {"default": "tcp://10.0.0.2:2375"},
        env={"DOCKER_HOST": "tcp://10.0.0.2:2375"},
    ),
    # Rancher and Docker Desktop on Linux.
    "linux-rancher": C("linux", USE, "Rancher Desktop", files=("/opt/rancher-desktop",)),
    "linux-rancher-folder": C("linux", USE, "Rancher Desktop", files=("/home/t/.rd",)),
    "linux-rancher-no-command": C(
        "linux", USE, "Rancher Desktop", files=("/opt/rancher-desktop",), docker=None
    ),
    "linux-desktop-here": C("linux", USE, "Docker Desktop", files=("/opt/docker-desktop",)),
    "linux-desktop-folder": C(
        "linux", USE, "Docker Desktop", files=("/home/t/.docker/desktop",)
    ),
    # Windows.
    "wsl-desktop-up": C("wsl2", USE, contexts={"default": UP}, files=("/mnt/wsl/docker-desktop",)),
    "wsl-desktop-closed": C(
        "wsl2", USE, "Docker Desktop on Windows", files=("/mnt/wsl/docker-desktop",)
    ),
    "wsl-desktop-dead-link": C(
        "wsl2", USE, "Docker Desktop on Windows", docker=None, links={DOCKER: DESKTOP_LINK}
    ),
    "wsl-rancher-up": C("wsl2", USE, contexts={"default": UP}, files=(RANCHER,)),
    "wsl-rancher-closed": C("wsl2", USE, "Rancher Desktop on Windows", files=(RANCHER,)),
    "wsl-rancher-mount": C(
        "wsl2", USE, "Rancher Desktop on Windows", files=("/mnt/wsl/rancher-desktop",)
    ),
    "wsl-rancher-by-its-command": C(
        "wsl2", USE, "Rancher Desktop on Windows", docker=RANCHER_DOCKER
    ),
    "wsl-both": C(
        "wsl2", USE, "Docker Desktop or Rancher Desktop",
        files=(RANCHER, "/mnt/c/Program Files/Docker/Docker"),
    ),
    "wsl-command-from-windows": C(
        "wsl2", USE, "Windows", docker="/mnt/d/tools/docker"
    ),
    "wsl-command-from-a-drive-at-c": C("wsl2", USE, "Windows", docker="/c/tools/docker"),
    "wsl-engine-stopped": C("wsl2", USE, "start", files=(DOCKERD,)),
    # A Mac.
    "mac-orbstack-closed": C(
        "darwin", USE, "start", {"orbstack": "unix:///Users/t/.orbstack/run/docker.sock"},
        ("/Applications/OrbStack.app",), LOCAL,
    ),
    "mac-other-is-here": C(
        "darwin", USE, "docker context use orbstack", {"desktop-linux": DESKTOP_MAC},
        ("/Applications/OrbStack.app",), LOCAL,
    ),
    "mac-app-in-an-odd-place": C(
        "darwin", USE, "Use Docker Desktop (start it first)", {"desktop-linux": DESKTOP_MAC},
        docker=LOCAL, links={LOCAL: "/Volumes/X/Docker.app/Contents/Resources/bin/docker"},
    ),
    "mac-far-context": C("darwin", USE, "`far`", {"far": FAR, "default": ENGINE}, docker=LOCAL),
    # Docker is set to something dead, and a runtime is here, maybe running.
    "linux-far-engine-up": C(
        "linux", USE, "docker context use default", {"far": FAR, "default": UP}, (DOCKERD,)
    ),
    "linux-far-engine-up-old-rootless": C(
        "linux", USE, "docker context use default",
        {"far": FAR, "default": UP, "rootless": ROOTLESS}, (DOCKERD,),
    ),
    "mac-far-orbstack-up": C(
        "darwin", USE, "docker context use orbstack", {"far": FAR, "orbstack": UP},
        ("/Applications/OrbStack.app",), LOCAL,
    ),
    "linux-docker-host-engine-here": C(
        "linux", USE, "unset DOCKER_HOST", {"default": "tcp://10.0.0.2:2375"}, (DOCKERD,),
        env={"DOCKER_HOST": "tcp://10.0.0.2:2375"},
    ),
    # A runtime that doesn't bring the docker command, which is missing.
    "linux-engine-no-command": C(
        "linux", INSTALL_ENGINE, "the docker command is missing", files=(DOCKERD,), docker=None
    ),
    "linux-service-file-no-command": C(
        "linux", INSTALL_ENGINE, files=("/lib/systemd/system/docker.service",), docker=None
    ),
    "linux-service-file": C(
        "linux", USE, "service file", files=("/lib/systemd/system/docker.service",)
    ),
    "mac-colima-no-command": C(
        "darwin", INSTALL_COLIMA, "the docker command is missing",
        files=("/opt/homebrew/bin/colima",), docker=None,
    ),
    # Podman, and Windows drives and programs in other places.
    "linux-podman": C("linux", USE, "Podman", on_path=("podman",)),
    "wsl-rancher-on-c": C(
        "wsl2", USE, "Rancher Desktop on Windows",
        docker="/c/Program Files/Rancher Desktop/resources/resources/linux/bin/docker",
    ),
    "wsl-desktop-for-one-user": C(
        "wsl2", USE, "Docker Desktop on Windows",
        docker="/mnt/c/Users/t/AppData/Local/Programs/DockerDesktop/resources/bin/docker",
    ),
}  # fmt: skip


class Docker(FakeRun):
    """The docker command of a `Computer`."""

    def __init__(self, computer):
        super().__init__()
        self.on, self.names = computer, list(computer.contexts)

    def __call__(self, cmd, **kw):
        super().__call__(cmd, **kw)
        if self.on.docker is None or cmd[0] not in ("docker", self.on.docker):
            return RunResult(127, "", f"command not found: {cmd[0]}")
        rest = cmd[1:]
        name = self.names[0]
        if rest[0] == "--context":
            name, rest = rest[1], rest[2:]
        if rest[:2] == ["context", "ls"]:
            current = "Current" in rest[-1]
            rows = [f"{n}\t{str(n == name).lower()}" if current else n for n in self.names]
            return RunResult(0, "\n".join(rows) + "\n", "")
        if rest[:2] == ["context", "inspect"]:
            return RunResult(0, f'[{{"Name": "{name}", "Endpoints": {{}}}}]', "")
        if rest[:2] == ["compose", "version"]:
            return RunResult(0, "2.29.0\n", "")
        return self.answer(self.on.contexts[name])

    @staticmethod
    def answer(what):
        if what == UP:
            return RunResult(0, "29.1.0\n", "")
        if what == REFUSES:
            said = f"permission denied while trying to connect to the docker API at {ENGINE}"
        else:
            said = f"Cannot connect to the Docker daemon at {what}. Is the docker daemon running?"
        return RunResult(1, "", said)


@pytest.fixture
def at(ctx_factory, monkeypatch):
    monkeypatch.setattr(appliers, "_read_os_release", lambda: "ID=ubuntu\n")

    def at(name):
        on = COMPUTERS[name] if isinstance(name, str) else name
        have = {*on.files, *([on.docker] if on.docker else [])}
        path = {"docker": on.docker, **{n: f"/usr/bin/{n}" for n in on.on_path}}
        if on.platform == "darwin":
            path["brew"] = "/opt/homebrew/bin/brew"
        monkeypatch.setattr(docker_case, "_leads_to", lambda p: on.links.get(str(p), str(p)))
        ctx = ctx_factory(run=Docker(on), platform=on.platform, env=dict(on.env))
        return dataclasses.replace(
            ctx, home=docker_probe.Path("/home/t"), which=path.get,
            exists=lambda p: str(p) in have,
        )  # fmt: skip

    return at


def planned(ctx):
    doc = plan.build_install_plan(ctx, launcher=False)
    return doc, next(q for q in doc["questions"] if q["id"] == "runtime")


def wizard(ctx):
    """``(goes to an install, everything it said)`` for a run that nobody answers."""
    out = Console(file=io.StringIO(), width=1000)
    queued = []
    try:
        docker_ladder.ensure_docker(
            out, ctx.run, platform="macos" if ctx.platform == "darwin" else ctx.platform,
            assume_yes=True, which=ctx.which, exists=ctx.exists, home=ctx.home, env=dict(ctx.env),
            sleep=lambda _s: None, wait_seconds=2, os_release_text="ID=ubuntu\n",
            propose=lambda _kind, params, _why: queued.append(params["runtime"]) or "p1",
        )  # fmt: skip
    except SetupError as err:
        return queued, f"{out.file.getvalue()} {err.friendly} {err.fix}"
    return queued, out.file.getvalue()


@pytest.mark.parametrize("name", COMPUTERS)
def test_the_plan_and_the_wizard_agree(at, name):
    want = COMPUTERS[name]
    _doc, question = planned(at(name))
    assert question["default"] == want.default
    queued, said = wizard(at(name))
    # Colima's steps are shown, and nothing is queued for it.
    queues = [] if want.default in (USE, INSTALL_COLIMA) else [want.default]
    assert [f"install:{q}" for q in queued] == queues
    first = question["options"][0]
    option = next((o for o in question["options"] if o["value"] == "use"), first)
    if want.reads:
        words = f"{option['label']} {option['reason']}".lower()
        assert want.reads.lower() in f"{words} {said.lower()}"
    if want.default == USE and not want.answers:
        assert first["value"] == "use" and "EMB-20" not in said


@pytest.mark.parametrize("name", [n for n, c in COMPUTERS.items() if c.reads and c.default == USE])
def test_a_sign_is_said_with_the_install_as_the_other_way(at, name):
    """And nobody is offered `sudo systemctl start docker` for an engine that isn't there."""
    _doc, question = planned(at(name))
    values = [o["value"] for o in question["options"]]
    _queued, said = wizard(at(name))
    # Its socket alone doesn't tell how it is started.
    signs = (DOCKERD, "/lib/systemd/system/docker.service")
    engine = any(f in COMPUTERS[name].files for f in signs)
    if COMPUTERS[name].platform != "darwin":
        assert (INSTALL_ENGINE in values) is (DOCKERD not in COMPUTERS[name].files)
        assert ("sudo systemctl start docker" in said or "sudo service" in said) is (
            engine and name != "linux-refused"
        )
    if docker_probe.find_runtimes(at(name))[0].case.way == docker_case.LOOK:
        assert "nstall" in said, said


@pytest.mark.parametrize("name", COMPUTERS)
def test_status_never_says_to_install_where_the_plan_does_not(at, name):
    if COMPUTERS[name].answers:
        return
    ctx = at(name)

    def nothing():
        raise OSError("down")

    found = state.detect_state(
        ctx.repo_root, ctx.run, nothing, nothing, env={}, home=ctx.home,
        docker_case=lambda info: docker_probe.case_for(ctx, info),
    )  # fmt: skip
    said = status._docker_fix(found)
    bare = name in ("linux-nothing", "linux-service-file-no-command")
    assert said.lower().startswith("install") is bare
    assert found.docker_case.install_first is (COMPUTERS[name].default != USE)


# --- a runtime that answers -----------------------------------------------------------------


@pytest.mark.parametrize("name", [n for n, c in COMPUTERS.items() if c.answers])
def test_beside_a_runtime_that_answers_no_engine_is_offered(at, name):
    doc, question = planned(at(name))
    assert [o["value"] for o in question["options"]] == ["use", "other"]
    # From a run before this one: the same answers go on.
    assert plan.parse_answers(doc, [f"runtime={INSTALL_ENGINE}"])["runtime"] == "use"


# --- docker 20.10, on whichever stream it says why ------------------------------------------

DENIED = (
    f"ERROR: Got permission denied while trying to connect to the Docker daemon socket at {ENGINE}:"
    ' Get "http://%2Fvar%2Frun%2Fdocker.sock/v1.24/info": dial unix /var/run/docker.sock: '
    "connect: permission denied"
)
PRETTY = "errors pretty printing info"
ON = {
    "stdout": RunResult(1, f"Client:\n Context:    default\n\nServer:\n{DENIED}\n", PRETTY),
    "stderr": RunResult(1, "", f"{DENIED}\n{PRETTY}"),
}


@pytest.mark.parametrize("stream", ON)
def test_a_refusal_of_20_10_is_read_from_either_stream(at, stream):
    ctx = at("linux-stopped")

    class Old(Docker):
        def answer(self, _what):
            return RunResult(1, "\n", PRETTY) if "--format" in self.calls[-1]["cmd"] else ON[stream]

    ctx = dataclasses.replace(ctx, run=Old(COMPUTERS["linux-stopped"]))
    _doc, question = planned(ctx)
    assert "refuses your user" in question["options"][0]["label"]
    _queued, said = wizard(ctx)
    assert docker_ladder.REFUSES in said and "sudo s" not in said.replace("as with `sudo`", "")
    assert "Got permission denied" in said

    def nothing():
        raise OSError("down")

    found = state.detect_state(
        ctx.repo_root, ctx.run, nothing, nothing, env={}, home=ctx.home,
        docker_case=lambda info: docker_probe.case_for(ctx, info),
    )  # fmt: skip
    assert found.docker_case.way == docker_case.JOIN_GROUP


def test_only_the_context_in_use_is_asked_twice_for_its_reason(at):
    """20.10 keeps it to itself when `info` has a format."""

    class Old(Docker):
        def answer(self, what):
            return RunResult(1, "\n", PRETTY) if "--format" in self.calls[-1]["cmd"] else down(what)

    def down(what):
        return Docker.answer(what)

    ctx = dataclasses.replace(at("linux-far-context"), run=Old(COMPUTERS["linux-far-context"]))
    docker_probe.find_runtimes(ctx)
    asked = [c["cmd"][2] for c in ctx.run.calls if c["cmd"][-1] == "info"]
    assert asked == ["far"]


@pytest.mark.parametrize("said_by", [says_logs, says_metrics])
@pytest.mark.parametrize("stream", ON)
def test_logs_and_metrics_read_either_stream_too(at, stream, said_by):
    class Old(Docker):
        def answer(self, _what):
            return ON[stream]

    ctx = dataclasses.replace(at("linux-stopped"), run=Old(COMPUTERS["linux-stopped"]))
    assert docker_ladder.REFUSES in said_by(ctx)


def test_a_reason_on_stdout_needs_no_second_question(at):
    class Said(Docker):
        def answer(self, _what):
            return ON["stdout"]

    ctx = dataclasses.replace(at("linux-stopped"), run=Said(COMPUTERS["linux-stopped"]))
    assert docker_probe.find_runtimes(ctx)[0].refuses_user
    assert len([c for c in ctx.run.calls if "info" in c["cmd"]]) == 1


# --- where OrbStack can be ------------------------------------------------------------------


def missing(*files, opts="", on_path=(), links=None):
    env = {"HOMEBREW_CASK_OPTS": opts} if opts else {}
    return docker_ladder.orbstack_missing(
        which=lambda n: f"/opt/homebrew/bin/{n}" if n in on_path else None,
        exists=lambda p: str(p) in files, home="/home/t", env=env,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("opts", "place"),
    [
        ("--appdir=~/Apps", "/home/t/Apps"),
        ('--appdir="/Volumes/My Apps"', "/Volumes/My Apps"),
        ("--no-quarantine --appdir '/Volumes/My Apps'", "/Volumes/My Apps"),
        ("--appdir=/Volumes/apps --no-quarantine", "/Volumes/apps"),
    ],
)
def test_homebrews_own_folder_for_apps_is_read_as_homebrew_does(opts, place):
    assert missing(f"{place}/OrbStack.app", opts=opts) is None
    assert missing(opts=opts) is not None


def test_a_broken_option_is_no_crash():
    assert missing(opts='--appdir="/Volumes/My') is not None


def test_orbctl_on_the_path_is_proof():
    assert missing(on_path=("orbctl",)) is None


def test_an_app_in_a_subfolder_counts(monkeypatch):
    seen = []
    monkeypatch.setattr(docker_case, "_in_a_subfolder", lambda *a: seen.append(a) or True)
    assert missing() is None
    assert (docker_probe.Path("/Applications"), "OrbStack.app") in seen


def test_an_app_in_a_subfolder_is_found(tmp_path):
    (tmp_path / "Tools" / "OrbStack.app").mkdir(parents=True)
    assert _in_a_subfolder(tmp_path, "OrbStack.app")
    assert not _in_a_subfolder(tmp_path, "Docker.app")
    assert not _in_a_subfolder(tmp_path / "nowhere", "Docker.app")
