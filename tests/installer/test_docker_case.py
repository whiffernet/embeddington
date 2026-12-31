"""Which case it is when the container runtime doesn't answer, and what a person is told.

The computers are made up: a set of files, and what docker says there. Nothing is asked.
"""

from pathlib import Path

import pytest

from installer import docker_ladder, docker_probe
from installer.docker_probe import (
    CLIENT_ONLY,
    NOT_INSTALLED,
    REFUSED,
    STOPPED,
    UNKNOWN,
    case_of,
)

HOME = Path("/home/t")
ENGINE = "unix:///var/run/docker.sock"
DESKTOP_MAC = "unix:///Users/t/.docker/run/docker.sock"
ORBSTACK = "unix:///Users/t/.orbstack/run/docker.sock"


def down(address):
    return f"Cannot connect to the Docker daemon at {address}. Is the docker daemon running?"


def down_29(address):
    """The words since docker 29."""
    path = address.removeprefix("unix://")
    return (
        f"failed to connect to the docker API at {address}; check if the path is correct and if "
        f"the daemon is running: dial unix {path}: connect: no such file or directory"
    )


REFUSAL = f"permission denied while trying to connect to the docker API at {ENGINE}"
REFUSAL_20 = (
    f"ERROR: Got permission denied while trying to connect to the Docker daemon socket at {ENGINE}:"
    ' Get "http://%2Fvar%2Frun%2Fdocker.sock/v1.24/info": dial unix /var/run/docker.sock: '
    "connect: permission denied\nerrors pretty printing info"
)
NOT_IN_WSL = (
    "The command 'docker' could not be found in this WSL 2 distro.\n"
    "We recommend to activate the WSL integration in Docker Desktop settings."
)
WSL = "/mnt/wsl/docker-desktop"


def case(said, platform, *files, which=(), **how):
    return case_of(
        said,
        platform=platform,
        which=lambda name: f"/usr/bin/{name}" if name in which else None,
        exists=lambda path: str(path) in files,
        home=HOME,
        **how,
    )


@pytest.mark.parametrize("words", [down, down_29], ids=["before-29", "29"])
@pytest.mark.parametrize(
    ("platform", "address", "files", "kind", "name"),
    [
        ("linux", ENGINE, ["/usr/bin/dockerd"], STOPPED, "docker-engine"),
        ("linux", ENGINE, ["/lib/systemd/system/docker.service"], STOPPED, "docker-engine"),
        ("linux", ENGINE, ["/snap/docker/current/bin/dockerd"], STOPPED, "docker-engine"),
        ("linux", ENGINE, [], CLIENT_ONLY, "docker-engine"),
        # Its socket is there: an engine in an unusual place, or one that was just removed.
        ("linux", ENGINE, ["/var/run/docker.sock"], UNKNOWN, "docker-engine"),
        ("linux", "unix:///run/user/1000/docker.sock", [], UNKNOWN, "unknown"),
        ("linux", "tcp://10.0.0.2:2375", [], UNKNOWN, "unknown"),
        ("linux", "ssh://somewhere", ["/usr/bin/dockerd"], UNKNOWN, "unknown"),
        ("wsl2", ENGINE, [WSL], STOPPED, "docker-desktop"),
        ("wsl2", ENGINE, ["/usr/bin/dockerd"], STOPPED, "docker-engine"),
        ("wsl2", ENGINE, ["/usr/bin/dockerd", WSL], STOPPED, "docker-engine"),
        ("wsl2", ENGINE, [], CLIENT_ONLY, "docker-engine"),
        ("macos", ORBSTACK, ["/Applications/OrbStack.app"], STOPPED, "orbstack"),
        ("darwin", ORBSTACK, ["/home/t/Applications/OrbStack.app"], STOPPED, "orbstack"),
        ("macos", ORBSTACK, [], CLIENT_ONLY, "orbstack"),
        ("macos", DESKTOP_MAC, [], CLIENT_ONLY, "docker-desktop"),
        ("macos", DESKTOP_MAC, ["/Applications/Docker.app"], STOPPED, "docker-desktop"),
        ("macos", ENGINE, [], CLIENT_ONLY, "unknown"),  # Homebrew's docker alone
        ("macos", ENGINE, ["/Applications/Docker.app"], STOPPED, "docker-desktop"),
        ("macos", "unix:///Users/t/.colima/default/docker.sock", [], CLIENT_ONLY, "colima"),
    ],
)
def test_what_is_there_tells_a_stopped_runtime_from_one_that_is_gone(
    words, platform, address, files, kind, name
):
    got = case(words(address), platform, *files)
    assert (got.kind, got.name, got.instead) == (kind, name, None)


def test_a_runtime_on_the_path_is_there():
    assert case(down(ENGINE), "linux", which=["dockerd"]).kind == STOPPED
    colima = "unix:///Users/t/.colima/default/docker.sock"
    assert case(down(colima), "macos", which=["colima"]).kind == STOPPED


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
@pytest.mark.parametrize("said", [REFUSAL, REFUSAL_20], ids=["29", "20.10"])
def test_a_refusal_is_one_whatever_is_there(platform, said):
    assert case(said, platform).kind == REFUSED


