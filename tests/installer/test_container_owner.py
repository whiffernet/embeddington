"""Another folder's containers: every copy's compose project has the same name (#268)."""

import json
import os
import subprocess

import pytest

from installer import container_owner, stack
from installer.errors import SetupError
from installer.runner import RunResult

MINE, THEIRS = "CANARY-mine", "CANARY-theirs"
KEY = "QDRANT__SERVICE__API_KEY"
UP = ["docker", "compose", "up", "-d", "--build"]


class Runtime:
    """Answers ``docker ps`` and ``docker inspect`` for the containers it was given."""

    def __init__(self, *containers, listed=0, inspected=0, late=False):
        self.containers, self.rcs, self.late = containers, (listed, inspected), late
        self.calls = []

    def __call__(self, cmd, **how):
        self.calls.append((list(cmd), how))
        if self.late and cmd[1] != "compose":
            raise subprocess.TimeoutExpired(cmd, 1)
        if cmd[1] == "ps":
            assert "-a" in cmd and "label=com.docker.compose.project=consumer" in cmd
            return RunResult(self.rcs[0], "".join(f"id{i}\n" for i in range(self.count)), "")
        if cmd[1] == "inspect":
            assert cmd[-self.count :] == [f"id{i}" for i in range(self.count)]
            return RunResult(self.rcs[1], "\n".join(map(json.dumps, self.containers)) + "\n", "")
        return RunResult(0, "", "")

    @property
    def count(self):
        return len(self.containers)

    @property
    def started(self):
        return UP in [cmd for cmd, _how in self.calls]


def container(folder, *env, service="arango"):
    """What `docker inspect` says of one, in its ``Config``."""
    prefix = "com.docker.compose."
    labels = {prefix + "service": service, prefix + "project.working_dir": str(folder)}
    return {"Labels": labels, "Env": ["PATH=/bin", *env]}


@pytest.fixture
def copies(tmp_path):
    """Two copies' consumer folders, each with its own password: ``(this one, the other)``."""
    made = []
    for name, word in (("this", MINE), ("other", THEIRS)):
        folder = tmp_path / name / "consumer"
        folder.mkdir(parents=True)
        (folder / "docker-compose.yml").write_text("services: {}\n")
        (folder / ".env").write_text(f"ARANGO_ROOT_PASSWORD={word}\n{KEY}={word}-key\n")
        made.append(folder)
    return made


def arango(folder, password):
    return container(folder, f"ARANGO_ROOT_PASSWORD={password}")


def test_the_containers_of_another_copy_are_not_started_from_here(copies):
    this, other = copies
    before = (this / ".env").read_text()
    run = Runtime(arango(other, THEIRS))
    with pytest.raises(SetupError) as stopped:
        stack.compose_up(run, this)
    err = stopped.value
    assert err.code == "EMB-39" and not run.started and (this / ".env").read_text() == before
    assert str(other.parent) in err.friendly
    assert str(other / ".env") in err.fix and str(this / ".env") in err.fix
    assert "CANARY" not in f"{err.friendly} {err.fix} {err.evidence}"


def test_nothing_has_been_made_here_yet(copies):
    this, other = copies
    (this / ".env").unlink()
    with pytest.raises(SetupError, match="another copy"):
        container_owner.require_own(Runtime(arango(other, THEIRS)), this)


@pytest.mark.parametrize("service, name", [("qdrant", KEY), ("embed", "HF_HOME")])
def test_one_of_its_containers_is_enough(copies, service, name):
    this, other = copies
    only = container(other, f"{name}={THEIRS}", service=service)
    with pytest.raises(SetupError):
        container_owner.require_own(Runtime(only), this)


def test_ours_are_started(copies):
    this, _other = copies
    run = Runtime(arango(this, MINE), container(this, service="embed"))
    stack.compose_up(run, this)
    assert run.started


def test_ours_after_the_password_in_the_file_was_changed(copies):
    this, _other = copies
    container_owner.require_own(Runtime(arango(this, "CANARY-older")), this)


def test_ours_by_another_way_to_the_same_folder(copies, tmp_path):
    this, _other = copies
    link = tmp_path / "link"
    link.symlink_to(this.parent)
    container_owner.require_own(Runtime(arango(link / "consumer", "CANARY-older")), this)


@pytest.mark.parametrize("line", [MINE, f"{MINE}  "])
def test_a_copy_that_has_the_same_password_goes_on(copies, line):
    """A folder that was copied or moved, while the old one is still there."""
    this, other = copies
    (this / ".env").write_text(f"ARANGO_ROOT_PASSWORD={line}\n")
    password = stack.read_password(this / ".env")
    container_owner.require_own(Runtime(arango(other, password)), this)


def test_the_folder_was_moved_or_deleted(copies, tmp_path):
    this, _other = copies
    container_owner.require_own(Runtime(arango(tmp_path / "gone" / "consumer", THEIRS)), this)


def test_a_folder_left_without_the_program_holds_nobody_up(copies):
    this, other = copies
    (other / "docker-compose.yml").unlink()
    container_owner.require_own(Runtime(arango(other, THEIRS)), this)


def test_an_empty_password_proves_nothing(copies):
    this, other = copies
    (this / ".env").write_text("ARANGO_ROOT_PASSWORD=\n")
    with pytest.raises(SetupError):
        container_owner.require_own(Runtime(arango(other, "")), this)


def test_another_projects_container_beside_ours_is_left_out(copies):
    """Their folder is called `consumer` too, but none of their services has a name of ours."""
    this, other = copies
    container_owner.require_own(Runtime(container(other, service="worker")), this)


@pytest.mark.parametrize(
    "run",
    [
        Runtime(),
        Runtime({"Labels": None, "Env": None}),
        Runtime(listed=1),
        Runtime({"Labels": {}}, inspected=1),
        Runtime({"Labels": {}}, late=True),
        Runtime([]),
    ],
    ids=["none", "no labels", "ps fails", "inspect fails", "too slow", "another shape"],
)
def test_what_cannot_be_told_stops_nothing(copies, run):
    """The start itself says what is wrong with the container runtime."""
    stack.compose_up(run, copies[0])
    assert run.started


def test_no_docker_command_stops_nothing(copies):
    def missing(*_cmd, **_how):
        raise FileNotFoundError("docker")

    container_owner.require_own(missing, copies[0])


def test_a_folder_that_cannot_be_looked_into_is_another_copy(copies, monkeypatch):
    this, other = copies
    real = os.stat

    def stat(path, *args, **how):
        if str(path).startswith(str(other)):
            raise PermissionError(13, "no", str(path))
        return real(path, *args, **how)

    monkeypatch.setattr(container_owner.os, "stat", stat)
    with pytest.raises(SetupError):
        container_owner.require_own(Runtime(arango(other, THEIRS)), this)
