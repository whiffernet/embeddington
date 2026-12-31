"""Installing a container runtime, from the proposal through a person's yes to the next one.

`RuntimeInstall` has its own tests; these go through `pending.approve`, the way a person does.
A runtime that was just installed seldom answers at once: OrbStack has to be opened, and Docker
Engine refuses a user who isn't in the ``docker`` group.
"""

import dataclasses

import pytest

from installer import docker_ladder, docker_probe
from installer.engine import appliers, pending
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun

BREW = "/opt/homebrew/bin/brew"
IN_THE_APP = "/Applications/OrbStack.app/Contents/MacOS/xbin/docker"
ENGINE = "/usr/bin/docker"
REFUSED = (
    "permission denied while trying to connect to the docker API at unix:///var/run/docker.sock"
)
STOPPED = (
    "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
    "Is the docker daemon running?"
)
ANSWERS = RunResult(0, "29.1.0\n", "")
ORBSTACK, DOCKER = {"runtime": "orbstack"}, {"runtime": "docker-engine"}


# What tells that a runtime is there: its app, or the engine itself.
FILES = ("/Applications/OrbStack.app", "/usr/bin/dockerd")


class Computer(FakeRun):
    """A computer without a runtime, until its package manager has run.

    Attributes:
        info: What `docker info` answers once the runtime is there.
        told: Everything said to the person before the first wait.
    """

    def __init__(self, platform, info, *, install_rc=0, listed="default\ttrue\n"):
        super().__init__()
        self.docker = IN_THE_APP if platform == "darwin" else ENGINE
        self.platform, self.info, self.listed = platform, info, listed
        self.install_rc, self.installed, self.waits, self.told = install_rc, False, 0, None

    def __call__(self, cmd, **kwargs):
        super().__call__(cmd, **kwargs)
        if cmd[:2] in (["brew", "install"], ["sudo", "apt-get"]):
            self.installed = self.install_rc == 0
            return RunResult(self.install_rc, "", "")
        if cmd[0] != self.docker or not self.installed:
            return RunResult(127, "", f"command not found: {cmd[0]}")
        if cmd[1:3] == ["context", "ls"]:
            return RunResult(0, self.listed, "")
        return self.info if "info" in cmd else RunResult(0, "2.29.0\n", "")

    def files(self):
        return FILES[:1] if self.platform == "darwin" else FILES[1:]

    def installs(self):
        return [c["cmd"] for c in self.calls if "install" in c["cmd"]]

    def context(self, ctx_factory):
        """A person at a terminal of this computer, who says yes to everything."""
        ctx = ctx_factory(
            interactive=True, platform=self.platform, run=self, input_fn=lambda *_: "y"
        )

        def sleep(_seconds):
            self.waits += 1
            if self.told is None:
                self.told = ctx.console.file.getvalue()

        def which(name):
            if name == "brew" and self.platform == "darwin":
                return BREW
            return ENGINE if name == "docker" and self.docker == ENGINE and self.installed else None

        return dataclasses.replace(
            ctx,
            sleep=sleep,
            which=which,
            exists=lambda path: self.installed and str(path) in (self.docker, *self.files()),
        )


@pytest.fixture(autouse=True)
def _ubuntu(monkeypatch):
    monkeypatch.setattr(appliers, "_read_os_release", lambda: "ID=ubuntu\n")


def approved(ctx, params):
    """Propose the install and say yes to it; the proposal as it is on disk afterwards."""
    proposal = pending.propose(ctx, "runtime-install", params, why="none here")
    assert pending.approve(ctx, proposal.id).status == "applied"
    return pending.get(ctx, proposal.id)


# What docker does when no daemon answers a formatted `info`: docker 28 and later, and before.
@pytest.fixture(params=[1, 0], ids=["docker-28", "before-28"])
def silent(request):
    return lambda said: RunResult(request.param, "\n", said)


def test_orbstack_that_was_not_opened_yet_is_installed_all_the_same(ctx_factory, silent):
    mac = Computer("darwin", silent("Cannot connect to the Docker daemon"))
    ctx = mac.context(ctx_factory)
    done = approved(ctx, ORBSTACK)
    assert (done.status, done.result) == (
        "applied",
        "Installed OrbStack. It doesn't answer yet. Open it once so it can finish its setup, "
        "then start the install again.",
    )
    said = ctx.console.file.getvalue()
    assert done.result in said and "EMB-82" not in said


