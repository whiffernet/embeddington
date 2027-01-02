"""The ladder's branch matrix: platform x installed/down/absent x consent x outcome.

FakeRun replies from a queue; when the queue is empty it returns rc=0 — so every test
that needs "docker stays down" must queue enough DOWN results explicitly.
"""

import io
import subprocess
from pathlib import Path

import pytest
from rich.console import Console

from installer import docker_ladder, errors
from installer.runner import RunResult
from tests.installer.conftest import FakeRun

DOWN = RunResult(1, "", "Cannot connect to the Docker daemon")
UP = RunResult(0, "", "")
OK = RunResult(0, "", "")
FAILED = RunResult(100, "", "E: Unable to locate package")
ABSENT = RunResult(127, "", "command not found: docker")
# What docker says when it runs and the user may not open its socket: 29 and later, and before.
REFUSED = RunResult(
    1,
    "",
    "permission denied while trying to connect to the docker API at unix:///var/run/docker.sock",
)
REFUSED_BEFORE_29 = RunResult(
    1,
    "",
    "ERROR: Got permission denied while trying to connect to the Docker daemon socket at "
    'unix:///var/run/docker.sock: Get "http://%2Fvar%2Frun%2Fdocker.sock/v1.24/info": dial unix '
    "/var/run/docker.sock: connect: permission denied\nerrors pretty printing info",
)

# The two read-only probes diagnose() fires after a failing `docker info`
# (`docker context inspect`, then `docker context ls`). Splice these in wherever the
# first info result is DOWN, so a queue meant for the ladder's own calls isn't silently
# consumed by the diagnosis — an exhausted FakeRun returns rc=0 and would mask the rest.
NO_CONTEXT = [RunResult(1, "", "unknown command"), RunResult(1, "", "unknown command")]


def console():
    return Console(file=io.StringIO(), force_terminal=False, width=100)


def docker_and_systemctl(name):
    return f"/usr/bin/{name}" if name in ("docker", "systemctl") else None


ORBSTACK_APP = "/Applications/OrbStack.app"


def there(*files):
    """An `exists` for a computer with these files."""
    return lambda path: str(path) in files


def brew_only(name):
    return "/opt/homebrew/bin/brew" if name == "brew" else None


def ensure(
    run,
    *,
    platform="macos",
    assume_yes=False,
    which=lambda n: None,
    answers=(),
    os_release="",
    wait_seconds=10,
    exists=lambda path: False,
    env=None,
):
    it = iter(answers)
    docker_ladder.ensure_docker(
        console(),
        run,
        platform=platform,
        assume_yes=assume_yes,
        which=which,
        os_release_text=os_release,
        input_fn=lambda: next(it),
        sleep=lambda s: None,
        wait_seconds=wait_seconds,
        exists=exists,
        env={"PATH": "/usr/bin"} if env is None else env,
        home="/home/tester",
    )


def joined(run):
    return [" ".join(c["cmd"]) for c in run.calls]


def ensure_with_console(
    run,
    *,
    platform="macos",
    assume_yes=False,
    which=lambda n: None,
    answers=(),
    os_release="",
    wait_seconds=10,
    exists=lambda path: False,
    env=None,
):
    """Like ensure(), but also returns the console's captured output text and any
    SetupError raised (instead of letting it propagate) so callers can assert on both.
    """
    it = iter(answers)
    c = console()
    err = None
    try:
        docker_ladder.ensure_docker(
            c,
            run,
            platform=platform,
            assume_yes=assume_yes,
            which=which,
            os_release_text=os_release,
            input_fn=lambda: next(it),
            sleep=lambda s: None,
            wait_seconds=wait_seconds,
            exists=exists,
            env={"PATH": "/usr/bin"} if env is None else env,
            home="/home/tester",
        )
    except errors.SetupError as exc:
        err = exc
    return c.file.getvalue(), err


def assert_every_sudo_was_displayed(run, out):
    """Pin the invariant: no sudo command runs without first being echoed to the console."""
    for call in run.calls:
        if call["cmd"][0] == "sudo":
            assert "I'd run: " + " ".join(call["cmd"]) in out


def test_detect_platform():
    assert docker_ladder.detect_platform(sys_platform="darwin", proc_version_text="") == "macos"
    assert (
        docker_ladder.detect_platform(
            sys_platform="linux", proc_version_text="Linux version 5.15 microsoft-standard-WSL2"
        )
        == "wsl2"
    )
    assert (
        docker_ladder.detect_platform(sys_platform="linux", proc_version_text="Linux 6.1")
        == "linux"
    )