def test_a_mac_has_no_docker_group():
    assert case(REFUSAL, "macos").kind == UNKNOWN


@pytest.mark.parametrize("said", ["", "something new went wrong", "Error: no space left"])
@pytest.mark.parametrize("platform", ["linux", "wsl2", "macos"])
def test_words_nobody_knows_are_no_reason_to_install_anything(said, platform):
    assert case(said, platform).kind == UNKNOWN


def test_no_docker_at_all_and_no_answer_in_time():
    assert case("command not found: docker", "linux", rc=127).kind == NOT_INSTALLED
    late = case("", "linux", rc=docker_probe.RC_TIMEOUT)
    assert (late.kind, late.here) == (UNKNOWN, True)  # something took the call


def test_a_docker_that_is_only_off_the_path_is_not_missing():
    got = case("", "macos", "/Applications/OrbStack.app", rc=127)
    assert (got.kind, got.name) == (UNKNOWN, "orbstack")
    assert case("", "macos", "/opt/homebrew/bin/docker", rc=127).kind == UNKNOWN


@pytest.mark.parametrize(
    ("said", "rc", "files"),
    [
        (NOT_IN_WSL, 1, []),  # the stand-in that Windows' PATH brings
        ("command not found: docker", 127, [WSL]),  # its link leads nowhere while it is closed
        ("", 127, ["/mnt/c/Program Files/Docker/Docker"]),
    ],
)
def test_docker_desktop_that_is_closed_on_windows_is_told_by_its_name(said, rc, files):
    got = case(said, "wsl2", *files, rc=rc)
    assert (got.kind, got.name) == (STOPPED, "docker-desktop")


@pytest.mark.parametrize(
    "address", ["unix:///run/user/1000/docker.sock", "tcp://10.0.0.2:2375", "ssh://somewhere"]
)
@pytest.mark.parametrize("platform", ["linux", "wsl2"])
def test_a_docker_host_that_leads_elsewhere_is_no_missing_engine(platform, address):
    """DOCKER_HOST beats the context, whose name docker still gives: a rootless engine, say."""
    assert case(down(address), platform, context="default").kind == UNKNOWN


def test_a_context_on_another_computer_is_no_missing_runtime():
    assert case(down("tcp://10.0.0.2:2375"), "macos", context="colima").kind == UNKNOWN


def test_docker_desktops_own_docker_in_wsl_is_known_by_where_it_leads(tmp_path):
    link = tmp_path / "docker"
    link.symlink_to(f"{WSL}/cli-tools/usr/bin/docker")  # leads nowhere, as while it is closed
    got = case(down(ENGINE), "wsl2", "/usr/bin/dockerd", binary=str(link))
    assert (got.kind, got.name) == (STOPPED, "docker-desktop")


def test_another_runtime_that_is_there_is_named_and_none_is_to_be_installed():
    """Docker Desktop was removed, and docker still asks it."""
    got = case(down(DESKTOP_MAC), "macos", "/Applications/OrbStack.app")
    assert (got.kind, got.name, got.instead) == (UNKNOWN, "docker-desktop", "orbstack")
    what, todo = docker_ladder.words(got)
    assert "Docker Desktop" in what and "wasn't found" in what
    assert "OrbStack" in todo and "docker context use orbstack" in todo and "nstall" not in todo


def test_a_context_counts_where_docker_names_no_address():
    said = "Cannot connect to the Docker daemon"
    assert case(said, "linux").kind == UNKNOWN
    got = case(said, "macos", context="orbstack")
    assert (got.kind, got.name) == (CLIENT_ONLY, "orbstack")


# --- what is said ---------------------------------------------------------------------------

WORDS = {
    "engine-stopped": (down(ENGINE), "linux", ["/usr/bin/dockerd"], "sudo systemctl start docker"),
    "engine-gone": (down(ENGINE), "linux", [], "docs.docker.com/engine/install"),
    "refused": (REFUSAL, "linux", [], "usermod -aG docker"),
    "wsl-desktop": (down(ENGINE), "wsl2", [WSL], "Docker Desktop on Windows"),
    "orbstack": (down(ORBSTACK), "macos", ["/Applications/OrbStack.app"], "Open OrbStack"),
    "orbstack-gone": (down(ORBSTACK), "macos", [], "Install"),
    "unsure": (down(ENGINE), "linux", ["/var/run/docker.sock"], "Start your container runtime"),
}


@pytest.mark.parametrize("which", WORDS)
def test_each_case_says_what_to_do(which):
    said, platform, files, todo = WORDS[which]
    what, do = docker_ladder.words(case(said, platform, *files))
    assert todo in do and what.endswith(".") and do.endswith(".")
    starts = "systemctl" in do
    assert starts == (which == "engine-stopped")
    if which in ("engine-gone", "orbstack-gone"):
        # The files may be somewhere else: right for that person too.
        assert "start it" in do
