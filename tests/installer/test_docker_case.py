"""Which case it is when the container runtime doesn't answer, and what a person is told.

The computers are made up: a set of files, and what docker says there. Nothing is asked.
"""

from pathlib import Path

import pytest

from installer.docker_case import (
    ADD_TO_PATH,
    GET_COMMAND,
    INSTALL,
    JOIN_GROUP,
    LOOK,
    RC_TIMEOUT,
    SELECT,
    START,
    UNSURE,
    case_of,
    words,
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


def case(said, platform, *files, which=(), context=None, **how):
    if context:
        how["contexts"] = lambda: [(context, True)]
    return case_of(
        said,
        platform=platform,
        which=lambda name: f"/usr/bin/{name}" if name in which else None,
        exists=lambda path: str(path) in files,
        home=HOME,
        **how,
    )


@pytest.mark.parametrize("reason", [down, down_29], ids=["before-29", "29"])
@pytest.mark.parametrize(
    ("platform", "address", "files", "way", "name"),
    [
        ("linux", ENGINE, ["/usr/bin/dockerd"], START, "docker-engine"),
        ("linux", ENGINE, ["/snap/docker/current/bin/dockerd"], START, "docker-engine"),
        # Its service file can be left behind: no proof that the engine is there.
        ("linux", ENGINE, ["/lib/systemd/system/docker.service"], LOOK, "docker-engine"),
        ("linux", ENGINE, [], INSTALL, "docker-engine"),
        # Its socket is there: an engine in an unusual place, or one that was just removed.
        ("linux", ENGINE, ["/var/run/docker.sock"], LOOK, "docker-engine"),
        ("linux", "unix:///run/user/1000/docker.sock", [], LOOK, "rootless"),
        ("linux", "tcp://10.0.0.2:2375", [], LOOK, "unknown"),
        ("linux", "ssh://somewhere", ["/usr/bin/dockerd"], SELECT, "docker-engine"),
        ("wsl2", ENGINE, [WSL], START, "docker-desktop"),
        ("wsl2", ENGINE, ["/usr/bin/dockerd"], START, "docker-engine"),
        ("wsl2", ENGINE, ["/usr/bin/dockerd", WSL], START, "docker-engine"),
        ("wsl2", ENGINE, [], INSTALL, "docker-engine"),
        ("macos", ORBSTACK, ["/Applications/OrbStack.app"], START, "orbstack"),
        ("darwin", ORBSTACK, ["/home/t/Applications/OrbStack.app"], START, "orbstack"),
        ("macos", ORBSTACK, [], INSTALL, "orbstack"),
        ("macos", DESKTOP_MAC, [], INSTALL, "docker-desktop"),
        ("macos", DESKTOP_MAC, ["/Applications/Docker.app"], START, "docker-desktop"),
        ("macos", ENGINE, [], INSTALL, "unknown"),  # Homebrew's docker alone
        ("macos", ENGINE, ["/Applications/Docker.app"], SELECT, "docker-desktop"),
        ("macos", "unix:///Users/t/.colima/default/docker.sock", [], INSTALL, "colima"),
    ],
)
def test_what_is_there_tells_a_stopped_runtime_from_one_that_is_gone(
    reason, platform, address, files, way, name
):
    got = case(reason(address), platform, *files)
    assert (got.way, got.name) == (way, name)


def test_a_runtime_on_the_path_is_there():
    assert case(down(ENGINE), "linux", which=["dockerd"]).way == START
    colima = "unix:///Users/t/.colima/default/docker.sock"
    assert case(down(colima), "macos", which=["colima"]).way == START


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
@pytest.mark.parametrize("said", [REFUSAL, REFUSAL_20], ids=["29", "20.10"])
def test_a_refusal_is_one_whatever_is_there(platform, said):
    assert case(said, platform).way == JOIN_GROUP


def test_a_mac_has_no_docker_group():
    assert case(REFUSAL, "macos").way == UNSURE


@pytest.mark.parametrize("said", ["", "something new went wrong", "Error: no space left"])
@pytest.mark.parametrize("platform", ["linux", "wsl2", "macos"])
def test_words_nobody_knows_are_no_reason_to_install_anything(said, platform):
    assert case(said, platform).way == UNSURE


def test_no_docker_at_all_and_no_answer_in_time():
    assert case("command not found: docker", "linux", rc=127).way == INSTALL
    assert case("", "linux", rc=RC_TIMEOUT, context="default").way == UNSURE


def test_a_docker_that_is_only_off_the_path_is_not_missing():
    got = case("", "macos", "/Applications/OrbStack.app", rc=127)
    assert (got.way, got.name) == (START, "orbstack")  # opening it brings the command
    got = case("", "macos", "/opt/homebrew/bin/docker", rc=127)
    assert got.way == ADD_TO_PATH and "/opt/homebrew/bin" in words(got)[1]


@pytest.mark.parametrize(
    ("platform", "file", "install"),
    [
        ("linux", "/usr/bin/dockerd", "docker-engine"),
        ("wsl2", "/usr/bin/dockerd", "docker-engine"),
        ("macos", "/opt/homebrew/bin/colima", "colima"),
    ],
)
def test_a_runtime_without_the_docker_command_is_told_how_to_get_it(platform, file, install):
    """Starting it wouldn't help: nothing here could talk to it."""
    got = case("", platform, file, rc=127)
    assert (got.way, got.install, got.install_first) == (GET_COMMAND, install, True)
    what, todo = words(got)
    assert what.startswith("The docker command is missing.") and "nstall" in todo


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
    assert (got.way, got.name) == (START, "docker-desktop")


@pytest.mark.parametrize(
    "address", ["unix:///run/user/1000/docker.sock", "tcp://10.0.0.2:2375", "ssh://somewhere"]
)
@pytest.mark.parametrize("platform", ["linux", "wsl2"])
def test_a_docker_host_that_leads_elsewhere_is_no_missing_engine(platform, address):
    """DOCKER_HOST beats the context, whose name docker still gives: a rootless engine, say."""
    assert case(down(address), platform, context="default").way == LOOK


def test_a_context_on_another_computer_is_no_missing_runtime():
    assert case(down("tcp://10.0.0.2:2375"), "macos", context="colima").way == LOOK


def test_docker_desktops_own_docker_in_wsl_is_known_by_where_it_leads(tmp_path):
    link = tmp_path / "docker"
    link.symlink_to(f"{WSL}/cli-tools/usr/bin/docker")  # leads nowhere, as while it is closed
    got = case(down(ENGINE), "wsl2", "/usr/bin/dockerd", binary=str(link))
    assert (got.way, got.name) == (START, "docker-desktop")


def test_another_runtime_that_is_there_is_named_and_none_is_to_be_installed():
    """Docker Desktop was removed, and docker still asks it."""
    got = case(down(DESKTOP_MAC), "macos", "/Applications/OrbStack.app")
    assert (got.way, got.name, got.setting.name) == (SELECT, "orbstack", "docker-desktop")
    what, todo = words(got)
    assert "Docker Desktop" in what and "wasn't found" in what
    assert "OrbStack" in todo and "docker context use orbstack" in todo and "nstall" not in todo


def test_a_context_counts_where_docker_names_no_address():
    said = "Cannot connect to the Docker daemon"
    assert case(said, "linux").way == UNSURE
    got = case(said, "macos", context="orbstack")
    assert (got.way, got.name) == (INSTALL, "orbstack")


# --- what is said ---------------------------------------------------------------------------

WORDS = {
    "engine-stopped": (down(ENGINE), "linux", ["/usr/bin/dockerd"], "sudo systemctl start docker"),
    "engine-gone": (down(ENGINE), "linux", [], "docs.docker.com/engine/install"),
    "refused": (REFUSAL, "linux", [], "usermod -aG docker"),
    "wsl-desktop": (down(ENGINE), "wsl2", [WSL], "Docker Desktop on Windows"),
    "orbstack": (down(ORBSTACK), "macos", ["/Applications/OrbStack.app"], "Open OrbStack"),
    "orbstack-gone": (down(ORBSTACK), "macos", [], "Install"),
    "socket": (down(ENGINE), "linux", ["/var/run/docker.sock"], "If you don't use that"),
    "unsure": ("something new", "linux", [], "Start your container runtime"),
}


@pytest.mark.parametrize("which", WORDS)
def test_each_case_says_what_to_do(which):
    said, platform, files, todo = WORDS[which]
    what, do = words(case(said, platform, *files))
    assert todo in do and what.endswith(".") and do.endswith(".")
    starts = "systemctl" in do
    assert starts == (which == "engine-stopped")
    if which in ("engine-gone", "orbstack-gone"):
        # The files may be somewhere else: right for that person too.
        assert "start it" in do


# --- the setting hides it -------------------------------------------------------------------

FAR = "tcp://10.0.0.2:2375"


@pytest.mark.parametrize(
    ("platform", "file", "use"),
    [
        ("linux", "/usr/bin/dockerd", "docker context use default"),
        ("wsl2", WSL, "docker context use default"),
        ("macos", "/Applications/OrbStack.app", "docker context use orbstack"),
    ],
)
@pytest.mark.parametrize("variable", [None, "DOCKER_HOST", "DOCKER_CONTEXT"])
def test_a_runtime_that_is_here_is_named_with_the_way_to_select_it(platform, file, use, variable):
    env = {"DOCKER_HOST": FAR} if variable == "DOCKER_HOST" else {}
    env = {"DOCKER_CONTEXT": "far"} if variable == "DOCKER_CONTEXT" else env
    context = "default" if variable == "DOCKER_HOST" else "far"
    got = case(down(FAR), platform, file, context=context, env=env)
    todo = words(got)[1]
    assert got.way == SELECT and use in todo and "nstall" not in todo
    # A variable beats `docker context use`, so that alone would change nothing.
    assert (f"unset {variable}" in todo) if variable else ("unset" not in todo)


# --- in WSL2, wherever the Windows drives and programs are ----------------------------------


@pytest.mark.parametrize(
    ("command", "name"),
    [
        ("/c/Program Files/Rancher Desktop/resources/linux/bin/docker", "rancher-desktop"),
        ("/mnt/c/Users/t/AppData/Local/Programs/DockerDesktop/bin/docker", "docker-desktop"),
        ("/c/Program Files/Docker/Docker/resources/bin/docker", "docker-desktop"),
        ("/mnt/d/Docker Desktop/bin/docker", "docker-desktop"),
    ],
)
def test_a_runtime_on_windows_is_known_by_its_command_on_any_drive(command, name):
    got = case(down(ENGINE), "wsl2", binary=command, context="default")
    assert (got.way, got.name) == (START, name)


def test_podman_is_a_sign_and_is_named():
    got = case(down(ENGINE), "linux", which=["podman"], context="default")
    what, todo = words(got)
    assert got.way == LOOK and "Podman" in what and "install Docker Engine" in todo


@pytest.mark.parametrize(("said", "rc"), [("", RC_TIMEOUT), ("500 Internal Server Error", 1)])
def test_docker_desktop_on_windows_is_named_also_when_the_answer_does_not_tell(said, rc):
    """The other words would name `systemctl`, which starts nothing on Windows."""
    got = case(said, "wsl2", WSL, rc=rc, context="default")
    assert (got.way, got.name) == (START, "docker-desktop")


def test_an_install_is_named_with_what_docker_needs_to_use_it():
    got = case(down(FAR), "linux", context="default", env={"DOCKER_HOST": FAR})
    todo = words(got)[1]
    assert todo.index("install Docker Engine") < todo.index("unset DOCKER_HOST")


# --- Docker without root, and Podman --------------------------------------------------------

OWN = "unix:///run/user/1000/docker.sock"
SERVICE, PROGRAM = "/home/t/.config/systemd/user/docker.service", "/home/t/bin/dockerd-rootless.sh"


def own(*files, dockerd="/home/t/bin/dockerd", context="rootless", platform="linux", **how):
    """A computer whose user has a Docker without root; ``dockerd`` is the one on the PATH."""
    paths = {"dockerd": dockerd, "podman": how.pop("podman", None)}
    return case_of(
        how.pop("said", down(OWN)), platform=platform, which=paths.get, home=HOME,
        exists=lambda path: str(path) in files, contexts=lambda: [(context, True)], **how,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("files", "command"),
    [
        ([SERVICE, PROGRAM], "systemctl --user start docker"),
        ([PROGRAM], PROGRAM),  # without systemd it is started by hand
    ],
)
def test_a_docker_without_root_that_is_stopped_is_started_itself(files, command):
    """The dockerd in the home folder is its own, not Docker Engine's."""
    got = own(*files)
    what, todo = words(got)
    assert (got.way, got.name, got.installed) == (START, "rootless", ("rootless",))
    assert f"`{command}`" in todo and "Docker Engine" not in what + todo


def test_it_comes_first_beside_the_engine_too():
    """Another engine would have none of the data that is in this one."""
    got = own(
        SERVICE, "/usr/bin/dockerd", "/usr/bin/dockerd-rootless.sh", dockerd="/usr/bin/dockerd"
    )
    assert got.way in (START, LOOK) and got.name == "rootless"
    todo = words(got)[1]
    assert todo.startswith("Start your own Docker without root with `systemctl --user")
    assert "docker context use default" in todo


@pytest.mark.parametrize("folder", ["/home/t/tools", "/opt/own"])
def test_a_dockerd_beside_the_rootless_program_is_not_the_engine(folder):
    got = own(f"{folder}/dockerd-rootless.sh", dockerd=f"{folder}/dockerd")
    assert "docker-engine" not in got.installed
    assert "docker-engine" in own(dockerd="/opt/engine/dockerd").installed


@pytest.mark.parametrize(
    ("socket", "command"),
    [
        ("/run/user/1000/podman/podman.sock", "`systemctl --user start podman.socket`"),
        ("/run/podman/podman.sock", "`sudo systemctl start podman.socket`"),
    ],
)
def test_podmans_address_is_podman_with_the_command_for_that_socket(socket, command):
    host = f"unix://{socket}"
    got = own(said=down(host), env={"DOCKER_HOST": host}, dockerd=None, podman="/usr/bin/podman",
              context="default")  # fmt: skip
    what, todo = words(got)
    assert (got.way, got.name) == (LOOK, "podman") and "Podman's address" in what
    assert command in todo and "without root" not in todo


def test_the_systems_podman_that_lets_only_root_in_is_no_docker_group():
    host = "unix:///run/podman/podman.sock"
    said = f"permission denied while trying to connect to the docker API at {host}"
    got = own(said=said, env={"DOCKER_HOST": host}, dockerd=None, podman="/usr/bin/podman")
    assert got.way == LOOK and not got.has_group
    todo = words(got)[1]
    assert "usermod" not in todo and "set DOCKER_HOST to that socket" in todo


def test_podman_that_docker_does_not_ask_needs_docker_set_to_it():
    todo = words(case(down(ENGINE), "linux", which=["podman"], context="default"))[1]
    assert "If docker should use Podman" in todo and "set DOCKER_HOST to that socket" in todo


@pytest.mark.parametrize("files", [[], ["/Applications/OrbStack.app"]])
def test_a_variable_that_names_the_default_context_is_the_default(files):
    got = case(down(ENGINE), "macos", *files, context="default", env={"DOCKER_CONTEXT": "default"})
    assert got.way == (SELECT if files else INSTALL)
    assert "unset DOCKER_CONTEXT" in words(got)[1]


def test_both_variables_are_unset():
    env = {"DOCKER_HOST": FAR, "DOCKER_CONTEXT": "far"}
    todo = words(case(down(FAR), "linux", "/usr/bin/dockerd", context="default", env=env))[1]
    assert "unset DOCKER_HOST and DOCKER_CONTEXT, also where your shell sets them" in todo


@pytest.mark.parametrize("brew", [True, False])
def test_colimas_docker_command_needs_homebrew(brew):
    which = ["brew"] if brew else []
    todo = words(case("", "macos", "/usr/local/bin/colima", which=which, rc=127))[1]
    assert ("Install Homebrew (https://brew.sh)" in todo) is not brew
    assert "brew install docker" in todo


def test_the_wording_of_a_context_and_of_a_second_way():
    got = case(down(FAR), "wsl2", WSL, "/usr/bin/dockerd", context="far")
    what, todo = words(got)
    assert what.startswith("docker uses the context `far`, which doesn't answer.")
    assert ". Or start Docker Engine" in todo and "Or:" not in todo