def test_daemon_already_up_verifies_compose_and_returns():
    run = FakeRun([UP, OK])  # docker info, docker compose version
    ensure(run, which=docker_and_systemctl)
    assert run.calls[0]["cmd"] == ["docker", "info"]
    assert run.calls[1]["cmd"] == ["docker", "compose", "version"]
    assert len(run.calls) == 2


def test_daemon_up_but_compose_plugin_missing_is_emb23():
    run = FakeRun([UP, RunResult(1, "", "'compose' is not a docker command")])
    with pytest.raises(errors.SetupError) as exc:
        ensure(run, which=docker_and_systemctl)
    assert exc.value.code == "EMB-23"


def test_daemon_down_macos_enter_then_recovers():
    # installed, down; user presses Enter after starting it; two polls then up.
    run = FakeRun([DOWN, *NO_CONTEXT, DOWN, UP, OK])
    ensure(
        run,
        platform="macos",
        which=lambda n: "/usr/bin/docker" if n == "docker" else None,
        answers=("",),
    )
    assert run.calls[-1]["cmd"] == ["docker", "compose", "version"]


def test_daemon_down_linux_offers_consented_start():
    run = FakeRun([DOWN, *NO_CONTEXT, OK, UP, OK])  # info, diag, start, poll, compose
    ensure(run, platform="linux", which=docker_and_systemctl, answers=("y",))
    assert "sudo systemctl start docker" in joined(run)


def test_daemon_down_wsl2_without_systemd_uses_service():
    def no_systemd(n):
        return "/usr/bin/docker" if n == "docker" else None

    run = FakeRun([DOWN, *NO_CONTEXT, OK, UP, OK])
    ensure(run, platform="wsl2", which=no_systemd, answers=("y",))
    assert "sudo service docker start" in joined(run)


def test_daemon_down_times_out_as_emb21():
    run = FakeRun([DOWN, *NO_CONTEXT] + [DOWN] * 50)
    with pytest.raises(errors.SetupError) as exc:
        ensure(
            run,
            platform="macos",
            which=lambda n: "/usr/bin/docker" if n == "docker" else None,
            answers=("",),
            wait_seconds=10,
        )
    assert exc.value.code == "EMB-21"


def test_absent_runtime_under_assume_yes_is_emb20():
    run = FakeRun([ABSENT])
    with pytest.raises(errors.SetupError) as exc:
        ensure(run, assume_yes=True)
    assert exc.value.code == "EMB-20"


def test_macos_without_brew_is_emb22():
    run = FakeRun([ABSENT])
    with pytest.raises(errors.SetupError) as exc:
        ensure(run, which=lambda name: None)  # neither docker nor brew
    assert exc.value.code == "EMB-22"


def test_macos_orbstack_consented_install_runs_brew_then_waits():
    run = FakeRun([ABSENT, OK, DOWN, UP, OK])  # info, brew install, poll, poll, compose

    def installed(path):  # the app is there once Homebrew has run
        return len(run.calls) > 1 and str(path) == ORBSTACK_APP

    ensure(run, which=brew_only, answers=("o", "y", ""), exists=installed)
    brew_call = run.calls[1]["cmd"]
    assert brew_call[:2] == ["brew", "install"] and "orbstack" in brew_call
    assert run.calls[1]["stream"] is True  # user watches the install live


def test_macos_orbstack_command_level_decline_is_emb20():
    # Menu choice "o" but 'n' at the displayed-command consent: NOTHING must run.
    run = FakeRun([ABSENT])
    with pytest.raises(errors.SetupError) as exc:
        ensure(run, which=brew_only, answers=("o", "n"))
    assert exc.value.code == "EMB-20"
    assert not any(c.startswith("brew") for c in joined(run))


def test_macos_colima_is_guide_only_emb22():
    run = FakeRun([ABSENT])
    with pytest.raises(errors.SetupError) as exc:
        ensure(run, which=brew_only, answers=("c",))
    assert exc.value.code == "EMB-22"
    assert not any(c.startswith("brew") for c in joined(run))


def test_macos_docker_desktop_is_guide_only_emb22():
    run = FakeRun([ABSENT])
    with pytest.raises(errors.SetupError) as exc:
        ensure(run, which=brew_only, answers=("d",))
    assert exc.value.code == "EMB-22"


