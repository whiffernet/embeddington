"""The Docker ladder: get from "no runtime / daemon down" to a working `docker compose`.

Rules: nothing installs without displayed-command consent; sudo is stated before the
prompt; a DECLINED install is EMB-20, a FAILED one EMB-23, a guide-only path EMB-22 —
never conflated ([CRITIC]: a missing package must not be reported as the user saying
no); the ladder never uninstalls or reconfigures an existing runtime; and success means
BOTH `docker info` and `docker compose version` work, because several install routes
ship without the compose v2 plugin and every later step runs `docker compose <cmd>`.

Finding a runtime that is already here comes BEFORE offering to install one. A docker
that exists on disk but isn't on this shell's PATH used to read as "no container runtime
found", and the user was offered an install of the runtime they already had — the
reported shape being OrbStack, whose CLI lives in ~/.orbstack/bin and reaches PATH only
through a shell-init edit that a non-login shell never reads. When such a binary is found
(sensed, or pointed at by the user) its directory goes on this PROCESS's PATH: every
later `docker compose` call resolves, and cron._docker_dir() records the right directory
for the nightly job. The user's shell profile is never touched — the ladder reconfigures
nothing on their behalf, it just uses what is there for the duration of the run.

Diagnosis happens exactly once, on the first failing `docker info`, and the result is
threaded down. Probing inside the poll loop would spend two subprocess calls every five
seconds to re-learn the same fact. The loop does keep what docker itself said last, which
costs nothing: a daemon that was started in the meantime can refuse this user.
"""

import getpass
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

from installer import docker_probe, path_shim, ui
from installer.errors import SetupError
from installer.waiting import Waiting

POLL_SECONDS = 5


def detect_platform(*, sys_platform=None, proc_version_text=None):
    """Return "macos", "wsl2", or "linux"."""
    sys_platform = sys.platform if sys_platform is None else sys_platform
    if sys_platform == "darwin":
        return "macos"
    if proc_version_text is None:
        try:
            proc_version_text = Path("/proc/version").read_text()
        except OSError:
            proc_version_text = ""
    if "microsoft" in proc_version_text.lower():
        return "wsl2"
    return "linux"


def _docker_ok(run):
    """Cheap liveness check — rc only, never a diagnosis."""
    return run(["docker", "info"]).rc == 0


def _put_on_path(console, env, path):
    """Make an off-PATH docker usable for this process and everything it spawns.

    Process-local by design: children inherit os.environ, so `docker compose` in
    stack.py and `shutil.which("docker")` in cron.py both start working, while the
    user's shell profile is left exactly as they had it. cron.py reading the mutated
    environment is what gets the right directory into the nightly job's PATH= prefix —
    a chain that depends on ensure_docker running before install_cron, and is pinned by
    test_adopted_directory_reaches_the_cron_line.

    APPENDED, not prepended. We only get here when shutil.which("docker") already came
    back empty, so there is no competing docker to order against and appending resolves
    the same binary — while prepending would put a directory we do not own ahead of every
    one of the user's for the rest of the process, shadowing whatever else it contains.
    It is also what the runtime's own vendor does; OrbStack's shell init, read from a
    reporting user's machine, is exactly:

        export PATH="$PATH":/Users/<user>/.orbstack/bin
        fpath+=/Users/<user>/.orbstack/shell/completions/zsh

    That is also the evidence for adopting PATH and nothing else: no DOCKER_HOST, no
    context override, so there is no socket to fix up alongside it. Checked, not assumed.
    """
    directory = str(Path(path).parent)
    env["PATH"] = env.get("PATH", "") + os.pathsep + directory
    console.print(
        f"[green]Found docker at [bold]{path}[/bold][/green] — it isn't on this shell's "
        "PATH, so I'll use it for this run and record its location in the nightly job.\n"
        "  [dim]To make it permanent, add its directory to your shell profile.[/dim]"
    )


