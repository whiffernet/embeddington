"""An install on a computer whose container runtime is there and doesn't answer.

Nobody chose a runtime here, so the plan's default decides. The plan, the probe and the
installer's ladder are the real ones; the computer is a fake, and so are the steps after it.
"""

import dataclasses
import json

import pytest

from installer import background, docker_ladder, docker_probe
from installer.engine import plan
from installer.runner import RunResult
from tests.installer.engine.test_apply import (  # noqa: F401 - a fixture
    answers_main,
    box,
    waiting_kinds,
)
from tests.installer.engine.test_approve_runtime import (
    ANSWERS,
    ENGINE,
    IN_THE_APP,
    REFUSED,
    STOPPED,
    Computer,
)

REAL_FIND = docker_probe.find_runtimes
CLOSED = "Cannot connect to the Docker daemon at unix:///Users/someone/.docker/run/docker.sock."


class There(Computer):
    """A computer whose docker is at ``docker`` from the start; it is on the PATH on Linux only."""

    def __init__(self, platform, docker, said, listed):
        super().__init__(platform, RunResult(1, "", said), listed=f"{listed}\ttrue\n")
        self.docker, self.installed = docker, True
        self.env = {"PATH": "/usr/bin", "EMBEDDINGTON_YES": "1"}

    def __call__(self, cmd, **kwargs):
        folder = self.docker.rsplit("/", 1)[0]
        if cmd[0] == "docker" and folder in self.env["PATH"].split(":"):
            cmd = [self.docker, *cmd[1:]]
        return super().__call__(cmd, **kwargs)


CLOSED_ORBSTACK = CLOSED.replace(".docker", ".orbstack")


COMPUTERS = {
    "mac-orbstack": ("darwin", IN_THE_APP, CLOSED_ORBSTACK, "orbstack"),
    "mac-docker-desktop": ("darwin", "/usr/local/bin/docker", CLOSED, "desktop-linux"),
    "linux-stopped": ("linux", ENGINE, STOPPED, "default"),
    "linux-refuses": ("linux", ENGINE, REFUSED, "default"),
}


APPS = {
    "mac-orbstack": "/Applications/OrbStack.app",
    "mac-docker-desktop": "/Applications/Docker.app",
    "linux-stopped": "/usr/bin/dockerd",
}  # nothing for the refused one: docker's word is enough


@pytest.fixture(params=COMPUTERS, ids=str)
def start(request, box, monkeypatch, capsys):  # noqa: F811
    """Start the install the way a script does; the computer, and what a start came to."""
    platform, docker, said, listed = COMPUTERS[request.param]
    there = [APPS[request.param]] if request.param in APPS else []
    computer = There(platform, docker, said, listed)
    b = box(platform=platform, have=("claude", "brew", "sudo"))
    for module in (plan, docker_probe):
        monkeypatch.setattr(module, "find_runtimes", REAL_FIND)
    which = {"docker": docker} if platform == "linux" else {"brew": "/opt/homebrew/bin/brew"}

    def exists(path, _before=b.ctx.exists):
        return str(path) in (docker, *there) or _before(path)

    b.ctx = dataclasses.replace(b.ctx, run=computer, exists=exists, which=which.get)
    b.deps["ensure_docker"] = lambda console, yes, input_fn: docker_ladder.ensure_docker(
        console, computer, platform="macos" if platform == "darwin" else platform, assume_yes=yes,
        which=which.get, input_fn=input_fn, sleep=lambda _s: None, exists=exists,
        env=computer.env, home=b.ctx.home, propose=b.deps["propose"], os_release_text="ID=ubuntu\n",
    )  # fmt: skip

    def run(*answers):
        items = [part for answer in ("updates=off", *answers) for part in ("--answer", answer)]
        code = answers_main(b, monkeypatch, ["install", "--json", *items])
        return code, json.loads(capsys.readouterr().out)

    return request.param, computer, b, run


def test_without_an_answer_it_asks_for_a_start_and_installs_nothing(start):
    name, computer, b, run = start
    code, doc = run()
    assert (code, doc["pending"], computer.installs()) == (1, [], [])
    [card] = doc["errors"]
    assert card["code"] == "EMB-21" and "import" not in b.rec.order
    said = " ".join(b.ctx.console.file.getvalue().split())
    if name == "linux-refuses":
        assert docker_ladder.REFUSES in card["summary"] and "usermod -aG docker" in card["fix"]
        assert "Start it" not in said and docker_ladder.REFUSES in said
    else:
        assert card["fix"].startswith("Start it manually")
        assert "Start it (open OrbStack/Docker Desktop" in said


def assert_installed(b, code, doc):
    """It went through. Not 0: nobody answered `path_entry`, whose default waits for a person."""
    assert (code, doc["errors"], waiting_kinds(doc)) == (3, [], ["path-entry"])
    assert "import" in b.rec.order


def test_once_it_answers_the_same_start_goes_on(start):
    _name, computer, b, run = start
    run()
    computer.info = ANSWERS
    code, doc = run()
    assert_installed(b, code, doc)


def test_the_answers_from_before_the_install_was_approved_go_on_too(start):
    """`runtime` still says to install the one that is there by now."""
    name, computer, b, run = start
    same = "install:docker-engine" if name.startswith("linux") else "install:orbstack"
    code, doc = run(f"runtime={same}")
    if name == "mac-docker-desktop":  # OrbStack isn't there: whoever asks for it gets it offered
        assert (code, doc["errors"], len(doc["pending"])) == (3, [], 1)
        return
    assert (code, [c["code"] for c in doc["errors"]], doc["pending"]) == (1, ["EMB-21"], [])
    computer.info = ANSWERS
    code, doc = run(f"runtime={same}")
    assert_installed(b, code, doc)


@pytest.mark.parametrize("answer", ["use", "install"])
def test_a_stopped_install_goes_on_with_the_runtime_it_was_given(
    start, answer, monkeypatch, capsys
):
    """Its answers are in a file of its own, from before the runtime was there or was closed."""
    name, computer, b, _run = start
    if name == "mac-docker-desktop" and answer == "install":
        return  # OrbStack isn't there: that install is offered, as with the answer itself
    own = "install:docker-engine" if name.startswith("linux") else "install:orbstack"
    kept = background.answers_kept(b.ctx.state_dir())
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text(json.dumps({"runtime": "use" if answer == "use" else own, "updates": "off"}))

    def go_on():
        code = answers_main(b, monkeypatch, ["install", "--answers", str(kept), "--json"])
        return code, json.loads(capsys.readouterr().out)

    code, doc = go_on()
    assert (code, [c["code"] for c in doc["errors"]], doc["pending"]) == (1, ["EMB-21"], [])
    computer.info = ANSWERS
    code, doc = go_on()
    assert_installed(b, code, doc)