def test_macos_menu_none_is_emb20():
    run = FakeRun([ABSENT])
    with pytest.raises(errors.SetupError) as exc:
        ensure(run, which=brew_only, answers=("n",))
    assert exc.value.code == "EMB-20"


def test_linux_apt_consented_install_start_verify():
    run = FakeRun([ABSENT, OK, OK, UP, OK])  # info, apt install, start, poll, compose
    out, err = ensure_with_console(
        run,
        platform="linux",
        which=lambda n: "/usr/bin/systemctl" if n == "systemctl" else None,
        os_release="ID=ubuntu\nID_LIKE=debian\n",
        answers=("y", "y"),  # install consent, start consent
    )
    assert err is None
    cmds = joined(run)
    assert any("apt-get install" in c and c.startswith("sudo") for c in cmds)
    assert "sudo systemctl start docker" in cmds
    assert cmds[-1] == "docker compose version"
    assert_every_sudo_was_displayed(run, out)


def test_linux_apt_install_failure_is_emb23_not_declined():
    # The package may not exist on this release (e.g. docker-compose-v2 on jammy):
    # an install FAILURE must not be reported as the user declining (EMB-20).
    run = FakeRun([ABSENT, FAILED])
    with pytest.raises(errors.SetupError) as exc:
        ensure(
            run, platform="linux", which=lambda n: None, os_release="ID=ubuntu\n", answers=("y",)
        )
    assert exc.value.code == "EMB-23"


def test_linux_group_denied_after_install_is_emb21_with_usermod_offer():
    # Daemon comes up but the user's socket access doesn't (fresh docker group).
    # Plain `docker info` fails through the timeout; `sudo docker info` succeeds.
    run = FakeRun([ABSENT, OK, OK, DOWN, DOWN, OK, OK])
    # info, apt install, start, poll, poll(timeout), sudo docker info, usermod
    out, err = ensure_with_console(
        run,
        platform="linux",
        which=lambda n: "/usr/bin/systemctl" if n == "systemctl" else None,
        os_release="ID=ubuntu\n",
        answers=("y", "y", "y", "y"),  # install, start, diagnostic, usermod
        wait_seconds=10,
    )
    assert err is not None
    assert err.code == "EMB-21"
    assert "log out" in err.fix.lower() or "newgrp" in err.fix
    assert any("usermod -aG docker" in c for c in joined(run))
    assert_every_sudo_was_displayed(run, out)


def test_linux_declined_start_falls_back_to_manual_wait():
    # Install consented; the daemon-start offer is declined; user presses Enter after
    # starting it themselves; the poll immediately finds it up.
    run = FakeRun([ABSENT, OK, UP, OK])  # info, apt install, poll(up), compose
    ensure(
        run,
        platform="linux",
        which=lambda n: "/usr/bin/systemctl" if n == "systemctl" else None,
        os_release="ID=ubuntu\n",
        answers=("y", "n", ""),  # install consent, start DECLINED, Enter at manual prompt
    )
    cmds = joined(run)
    assert not any("sudo systemctl start" in c for c in cmds)
    assert cmds[-1] == "docker compose version"


def test_declined_diagnostic_raises_plain_emb21_without_sudo_info():
    # Same group-denied setup, but the diagnostic consent is declined: the original
    # EMB-21 wait error must still surface, and `sudo docker info` must never run.
    run = FakeRun([ABSENT, OK, OK, DOWN, DOWN])
    # info, apt install, start, poll, poll(timeout) — no diagnostic, no usermod
    with pytest.raises(errors.SetupError) as exc:
        ensure(
            run,
            platform="linux",
            which=lambda n: "/usr/bin/systemctl" if n == "systemctl" else None,
            os_release="ID=ubuntu\n",
            answers=("y", "y", "n"),  # install, start, diagnostic DECLINED
            wait_seconds=10,
        )
    assert exc.value.code == "EMB-21"
    assert not any("sudo docker info" in c for c in joined(run))


def waited(said, *, platform, first=None, assume_yes=True, answers=()):
    """How the ladder ends when docker is installed and says this until the time is up."""
    run = FakeRun([first or said, *NO_CONTEXT] + [said] * 50)
    return ensure_with_console(
        run, platform=platform, assume_yes=assume_yes, which=docker_and_systemctl, answers=answers,
        exists=there("/usr/bin/dockerd"),
    )[1]  # fmt: skip