def _adopt_sensed(console, exists, env, home, run=None):
    """Look for a docker binary on disk and adopt it. Returns the Path, or None.

    Only locations that were actually stat'd are ever named — nothing is suggested on
    the strength of being a likely spot (see docker_probe).

    With several binaries on disk and a `run`, each is asked `info` (5 s, at most
    INFO_PROBE_BUDGET of them) and the first that answers is adopted: first on disk is not
    first that answers (issue 134). When none answers, or there is only one binary and so
    nothing to choose between, the first on disk is adopted as before.
    """
    candidates = docker_probe.find_docker_binaries(exists=exists, home=home, env=env)
    if not candidates:
        return None
    found = candidates[0]
    if run is not None and len(candidates) > 1:
        for path in candidates[: docker_probe.INFO_PROBE_BUDGET]:
            try:
                answered = run([str(path), "info"], timeout=docker_probe.INFO_PROBE_TIMEOUT).rc == 0
            except subprocess.TimeoutExpired:
                answered = False
            if answered:
                found = path
                break
    _put_on_path(console, env, found)
    return found


def _adopt_from_user(console, run, exists, env, input_fn):
    """Ask where an existing runtime lives, validate it, adopt it.

    Reached only from the macOS menu, and only when sensing found nothing: on Linux
    a distro docker lands in /usr/bin, which is on every PATH worth the name, so the
    prompt would be a tax on the common "genuinely nothing installed" case.

    Raises:
        SetupError: EMB-22 when the path is empty, absent, or doesn't run as a client.
            Not EMB-20 — the user did not decline anything, they aimed and missed.
    """
    console.print("Where is it? Full path to the docker binary, e.g. ~/.orbstack/bin/docker")
    console.print("> ", end="")
    raw = input_fn().strip()
    path = Path(raw).expanduser() if raw else None
    if path is None or not exists(path):
        raise SetupError(
            "EMB-22",
            f"There's no docker binary at {raw or '(nothing entered)'}.",
            "In a shell where docker works, `which docker` prints the path — use that, "
            "or set EMBEDDINGTON_DOCKER_BIN to it, then re-run the installer.",
        )
    # `--version` is client-side: it confirms this is a working docker CLI without
    # requiring a live daemon, which is very often exactly what is missing here.
    if run([str(path), "--version"]).rc != 0:
        raise SetupError(
            "EMB-22",
            f"{path} exists but doesn't run as a docker client.",
            "Point me at the docker CLI itself (not a wrapper or an app bundle), "
            "then re-run the installer.",
        )
    _put_on_path(console, env, path)
    return path


def _report_diagnosis(console, diag):
    """Show what could be established about a daemon that isn't answering.

    Silent when there was nothing to establish — an empty block would only pad the
    failure with unknowns.
    """
    if diag is None:
        return
    for line in docker_probe.summary_lines(diag):
        console.print(f"  [dim]{line}[/dim]")


def _start_cmd(which):
    """systemd-aware daemon start command ([CRITIC]: default WSL2 has no systemd)."""
    if which("systemctl") is not None:
        return ["sudo", "systemctl", "start", "docker"]
    return ["sudo", "service", "docker", "start"]


# Puts a user in the group that may use Docker on Linux; the user's name comes last.
_JOIN_GROUP = ("sudo", "usermod", "-aG", "docker")
# What is wrong when Docker runs and doesn't let this user in. EMB-21 says it here, and an
# approved install of Docker Engine ends in the same words (`installer.engine.appliers`).
REFUSES = "Docker is running, but it refuses your user: only the docker group may use it."
# How to start Docker Engine by hand, with systemd and without (WSL2 often has none).
START_ENGINE = "`sudo systemctl start docker` (or `sudo service docker start`)"


def group_fix(*, joined=False):
    """How a user gets into the docker group, for a Docker that `REFUSES` them.

    Args:
        joined: True when `_JOIN_GROUP` has just been run, so it isn't asked for.

    Returns:
        The sentences. They end with why it can seem not to have worked: a group counts for
        what is started after the next login.
    """
    join = f"Add your user to the group: `{' '.join(_JOIN_GROUP)} $USER`. "
    return (
        ("" if joined else join)
        + "The group counts only after you log out and back in (or run `newgrp docker`, for that "
        "one terminal). A program that is open already, such as an AI assistant, has to be "
        "started again too."
    )