def test_a_person_is_asked_to_open_orbstack_before_the_wait_for_it(ctx_factory):
    mac = Computer("darwin", RunResult(1, "", "Cannot connect to the Docker daemon"))
    approved(mac.context(ctx_factory), ORBSTACK)
    assert mac.waits == 6
    assert "Open OrbStack now" in mac.told and "30 seconds" in mac.told


def test_a_docker_that_refuses_this_user_says_how_to_join_the_group(ctx_factory, silent):
    linux = Computer("linux", silent(REFUSED))
    done = approved(linux.context(ctx_factory), DOCKER)
    assert done.status == "applied"
    assert done.result == (
        f"Installed Docker Engine. {docker_ladder.REFUSES} {docker_ladder.group_fix()} "
        "Then start the install again."
    )
    assert "sudo usermod -aG docker $USER" in done.result and "log out" in done.result
    assert linux.waits == 0  # waiting can't put anybody in a group


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
def test_the_words_for_a_refusal_are_those_of_the_ladder(ctx_factory, platform):
    linux = Computer(platform, RunResult(1, "", REFUSED))
    done = approved(linux.context(ctx_factory), DOCKER)
    card = docker_ladder._refused()
    assert card.code == "EMB-21" and card.friendly in done.result
    assert card.fix.removesuffix("Then re-run the installer.") in done.result


def test_a_docker_engine_that_is_not_started_says_how_to_start_it(ctx_factory, silent):
    linux = Computer("linux", silent(STOPPED))
    done = approved(linux.context(ctx_factory), DOCKER)
    assert (done.status, done.result) == (
        "applied",
        "Installed Docker Engine. It doesn't answer yet. Start it with `sudo systemctl start "
        "docker` (or `sudo service docker start`), then start the install again.",
    )
    assert linux.waits == 6  # it may be starting


@pytest.mark.parametrize(
    ("platform", "params", "name"),
    [("darwin", ORBSTACK, "OrbStack"), ("linux", DOCKER, "Docker Engine")],
)
def test_a_runtime_that_answers_says_that_it_does(ctx_factory, platform, params, name):
    computer = Computer(platform, ANSWERS)
    ctx = computer.context(ctx_factory)
    done = approved(ctx, params)
    assert done.result == f"Installed {name}, and it answers. Now start the install again."
    assert computer.waits == 0 and "Open OrbStack now" not in ctx.console.file.getvalue()
    again = pending.propose(ctx, "runtime-install", params, why="")
    assert (again.status, again.result) == ("applied", pending.ALREADY_DONE)


@pytest.mark.parametrize(
    ("platform", "params", "code"), [("darwin", ORBSTACK, "EMB-22"), ("linux", DOCKER, "EMB-23")]
)
def test_an_install_the_package_manager_refused_is_a_failure(ctx_factory, platform, params, code):
    ctx = Computer(platform, ANSWERS, install_rc=100).context(ctx_factory)
    proposal = pending.propose(ctx, "runtime-install", params, why="")
    with pytest.raises(SetupError) as caught:
        pending.approve(ctx, proposal.id)
    assert caught.value.code == code
    assert pending.get(ctx, proposal.id).status == "failed"


@pytest.mark.parametrize(
    ("platform", "params", "said", "friendly", "fix"),
    [
        (
            "darwin", ORBSTACK, STOPPED,
            "OrbStack is installed already. It doesn't answer yet.",
            "Open it once so it can finish its setup, then start the install again.",
        ),
        (
            "linux", DOCKER, STOPPED,
            "Docker Engine is installed already. It doesn't answer yet.",
            "Start it with `sudo systemctl start docker` (or `sudo service docker start`), then "
            "start the install again.",
        ),
        (
            "linux", DOCKER, REFUSED,
            f"Docker Engine is installed already. {docker_ladder.REFUSES}",
            f"{docker_ladder.group_fix()} Then start the install again.",
        ),
    ],
    ids=["orbstack-closed", "docker-stopped", "docker-refuses"],
)  # fmt: skip
@pytest.mark.parametrize("listed", ["default\ttrue\n", ""], ids=["contexts", "no-contexts"])
def test_asking_again_says_what_is_missing_and_installs_nothing(
    ctx_factory, silent, platform, params, said, friendly, fix, listed
):
    computer = Computer(platform, silent(said), listed=listed)
    ctx = computer.context(ctx_factory)
    approved(ctx, params)
    with pytest.raises(SetupError) as caught:
        pending.propose(ctx, "runtime-install", params, why="again")
    assert (caught.value.code, caught.value.friendly, caught.value.fix) == ("EMB-72", friendly, fix)
    assert len(computer.installs()) == 1 and pending.list_proposals(ctx) == []