GROUP_COMMAND = "sudo usermod -aG docker $USER"
STARTS_IT = (
    "Start it manually (open OrbStack/Docker Desktop, or `colima start`, or "
    "`sudo systemctl start docker`), then re-run the installer."
)


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
@pytest.mark.parametrize("said", [REFUSED, REFUSED_BEFORE_29], ids=["29", "before-29"])
def test_a_docker_that_refuses_this_user_gets_the_group_and_not_a_start(platform, said):
    err = waited(said, platform=platform)
    assert err.code == "EMB-21"
    assert err.friendly.startswith("Docker is running, but it refuses your user")
    assert "didn't answer" not in err.friendly and "permission denied" in err.friendly
    assert f"`{GROUP_COMMAND}`" in err.fix and "systemctl start" not in err.fix
    # The two things that make people think it didn't work.
    assert "log out and back in" in err.fix and "AI assistant" in err.fix


@pytest.mark.parametrize("assume_yes", [True, False], ids=["unattended", "a-person"])
def test_the_wait_for_a_docker_that_refuses_does_not_ask_for_a_start(assume_yes):
    run = FakeRun([REFUSED, *NO_CONTEXT] + [REFUSED] * 50)
    said, err = ensure_with_console(
        run, platform="linux", assume_yes=assume_yes, which=docker_and_systemctl,
        answers=("n", ""),
    )  # fmt: skip
    said = " ".join(said.split())
    assert docker_ladder.REFUSES in said and "isn't answering" not in said
    assert "Start it" not in said and "for up to 10 seconds" in said
    assert ("Press Enter" in said) is not assume_yes and err.code == "EMB-21"
    down = waited_words(DOWN, platform="linux")
    assert "Start it (open OrbStack/Docker Desktop" in down and docker_ladder.REFUSES not in down


def waited_words(said, *, platform):
    """What the ladder prints while docker is installed and says this until the time is up."""
    run = FakeRun([said, *NO_CONTEXT] + [said] * 50)
    out = ensure_with_console(run, platform=platform, assume_yes=True, which=docker_and_systemctl)
    return " ".join(out[0].split())


def test_a_docker_that_refuses_after_it_was_started_is_told_by_its_last_words():
    """The first answer is from before the start, and says that nothing runs."""
    err = waited(REFUSED, platform="linux", first=DOWN, assume_yes=False, answers=("n", "", "n"))
    assert err.friendly.startswith("Docker is running, but it refuses your user")
    assert "docker said: permission denied" in err.friendly and "Cannot connect" not in err.friendly


@pytest.mark.parametrize(
    ("platform", "said"),
    [
        ("macos", REFUSED),  # a Mac has no docker group
        ("linux", DOWN),
        ("wsl2", DOWN),
        # Denied, but not at the socket the docker group is for.
        (
            "linux",
            RunResult(
                1,
                "",
                "WARNING: Error loading config file: open /home/t/.docker/config.json: "
                "permission denied\nCannot connect to the Docker daemon at "
                "unix:///var/run/docker.sock. Is the docker daemon running?",
            ),
        ),
        ("linux", RunResult(1, "", "t@10.0.0.2: Permission denied (publickey).")),
    ],
    ids=["a-mac", "down", "down-in-wsl", "its-config-file", "ssh"],
)
def test_every_other_daemon_that_does_not_answer_keeps_its_words(platform, said):
    err = waited(said, platform=platform)
    assert err.code == "EMB-21"
    assert err.friendly == (
        f"The Docker daemon didn't answer within 10 seconds.\n\ndocker said: {said.err}"
    )
    assert err.fix == STARTS_IT


def test_a_denied_rootless_socket_is_not_for_the_group_and_the_engine_is_named():
    said = (
        "permission denied while trying to connect to the docker API at "
        "unix:///run/user/1000/docker.sock"
    )
    err = waited(RunResult(1, "", said), platform="linux")
    assert err.code == "EMB-21" and said in err.friendly and "usermod" not in err.fix
    assert "If Docker Engine is the one that runs" in err.fix
    assert "`docker context use default`" in err.fix