_OPEN = {
    "orbstack": "Open OrbStack.",
    "docker-desktop": "Open Docker Desktop.",
    "rancher-desktop": "Open Rancher Desktop.",
    "colima": "Start it with `colima start`.",
    "docker-engine": f"Start it with {START_ENGINE}.",
}
_START_IT = "Start the one that belongs to it, on whichever computer that is."
_INSTALL_ONE = {
    True: "Install OrbStack, Docker Desktop or Colima.",
    False: "Install Docker Engine (https://docs.docker.com/engine/install/).",
}


def words(case):
    """Say why the container runtime can't be used, and what to do about it.

    Args:
        case: A `docker_probe.Case`.

    Returns:
        ``(what is wrong, what to do)``, in whole sentences. What comes after that, such as
        running the same command again, is the caller's to say. Where the case isn't certain,
        both hold for a runtime that is stopped and for one that is busy or somewhere else.
    """
    name = docker_probe.runtime_name(case.name)
    if case.kind == docker_probe.REFUSED:
        return REFUSES, group_fix()
    if case.windows:
        which, open_it = name, f"Open {name} on Windows"
        if case.name == "unknown":
            which = "Docker Desktop or Rancher Desktop"
            open_it = "Open the one you use"
        return (
            f"{which} on Windows doesn't answer here.",
            f"{open_it}, and check that its settings have WSL integration turned on for this "
            "distribution. If you don't use it any more, you can install Docker Engine here "
            "instead (https://docs.docker.com/engine/install/).",
        )
    if case.sign:
        start = case.start or _OPEN.get(case.name, _START_IT)
        return (
            f"No container runtime answered, but something here points to one: {case.sign}.",
            f"{start} If you don't have it any more, i{_INSTALL_ONE[case.mac][1:]}",
        )
    if case.instead:
        other = docker_probe.runtime_name(case.instead)
        select = f"`docker context use {docker_probe.CONTEXTS[case.instead]}`"
        return (
            f"docker is set to use {name}, which wasn't found on this computer.",
            f"{other} is here: start it, and select it with {select}.",
        )
    if case.kind == docker_probe.STOPPED and case.name in _OPEN:
        return f"{name} is installed, but it doesn't answer.", _OPEN[case.name]
    if case.kind == docker_probe.NOT_INSTALLED:
        return "No container runtime was found.", "Install one, or start the one you have."
    if case.kind == docker_probe.CLIENT_ONLY:
        engine = case.name == "docker-engine"
        what = f"docker is set to use {name}, which wasn't found on this computer."
        if engine or case.name == "unknown":
            what = "The docker command is here, but no container runtime was found behind it."
        return what, f"{_INSTALL_ONE[not engine]} If you have one somewhere else, start it."
    return (
        "The container runtime didn't answer.",
        "Start your container runtime, or restart it if it is running.",
    )


def advice(case, then):
    """`words`, with what to do afterwards.

    Args:
        case: A `docker_probe.Case`.
        then: What to do once it answers, such as "run `embeddington start`".

    Returns:
        ``(what is wrong, what to do)``.
    """
    what, todo = words(case)
    return what, f"{todo} Then {then}."


def orbstack_missing(*, which, exists, home, env):
    """The EMB-22 for an OrbStack that Homebrew says is installed and that isn't there.

    Homebrew goes by its own records: after somebody dragged the app to the Trash, `brew install`
    only warns that it is installed, and ends as if all were well.

    Args:
        which: shutil.which-compatible.
        exists: callable(Path) -> bool.
        home: The home directory.
        env: The environment.

    Returns:
        The SetupError, or None when the app is there.
    """
    if docker_probe.is_here(
        "orbstack", platform="macos", which=which, exists=exists, home=home, env=env
    ):
        return None
    again = "brew reinstall --cask --force orbstack"
    return SetupError(
        "EMB-22",
        "Homebrew says that OrbStack is installed, but the app isn't in your Applications folder.",
        f"If it is in the Trash, put it back. Or have Homebrew install it again: `{again}`. Then "
        "open OrbStack, and re-run the installer.",
        fix_command=again,
    )