def test_a_change_that_waited_while_the_runtime_came_another_way_installs_nothing(ctx_factory):
    mac = Computer("darwin", RunResult(1, "", STOPPED))
    ctx = mac.context(ctx_factory)
    proposal = pending.propose(ctx, "runtime-install", ORBSTACK, why="")
    mac.installed = True  # the person dragged it into Applications, and hasn't opened it
    with pytest.raises(SetupError) as caught:
        pending.approve(ctx, proposal.id)
    assert caught.value.code == "EMB-72" and "Open it once" in caught.value.fix
    assert mac.installs() == []
    mac.info = ANSWERS
    assert pending.approve(ctx, proposal.id).result == pending.ALREADY_DONE


class TwoRuntimes(Computer):
    """A Mac with Docker Desktop closed, where OrbStack's app comes on top of it."""

    desktop = "/usr/local/bin/docker"

    def __init__(self):
        super().__init__(
            "darwin", RunResult(1, "", STOPPED), listed="default\tfalse\ndesktop-linux\ttrue\n"
        )

    def __call__(self, cmd, **kwargs):
        if cmd[0] != self.desktop:
            return super().__call__(cmd, **kwargs)
        self.calls.append({"cmd": cmd, **kwargs})
        return RunResult(0, self.listed, "") if cmd[1:3] == ["context", "ls"] else self.info

    def context(self, ctx_factory):
        ctx = super().context(ctx_factory)
        return dataclasses.replace(
            ctx,
            exists=lambda path: (
                str(path) in (self.desktop, "/Applications/Docker.app") or ctx.exists(path)
            ),
        )


def test_another_runtime_that_is_off_does_not_stand_in_the_way(ctx_factory):
    """Whoever asks for OrbStack by name with Docker Desktop closed can have it, once."""
    mac = TwoRuntimes()
    ctx = mac.context(ctx_factory)
    assert "Installed OrbStack. It doesn't answer yet." in approved(ctx, ORBSTACK).result
    with pytest.raises(SetupError) as caught:
        pending.propose(ctx, "runtime-install", ORBSTACK, why="again")
    assert caught.value.code == "EMB-72" and "Open it once" in caught.value.fix
    assert len(mac.installs()) == 1


def test_every_other_change_is_still_judged_by_its_own_check(ctx_factory, fake, monkeypatch):
    monkeypatch.setattr(fake, "apply", lambda _ctx, _params: "did it")  # and isn't in place
    ctx = ctx_factory(interactive=True, input_fn=lambda *_: "y")
    proposal = pending.propose(ctx, "fake-thing", {}, why="")
    with pytest.raises(SetupError) as caught:
        pending.approve(ctx, proposal.id)
    assert caught.value.code == "EMB-82" and pending.get(ctx, proposal.id).status == "failed"


# --- what the probe has to see for that -----------------------------------------------------


def found(ctx_factory, computer):
    computer.installed = True
    (runtime,) = docker_probe.find_runtimes(computer.context(ctx_factory))
    return runtime


def test_a_mac_whose_orbstack_was_never_opened_has_orbstack(ctx_factory):
    """Its docker is on no PATH and in no home folder before that: only in the app."""
    runtime = found(ctx_factory, Computer("darwin", RunResult(1, "", STOPPED)))
    assert (runtime.name, runtime.answering) == ("orbstack", False)


def test_an_answer_without_a_version_is_no_answer(ctx_factory, silent):
    """Docker 23 to 28.0 ends a formatted `info` with 0 when nothing answered it."""
    runtime = found(ctx_factory, Computer("linux", silent(STOPPED)))
    assert (runtime.answering, runtime.server_version) == (False, None)
    assert runtime.answer_ms is None and runtime.refuses_user is False


@pytest.mark.parametrize(("platform", "refuses"), [("linux", True), ("wsl2", True), ("darwin", 0)])
def test_only_where_there_is_a_docker_group_does_docker_refuse_a_user(
    ctx_factory, platform, refuses
):
    runtime = found(ctx_factory, Computer(platform, RunResult(1, "", REFUSED)))
    assert runtime.refuses_user is bool(refuses) and runtime.answering is False