def test_a_no_to_the_check_with_sudo_still_ends_in_the_group():
    """Docker said it itself, so that check isn't needed to know it."""
    run = FakeRun([DOWN, *NO_CONTEXT, OK, REFUSED, REFUSED])
    # info, two probes, start, poll, poll(timeout)
    _, err = ensure_with_console(
        run, platform="linux", which=docker_and_systemctl, answers=("y", "n")
    )
    assert err.friendly.startswith("Docker is running, but it refuses your user")
    assert f"`{GROUP_COMMAND}`" in err.fix and "sudo docker info" not in joined(run)


def test_a_refusal_is_waited_for_as_long_as_any_other():
    """Somebody may be starting it just now, and its socket opens to them a moment later."""
    run = FakeRun([REFUSED, *NO_CONTEXT, REFUSED, UP, OK])
    ensure(run, platform="linux", assume_yes=True, which=docker_and_systemctl)
    assert joined(run)[-1] == "docker compose version"


def test_the_card_for_a_refused_user_is_in_the_troubleshooting_page():
    page = (Path(__file__).resolve().parents[2] / "docs" / "troubleshooting.md").read_text()
    entry = " ".join(page.split('<a id="emb-21"></a>')[1].split("<a id=")[0].split())
    err = waited(REFUSED, platform="linux")
    assert f'"{err.friendly.split(":")[0]}"' in entry
    assert f"`{GROUP_COMMAND}`" in entry and "`newgrp docker`" in entry


@pytest.mark.parametrize("added", [True, False])
def test_the_group_offer_ends_in_the_same_words_as_the_unattended_card(added):
    """With the command only for who hasn't just run it."""
    run = FakeRun([DOWN, *NO_CONTEXT, OK, REFUSED, REFUSED, OK, OK])
    # info, two probes, start, poll, poll(timeout), sudo docker info, usermod
    answers = ("y", "y", "y" if added else "n")  # start, diagnostic, usermod
    _, err = ensure_with_console(run, platform="linux", which=docker_and_systemctl, answers=answers)
    alone = waited(REFUSED, platform="linux")
    assert err.friendly.splitlines()[0] == alone.friendly.splitlines()[0]
    assert any("usermod" in c for c in joined(run)) is added
    assert (GROUP_COMMAND in err.fix) is not added
    assert alone.fix.endswith(err.fix) if added else alone.fix == err.fix


def test_linux_unknown_distro_is_emb23():
    run = FakeRun([ABSENT])
    with pytest.raises(errors.SetupError) as exc:
        ensure(run, platform="linux", which=lambda n: None, os_release="ID=slackware\n")
    assert exc.value.code == "EMB-23"


def test_linux_install_declined_is_emb20():
    run = FakeRun([ABSENT])
    with pytest.raises(errors.SetupError) as exc:
        ensure(
            run, platform="linux", which=lambda n: None, os_release="ID=ubuntu\n", answers=("n",)
        )
    assert exc.value.code == "EMB-20"


# --- the guard cli.main() routes on must agree with this module (issue #87) ---


def test_an_installed_but_stopped_runtime_is_never_an_install_path():
    """cli.main() now runs this ladder BEFORE routing when Docker is present but not
    answering, deciding "present" from `docker info` rc != 127 (runner's missing-binary
    contract). That is safe only while this module's own branch — install when
    `which("docker")` is None, start when it isn't — agrees with it. If the two ever
    drift, a runtime INSTALL would run ahead of preflight's disk and port gates.

    macOS is where it would hurt: the install path here brew-installs OrbStack or guides
    Colima. With the binary present, none of that may happen — only "start it, I'll wait".
    """
    run = FakeRun([DOWN, *NO_CONTEXT, DOWN, UP, OK])
    ensure(
        run,
        platform="macos",
        which=lambda n: "/usr/local/bin/docker" if n == "docker" else None,
        answers=("",),
    )
    issued = [" ".join(c["cmd"]) for c in run.calls]
    assert not [c for c in issued if "brew" in c], f"installed a runtime: {issued}"
    assert all(c.startswith("docker ") for c in issued), issued


def test_an_absent_binary_still_reaches_the_install_ladder():
    """The other half of the same agreement: with no binary, cli.main() deliberately does
    NOT pre-run this ladder, because this is the path that installs things."""
    run = FakeRun([DOWN, *NO_CONTEXT])
    with pytest.raises(errors.SetupError):
        ensure(run, platform="macos", which=lambda n: None, answers=("x",))


# --- finding a runtime that is already here, before offering to install one (#119) ---