def _refused(detail="", *, joined=False):
    """The EMB-21 for a Docker that runs and doesn't let this user in (Linux and WSL2).

    Args:
        detail: What docker said and where, shown under the summary.
        joined: As for `group_fix`.

    Returns:
        The SetupError.
    """
    return SetupError(
        "EMB-21",
        f"{REFUSES}\n\n{detail}" if detail else REFUSES,
        f"{group_fix(joined=joined)} Then re-run the installer.",
    )


def _wait_for_daemon(
    console,
    run,
    sleep,
    wait_seconds,
    diag=None,
    clock=time.monotonic,
    *,
    has_group=False,
    case=None,
):
    """Poll `docker info` until success or timeout (EMB-21).

    Args:
        diag: the DockerDiagnosis from the first failing info call, when there was one.
            Its detail is folded into the error so the user isn't told to start a daemon
            that has been running the whole time — they're shown the socket we dialed.
        clock: monotonic seconds, for the time the wait says it has taken.
        has_group: True on Linux and WSL2, where the docker group decides who may use
            Docker. When docker's last answer is that this user may not, the error says so.
        case: The `docker_probe.Case`, when it is known; see `_tells_more`.
    """
    waited, start = 0, clock()
    said = diag.stderr_tail if diag else ""
    first = "Waiting for your container runtime to start. The Dude abides."
    with Waiting(console, first, "your container runtime") as waiting:
        while waited < wait_seconds:
            info = run(["docker", "info"])
            if info.rc == 0:
                return
            said = docker_probe.what_it_said(info)
            waiting.tick(clock() - start)
            sleep(POLL_SECONDS)
            waited += POLL_SECONDS
    if has_group and docker_probe.refuses_this_user(said):
        seen = diag or docker_probe.DockerDiagnosis(reachable=False)
        now = replace(seen, stderr_tail=docker_probe.stderr_tail(said), timed_out=False)
        raise _refused("\n".join(docker_probe.summary_lines(now)))
    detail = "\n".join(docker_probe.summary_lines(diag)) if diag else ""
    hint = docker_probe.context_hint(diag) if diag else ""
    headline = f"The Docker daemon didn't answer within {wait_seconds} seconds."
    if _tells_more(case):
        what, todo = advice(case, "re-run the installer")
        raise SetupError("EMB-21", "\n\n".join(filter(None, [headline, what, detail])), todo)
    raise SetupError(
        "EMB-21",
        f"{headline}\n\n{detail}" if detail else headline,
        (
            "Start it manually (open OrbStack/Docker Desktop, or `colima start`, or "
            "`sudo systemctl start docker`), then re-run the installer."
            + (f" {hint}" if hint else "")
        ),
    )


def _tells_more(case):
    """Whether `words` is better than the list of all the ways to start a runtime.

    That list is wrong for a runtime on Windows, which nothing here can start, for a docker that
    asks another runtime than the one that is here, and where only a sign of one is known. For
    the rest it holds.
    """
    return case is not None and bool(case.windows or case.instead or case.sign)


def _wait_with_group_check(console, run, *, assume_yes, input_fn, sleep, wait_seconds, diag=None):
    """_wait_for_daemon, but a socket-permission denial gets the docker-group fix.

    [CRITIC] On a fresh Linux install the invoking user is NOT in the docker group, so
    plain `docker info` fails forever even though the daemon came up fine — without
    this check that reports as a misleading "daemon didn't come up". The group change
    cannot take effect inside the current session, so this path always ends in EMB-21
    with the re-login fix; the offer just saves the user the usermod command. The
    `sudo docker info` diagnostic itself is consent-gated like every other sudo call —
    a decline (or a failure) re-raises the original wait error unchanged, which has the
    same fix when docker itself said that it refuses this user.
    """
    try:
        _wait_for_daemon(console, run, sleep, wait_seconds, diag, has_group=True)
    except SetupError:
        console.print(
            "[yellow]The daemon may be up but unreachable as your user — a read-only "
            "`sudo docker info` can tell a stopped daemon from a permissions problem.[/yellow]"
        )
        if (
            _consented(
                console, run, ["sudo", "docker", "info"], assume_yes=assume_yes, input_fn=input_fn
            )
            != "ok"
        ):
            raise
        console.print(
            "[yellow]The daemon IS running — your user just can't reach its socket "
            "yet (docker group membership).[/yellow]"
        )
        outcome = _consented(
            console,
            run,
            [*_JOIN_GROUP, getpass.getuser()],
            assume_yes=assume_yes,
            input_fn=input_fn,
            sudo_note=True,
        )
        raise _refused(joined=outcome == "ok")