ORB = "/home/tester/.orbstack/bin/docker"
CTX_INSPECT = RunResult(
    0,
    '[{"Name": "desktop-linux", "Endpoints": {"docker": '
    '{"Host": "unix:///Users/u/.docker/run/docker.sock"}}}]',
    "",
)
CTX_LS = RunResult(0, "default\ndesktop-linux\norbstack\n", "")


# A location NOT in docker_probe.CANDIDATE_PATHS: sensing cannot find it, so the menu
# is reached and the "point me at it" option is the only way through — which is the
# whole case that option exists for.
CUSTOM = "/opt/custom/bin/docker"


def only_orbstack(path):
    return str(path) == ORB


def only_custom(path):
    return str(path) == CUSTOM


def test_offpath_runtime_is_adopted_instead_of_offering_an_install():
    """The reported OrbStack shape: installed, daemon fine, simply not on this PATH."""
    run = FakeRun([DOWN, UP, OK])  # info (no PATH docker), info (adopted), compose
    out, err = ensure_with_console(run, which=lambda n: None, exists=only_orbstack)
    assert err is None
    assert not any("brew" in c for c in joined(run)), joined(run)
    assert "Which one shall we set up?" not in out
    assert ORB in out


def test_adopting_puts_the_binarys_directory_on_path_for_children():
    """stack.py's `docker compose` and cron.py's which() both depend on this."""
    env = {"PATH": "/usr/bin"}
    ensure(FakeRun([DOWN, UP, OK]), which=lambda n: None, exists=only_orbstack, env=env)
    assert env["PATH"].split(":")[-1] == "/home/tester/.orbstack/bin"


def test_env_override_is_adopted_by_the_ladder():
    env = {"PATH": "/usr/bin", "EMBEDDINGTON_DOCKER_BIN": "/opt/weird/docker"}
    ensure(
        FakeRun([DOWN, UP, OK]),
        which=lambda n: None,
        exists=lambda p: str(p) == "/opt/weird/docker",
        env=env,
    )
    assert env["PATH"].split(":")[-1] == "/opt/weird"


def test_adopted_runtime_with_a_down_daemon_starts_the_wait_not_the_menu():
    run = FakeRun([DOWN, DOWN, *NO_CONTEXT, UP, OK])
    out, err = ensure_with_console(run, which=lambda n: None, exists=only_orbstack, answers=("",))
    assert err is None
    assert "daemon isn't answering" in out
    assert not any("brew" in c for c in joined(run))


def test_menu_offers_pointing_at_an_existing_runtime():
    out, _ = ensure_with_console(FakeRun([ABSENT]), which=brew_only, answers=("n",))
    assert "not on my PATH" in out


def test_pointing_at_a_valid_binary_adopts_it_and_installs_nothing():
    run = FakeRun([ABSENT, OK, UP, OK])  # info, <path> --version, info, compose
    env = {"PATH": "/usr/bin"}
    out, err = ensure_with_console(
        run, which=brew_only, exists=only_custom, env=env, answers=("p", CUSTOM)
    )
    assert err is None
    assert f"{CUSTOM} --version" in joined(run)
    assert not any("brew" in c for c in joined(run))
    assert env["PATH"].split(":")[-1] == "/opt/custom/bin"


def test_pointing_at_nothing_is_emb22_and_names_the_path():
    """[CRITIC] EMB-22, not EMB-20: the user aimed and missed, they didn't decline."""
    _, err = ensure_with_console(
        FakeRun([ABSENT]), which=brew_only, exists=lambda p: False, answers=("p", "/nope/docker")
    )
    assert err.code == "EMB-22"
    assert "/nope/docker" in err.friendly


def test_pointing_at_something_that_isnt_a_docker_client_is_emb22():
    run = FakeRun([ABSENT, RunResult(1, "", "not an executable")])
    _, err = ensure_with_console(run, which=brew_only, exists=only_custom, answers=("p", CUSTOM))
    assert err.code == "EMB-22"
    assert "docker client" in err.friendly


# --- saying WHY the daemon isn't answering (#119) ---


def test_stale_context_is_named_before_the_user_is_told_to_wait():
    """The Docker-Desktop-to-OrbStack migration shape: the daemon is up, the client is
    dialing a socket that no longer exists. Telling them to start it wastes the wait."""
    run = FakeRun([DOWN, CTX_INSPECT, CTX_LS, UP, OK])
    out, err = ensure_with_console(
        run,
        which=lambda n: "/usr/local/bin/docker" if n == "docker" else None,
        answers=("",),
        exists=there(ORBSTACK_APP),
    )
    assert err is None
    assert "unix:///Users/u/.docker/run/docker.sock" in out
    assert "desktop-linux" in out
    assert "docker context use orbstack" in out


def test_emb21_carries_the_endpoint_and_the_context_hint():
    run = FakeRun([DOWN, CTX_INSPECT, CTX_LS] + [DOWN] * 20)
    _, err = ensure_with_console(
        run,
        which=lambda n: "/usr/local/bin/docker" if n == "docker" else None,
        answers=("",),
        wait_seconds=10,
        exists=there(ORBSTACK_APP),
    )
    assert err.code == "EMB-21"
    assert "unix:///Users/u/.docker/run/docker.sock" in err.friendly
    assert "docker context use orbstack" in err.fix


def test_a_hung_daemon_reads_as_a_timeout_not_a_missing_runtime():
    """An unbounded `docker info` made a cold-starting daemon look like a frozen
    installer; it must now come back as its own, stated, outcome."""
    import subprocess

    inner = FakeRun([UP, UP, DOWN, DOWN, DOWN, DOWN, DOWN])
    calls = {"n": 0}

    def hangs_once(cmd, **kwargs):
        if list(cmd) == ["docker", "info"] and calls["n"] == 0:
            calls["n"] += 1
            raise subprocess.TimeoutExpired(cmd, 20)
        return inner(cmd, **kwargs)

    hangs_once.calls = inner.calls
    out, err = ensure_with_console(
        hangs_once,
        which=lambda n: "/usr/local/bin/docker" if n == "docker" else None,
        answers=("",),
        wait_seconds=10,
    )
    assert "no answer within the timeout" in out
    assert "Which one shall we set up?" not in out


# --- the adopted directory must survive all the way into the nightly job (#129) ---


def test_adopted_directory_reaches_the_cron_line():
    """[CRITIC] #120 claimed adoption "records its location in the nightly job" and
    nothing pinned it. The chain holds only because ensure_docker (cli.py) runs BEFORE
    install_cron, and because cron._docker_dir resolves through shutil.which — which
    reads os.environ live rather than a PATH captured at import. Reorder those, or
    capture the PATH, and the nightly job silently stops finding docker: it then fails
    every night into a log nobody reads, which is the exact failure class #119 was about.
    """
    from installer import cron

    env = {"PATH": "/usr/bin:/bin"}
    ensure(FakeRun([DOWN, UP, OK]), which=lambda n: None, exists=only_orbstack, env=env)

    # Stand in for shutil.which reading the environment ensure_docker just mutated.
    def which_from(name):
        for directory in env["PATH"].split(":"):
            if directory == "/home/tester/.orbstack/bin" and name == "docker":
                return ORB
        return None

    line = cron.cron_line(Path("/home/tester/embeddington"), which=which_from)
    assert "PATH=/home/tester/.orbstack/bin:$PATH" in line


def test_adoption_appends_rather_than_shadowing_the_users_own_tools():
    """OrbStack's own shell init appends (`export PATH="$PATH":~/.orbstack/bin`), and so
    should we. Adoption only happens when which("docker") already returned None, so there
    is no competing docker to order against — and prepending would put a directory we do
    not own ahead of every one of the user's for the rest of the process.
    """
    env = {"PATH": "/usr/bin:/bin"}
    ensure(FakeRun([DOWN, UP, OK]), which=lambda n: None, exists=only_orbstack, env=env)

    entries = env["PATH"].split(":")
    assert entries[0] == "/usr/bin", entries
    assert entries[-1] == "/home/tester/.orbstack/bin", entries


ORB_BIN = "/home/tester/.orbstack/bin/docker"
DESKTOP_BIN = "/usr/local/bin/docker"


def both_on_disk(path):
    return str(path) in (ORB_BIN, DESKTOP_BIN)