def _verify_compose(run):
    """Refuse success while `docker compose` (v2) is missing — later steps all use it."""
    if run(["docker", "compose", "version"]).rc != 0:
        raise SetupError(
            "EMB-23",
            "Docker is up, but the `docker compose` (v2) plugin is missing.",
            "Install the compose plugin (docker-compose-plugin from your package "
            "manager, or https://docs.docker.com/compose/install/), then re-run.",
        )


def _consented(console, run, cmd, *, assume_yes, input_fn, sudo_note=False):
    """Show the exact command, ask, run it streamed.

    Returns:
        "declined" | "ok" | "failed" — callers MUST keep declined (EMB-20) and failed
        (EMB-23/22) apart; conflating them misreports package problems as user refusal.
    """
    note = " [yellow](needs sudo)[/yellow]" if sudo_note else ""
    console.print(f"  I'd run: [bold]{' '.join(cmd)}[/bold]{note}")
    if not ui.confirm(console, "Run it?", default=False, assume_yes=assume_yes, input_fn=input_fn):
        return "declined"
    return "ok" if run(cmd, stream=True).rc == 0 else "failed"


def _manual_start_wait(
    console,
    run,
    assume_yes,
    input_fn,
    sleep,
    wait_seconds,
    diag=None,
    *,
    has_group=False,
    case=None,
):
    """Advise how to start an installed-but-down daemon, then poll for it.

    The diagnosis is shown BEFORE the prompt, not after the timeout: a user whose client
    is dialing a socket left behind by an uninstalled Docker Desktop would otherwise
    stare at a perfectly healthy OrbStack for the whole wait before learning anything.
    One that runs and refuses this user isn't to be started: the wait is for one that was
    started a moment ago, and the EMB-21 after it says how to join the group.
    """
    if has_group and diag and docker_probe.refuses_this_user(diag.stderr_tail):
        console.print(
            f"[yellow]{REFUSES}[/yellow] In case it was only just started, I'll ask it again "
            f"for up to {wait_seconds} seconds." + ("" if assume_yes else " Press Enter to go on.")
        )
    elif _tells_more(case):
        what, todo = words(case)
        console.print(f"[yellow]{what}[/yellow] {todo} I'll wait. Press Enter when that's done.")
    else:
        console.print(
            "[yellow]Docker is installed but the daemon isn't answering.[/yellow] "
            "Start it (open OrbStack/Docker Desktop, `colima start`, or "
            "`sudo systemctl start docker`) — I'll wait. Press Enter when you've kicked it."
        )
    _report_diagnosis(console, diag)
    if diag and docker_probe.context_hint(diag) and not _tells_more(case):
        console.print(f"  [yellow]{docker_probe.context_hint(diag)}[/yellow]")
    if not assume_yes:
        input_fn()
    try:
        _wait_for_daemon(console, run, sleep, wait_seconds, diag, has_group=has_group, case=case)
    except SetupError as err:
        if assume_yes or not err.friendly.startswith(REFUSES):
            raise
        join = [*_JOIN_GROUP, getpass.getuser()]
        if (
            _consented(console, run, join, assume_yes=False, input_fn=input_fn, sudo_note=True)
            != "ok"
        ):
            raise
        raise _refused(joined=True) from None


# Compose builds with Buildx, and falls back to docker's old builder without it.
COLIMA_INSTALL = "brew install colima docker docker-compose docker-buildx"
# Colima's own default is 2 CPUs and 2 GB, less than the search model alone needs.
COLIMA_START = "colima start --cpu 4 --memory 8"

# The Colima guide, in Rich markup. `install --answers` shows the same words when Colima is
# the answer, so both read from here.
COLIMA_STEPS = (
    "Colima needs three manual steps:\n"
    f"  [bold]{COLIMA_INSTALL}[/bold]\n"
    "  add Homebrew's cliPluginsExtraDirs caveat to [bold]~/.docker/config.json[/bold]\n"
    f"  [bold]{COLIMA_START}[/bold]  (8 GB of memory; embeddington needs at least 6)"
)
COLIMA_FIX = "Run the three steps above, then re-run the installer."