def test_ladder_adopts_the_binary_that_answers():
    """Issue 134: first-on-disk is not first-that-answers."""
    env = {"PATH": "/usr/bin"}
    # info (no PATH docker), probe orbstack (down), probe desktop (up), info after adopt, compose
    run = FakeRun([DOWN, DOWN, UP, UP, OK])
    out, err = ensure_with_console(run, which=lambda n: None, exists=both_on_disk, env=env)
    assert err is None
    assert env["PATH"].split(":")[-1] == "/usr/local/bin"
    assert f"Found docker at {DESKTOP_BIN}" in out.replace("\n", "")
    probes = [c["cmd"] for c in run.calls if c["cmd"][1:] == ["info"] and c["cmd"][0] != "docker"]
    assert probes == [[ORB_BIN, "info"], [DESKTOP_BIN, "info"]]


def test_ladder_falls_back_to_first_on_disk_when_none_answer():
    env = {"PATH": "/usr/bin"}
    run = FakeRun([DOWN, DOWN, DOWN, DOWN, *NO_CONTEXT, UP, OK])
    ensure(run, which=lambda n: None, exists=both_on_disk, env=env, answers=("",))
    assert env["PATH"].split(":")[-1] == "/home/tester/.orbstack/bin"


def test_ladder_probe_uses_a_five_second_timeout():
    seen = []

    def run(cmd, **kw):
        seen.append((list(cmd), kw.get("timeout")))
        return DOWN if len(seen) == 1 else UP

    ensure(run, which=lambda n: None, exists=both_on_disk)
    assert ([ORB_BIN, "info"], 5) in seen


def test_the_wait_for_the_daemon_is_said_in_a_log():
    """Through the app's pipe the spinner prints nothing, so the wait has to be a line."""
    answers = iter([RunResult(1, "", "down")] * 8 + [RunResult(0, "", "")])
    console = Console(file=io.StringIO(), force_terminal=False, width=100)
    # Each check can take a while of its own, so the time said is the clock's.
    clock = iter(range(0, 1000, 20))
    docker_ladder._wait_for_daemon(
        console,
        lambda *_a, **_k: next(answers),
        lambda _s: None,
        wait_seconds=600,
        clock=lambda: next(clock),
    )
    said = [line for line in console.file.getvalue().splitlines() if line.strip()]
    assert said[0] == "Waiting for your container runtime to start. The Dude abides."
    assert said[1:3] == [
        "Still waiting for your container runtime: 1m 00s so far.",
        "Still waiting for your container runtime: 1m 40s so far.",
    ]


def _waits(wait_seconds, *, takes=0, hangs=False):
    """Wait for a runtime that never comes; each question ``takes`` seconds or hangs.

    Returns:
        The seconds the wait took, the limit of each question, and the error.
    """
    now, limits = [0], []

    def run(_cmd, timeout=None, **_how):
        limits.append(timeout)
        now[0] += timeout if hangs else takes
        if hangs:
            raise subprocess.TimeoutExpired("docker info", timeout)
        return RunResult(1, "", "down")

    def sleep(seconds):
        now[0] += seconds

    con = Console(file=io.StringIO(), force_terminal=False, width=200)
    with pytest.raises(errors.SetupError) as caught:
        docker_ladder._wait_for_daemon(con, run, sleep, wait_seconds, clock=lambda: now[0])
    return now[0], limits, caught.value


def test_a_docker_that_hangs_while_it_starts_doesnt_hold_the_wait_forever():
    took, limits, err = _waits(120, hangs=True)
    assert err.code == "EMB-21" and set(limits) == {30}
    assert 120 <= took <= 120 + 30 + docker_ladder.POLL_SECONDS


@pytest.mark.parametrize("takes", [0, 10, 29])
def test_the_time_docker_takes_to_say_no_counts_too(takes):
    took, _limits, _err = _waits(600, takes=takes)
    assert 600 <= took <= 600 + takes + docker_ladder.POLL_SECONDS


@pytest.mark.parametrize("seconds, said", [(120, "120 seconds"), (600, "10 minutes")])
def test_the_error_says_how_long_it_waited(seconds, said):
    took, _limits, err = _waits(seconds)
    assert took == seconds and f"didn't answer within {said}." in err.friendly


def test_wsl2_recommends_docker_engine_inside():
    said, err = ensure_with_console(
        FakeRun([ABSENT]), platform="wsl2", answers=("n",), os_release="ID=ubuntu\n"
    )
    said = " ".join(said.split())
    assert (
        "WSL2 detected. I can install Docker Engine inside this Linux system. Docker Desktop on "
        "Windows works too, with WSL integration turned on:"
    ) in said
    assert "asiest path" not in said and err.code == "EMB-20"