# What to do when the containers have too little memory.
MORE_MEMORY = (
    f"Give the containers more memory. On a Mac with Colima: colima stop, then {COLIMA_START}. "
    "In OrbStack and Docker Desktop it's in the settings."
)


def _macos_ladder(
    console, run, *, assume_yes, which, input_fn, sleep, wait_seconds, exists, env, home
):
    if which("brew") is None:
        raise SetupError(
            "EMB-22",
            "No container runtime, and no Homebrew to install one with.",
            "Install Homebrew (https://brew.sh) and re-run — or install OrbStack, Colima, "
            "or Docker Desktop yourself, then re-run.",
        )
    choice = ui.choose(
        console,
        "I couldn't find a container runtime on your PATH or in the usual places. "
        "Which one shall we set up?",
        [
            ("o", "OrbStack — fast, native, free for personal use (I can install this one)"),
            ("c", "Colima — open source (manual: two commands + one config line)"),
            ("d", "Docker Desktop — the classic (manual download)"),
            ("p", "I already have one — it's just not on my PATH (I'll ask where)"),
            ("n", "none of these — I'll handle it myself"),
        ],
        default_key="o",
        assume_yes=assume_yes,
        input_fn=input_fn,
    )
    if choice == "p":
        _adopt_from_user(console, run, exists, env, input_fn)
        if not _docker_ok(run):
            _manual_start_wait(console, run, assume_yes, input_fn, sleep, wait_seconds)
        return
    if choice == "o":
        outcome = _consented(
            console,
            run,
            ["brew", "install", "--cask", "orbstack"],
            assume_yes=assume_yes,
            input_fn=input_fn,
        )
        if outcome == "ok":
            missing = orbstack_missing(which=which, exists=exists, home=home, env=env)
            if missing is not None:
                raise missing
            console.print(
                "Open OrbStack once so it can finish its setup — I'll keep polling. "
                "Press Enter to start the clock."
            )
            if not assume_yes:
                input_fn()
            _wait_for_daemon(console, run, sleep, wait_seconds)
            return
        if outcome == "failed":
            raise SetupError(
                "EMB-22",
                "The OrbStack install failed (brew's error is above).",
                "Fix the brew error or install a runtime manually, then re-run the installer.",
            )
    elif choice == "c":
        # Guide-only: Homebrew's docker-compose formula does NOT wire itself in as the
        # `docker compose` v2 plugin (it only prints a cliPluginsExtraDirs caveat), and
        # this installer doesn't edit ~/.docker/config.json on the user's behalf.
        console.print(COLIMA_STEPS)
        raise SetupError("EMB-22", "Colima selected — it's a short manual install.", COLIMA_FIX)
    elif choice == "d":
        raise SetupError(
            "EMB-22",
            "Docker Desktop is a GUI download — I can't install it for you.",
            "Get it at https://www.docker.com/products/docker-desktop/, start it, re-run me.",
        )
    raise SetupError(
        "EMB-20",
        "No container runtime, and every offer was declined. That's cool, man.",
        "Install OrbStack, Colima, or Docker Desktop yourself, then re-run the installer.",
    )


def _linux_install_cmd(os_release_text):
    """Map /etc/os-release to an install argv, or None for unknown distros.

    The file's content only SELECTS a hardcoded argv — nothing from it is interpolated
    into the command, so a hostile os-release has no injection surface.
    """
    fields = dict(
        line.split("=", 1) for line in os_release_text.strip().splitlines() if "=" in line
    )
    distro = fields.get("ID", "").strip('"')
    like = fields.get("ID_LIKE", "").strip('"')
    family = f"{distro} {like}"
    if any(d in family for d in ("ubuntu", "debian")):
        return ["sudo", "apt-get", "install", "-y", "docker.io", "docker-compose-v2"]
    if any(d in family for d in ("fedora", "rhel", "centos")):
        return ["sudo", "dnf", "install", "-y", "docker", "docker-compose"]
    return None


def _linux_ladder(
    console, run, *, platform, assume_yes, which, os_release_text, input_fn, sleep, wait_seconds
):
    if platform == "wsl2":
        console.print(
            "[dim]WSL2 detected. Easiest path: Docker Desktop on Windows with WSL "
            "integration enabled. Or install docker inside this distro:[/dim]"
        )
    if os_release_text is None:
        try:
            os_release_text = Path("/etc/os-release").read_text()
        except OSError:
            os_release_text = ""
    install_cmd = _linux_install_cmd(os_release_text)
    if install_cmd is None:
        raise SetupError(
            "EMB-23",
            "I don't recognize this Linux distribution, so I won't guess at package managers.",
            "Install Docker Engine per https://docs.docker.com/engine/install/ and re-run.",
        )
    outcome = _consented(
        console, run, install_cmd, assume_yes=assume_yes, input_fn=input_fn, sudo_note=True
    )
    if outcome == "declined":
        raise SetupError(
            "EMB-20",
            "Docker isn't installed, and the install offer was declined.",
            "Install Docker Engine (https://docs.docker.com/engine/install/), then re-run.",
        )
    if outcome == "failed":
        raise SetupError(
            "EMB-23",
            "The package install failed — it may not exist on this release "
            "(the package manager's error is in the output above).",
            "Install Docker Engine + the compose plugin per "
            "https://docs.docker.com/engine/install/, then re-run the installer.",
        )
    if (
        _consented(
            console,
            run,
            _start_cmd(which),
            assume_yes=assume_yes,
            input_fn=input_fn,
            sudo_note=True,
        )
        != "ok"
    ):
        console.print(
            f"[yellow]Start the daemon yourself[/yellow], with {START_ENGINE} — I'll wait. "
            "Press Enter when you've kicked it."
        )
        if not assume_yes:
            input_fn()
    _wait_with_group_check(
        console,
        run,
        assume_yes=assume_yes,
        input_fn=input_fn,
        sleep=sleep,
        wait_seconds=wait_seconds,
    )


def _installable_runtime(platform, which, os_release_text):
    """The runtime an approved install would set up here, or None when there isn't one.

    Args:
        platform: "macos" | "wsl2" | "linux".
        which: shutil.which-compatible.
        os_release_text: /etc/os-release contents, or None to read the real file.

    Returns:
        ``"orbstack"`` on macOS with Homebrew, ``"docker-engine"`` on a Linux distro this
        module knows how to install for, else None.
    """
    if platform == "macos":
        return "orbstack" if which("brew") is not None else None
    if os_release_text is None:
        try:
            os_release_text = Path("/etc/os-release").read_text()
        except OSError:
            os_release_text = ""
    return "docker-engine" if _linux_install_cmd(os_release_text) is not None else None


def _queue_runtime_install(propose, platform, which, os_release_text):
    """Ask ``propose`` to queue the install of the first installable runtime.

    Args:
        propose: ``propose(kind, params, why) -> id | None``, or None for no queueing.
        platform: "macos" | "wsl2" | "linux".
        which: shutil.which-compatible.
        os_release_text: /etc/os-release contents, or None to read the real file.

    Returns:
        The queued proposal's id, or None when there was nothing to queue or it could not
        be queued (the caller then keeps the plain EMB-20 text).
    """
    if propose is None:
        return None
    runtime = _installable_runtime(platform, which, os_release_text)
    if runtime is None:
        return None
    try:
        return propose("runtime-install", {"runtime": runtime}, "No container runtime found.")
    except SetupError:
        return None


def ensure_docker(
    console,
    run,
    *,
    platform,
    assume_yes,
    which=None,
    os_release_text=None,
    input_fn=input,
    sleep=None,
    wait_seconds=120,
    exists=None,
    env=None,
    home=None,
    propose=None,
):
    """Return once `docker info` AND `docker compose version` succeed; else EMB-20/21/22/23.

    Args:
        console: rich Console.
        run: runner.run-compatible callable (a missing binary comes back as rc 127,
            never as an exception — see installer/runner.py).
        platform: "macos" | "wsl2" | "linux" (from detect_platform).
        assume_yes: unattended mode — consent prompts auto-decline (installs need a human).
        which: shutil.which-compatible; injected in tests.
        os_release_text: /etc/os-release contents; injected in tests.
        input_fn: prompt reader.
        sleep / wait_seconds: daemon-poll knobs.
        exists: callable(Path) -> bool for sensing an off-PATH runtime; injected in tests
            so the suite never stats the real filesystem.
        env: the environment to read PATH/DOCKER_HOST from and to extend when an
            off-PATH docker is adopted (default: os.environ).
        home: home directory for the "~"-relative candidates; injected in tests.
        propose: optional ``propose(kind, params, why) -> id | None``. Under ``assume_yes``
            with no runtime, the install is queued for a person to approve and the EMB-20
            fix names its id. None keeps the plain EMB-20.
    """
    import shutil

    which = shutil.which if which is None else which
    sleep = time.sleep if sleep is None else sleep
    exists = Path.exists if exists is None else exists
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)

    info = docker_probe.docker_info(run)

    # Before offering to install anything: is one already here, just not on PATH?
    adopted = None
    if info.rc != 0 and which("docker") is None:
        adopted = _adopt_sensed(console, exists, env, home, run)
        if adopted is not None:
            info = docker_probe.docker_info(run)

    if info.rc != 0:
        # One diagnosis per run, taken here and threaded down. rc 127 short-circuits
        # inside diagnose(), so an absent binary costs no extra subprocess calls.
        diag = docker_probe.diagnose(run, info, env=env)
        here = which("docker") is not None or adopted is not None
        case = docker_probe.case_of(
            docker_probe.what_it_said(info), rc=info.rc if here else 127, platform=platform,
            which=which, exists=exists, home=home, env=env, binary=which("docker") or adopted,
            context=diag.active_context,
            contexts=lambda: [n for n in (diag.active_context, *diag.other_contexts) if n],
        )  # fmt: skip
        if not case.install_first:
            # Installed but the daemon is down, or it refuses this user.
            engine = case.name in ("docker-engine", "unknown") and not _tells_more(case)
            startable = engine and case.kind != docker_probe.REFUSED
            if platform in ("linux", "wsl2") and startable:
                outcome = _consented(
                    console,
                    run,
                    _start_cmd(which),
                    assume_yes=assume_yes,
                    input_fn=input_fn,
                    sudo_note=True,
                )
                if outcome == "ok":
                    _wait_with_group_check(
                        console,
                        run,
                        assume_yes=assume_yes,
                        input_fn=input_fn,
                        sleep=sleep,
                        wait_seconds=wait_seconds,
                        diag=diag,
                    )
                else:
                    _manual_start_wait(
                        console,
                        run,
                        assume_yes,
                        input_fn,
                        sleep,
                        wait_seconds,
                        diag,
                        has_group=True,
                    )
            else:
                _manual_start_wait(
                    console,
                    run,
                    assume_yes,
                    input_fn,
                    sleep,
                    wait_seconds,
                    diag,
                    has_group=platform in ("linux", "wsl2"),
                    case=case,
                )
        elif assume_yes:
            queued = _queue_runtime_install(propose, platform, which, os_release_text)
            if queued is not None:
                approve = path_shim.approve_command(queued)
                raise SetupError(
                    "EMB-20",
                    "No container runtime found, and unattended mode can't consent to "
                    "installing one. I've queued the install for you to approve.",
                    f"Run `{approve}` in your own terminal, then re-run.",
                    fix_command=approve,
                )
            raise SetupError(
                "EMB-20",
                "No container runtime found, and unattended mode can't consent to installing one.",
                "Run interactively (without EMBEDDINGTON_YES), or install "
                "Docker/OrbStack/Colima first.",
            )
        elif platform == "macos":
            _macos_ladder(
                console,
                run,
                assume_yes=assume_yes,
                which=which,
                input_fn=input_fn,
                sleep=sleep,
                wait_seconds=wait_seconds,
                exists=exists,
                env=env,
                home=home,
            )
        else:
            _linux_ladder(
                console,
                run,
                platform=platform,
                assume_yes=assume_yes,
                which=which,
                os_release_text=os_release_text,
                input_fn=input_fn,
                sleep=sleep,
                wait_seconds=wait_seconds,
            )
    _verify_compose(run)
