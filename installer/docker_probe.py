"""Work out WHY docker isn't answering, so the ladder can say it instead of guessing.

The ladder's two failure branches used to report a guess: a docker that isn't on PATH
became "no container runtime found" (and an offer to install the runtime the user
already had), and any unreachable daemon became "start your daemon" — even when the
daemon was running fine and the client was dialing a socket left behind by an
uninstalled Docker Desktop.

Everything here is pure diagnosis: it senses, it reads, it never installs, starts,
or reconfigures anything. Two rules hold throughout:

  * We report where docker IS, never where it might be. A location is named only after
    it has been stat'd; nothing is ever suggested on the strength of being a likely spot.
  * Every probe degrades to "no detail" rather than raising. A diagnosis that crashes the
    installer is worse than the vague message it replaced ([CRITIC]: the `docker context`
    output format is not a stable contract, so it is parsed defensively on purpose).
"""

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

# `timeout(1)`'s convention, reused so a timed-out probe is distinguishable from both
# success and the rc 127 that runner.run returns for a missing binary.
RC_TIMEOUT = 124

DEFAULT_INFO_TIMEOUT = 20

# Where a docker CLI lives when it is installed but not on this shell's PATH. Ordered
# most- to least-specific; "~" is resolved against the caller's home. This list only
# decides what to STAT — a path that isn't on disk is never mentioned to the user.
CANDIDATE_PATHS = (
    "~/.orbstack/bin/docker",  # OrbStack (PATH comes from a shell-init edit)
    "~/.rd/bin/docker",  # Rancher Desktop
    "~/.docker/bin/docker",  # recent Docker Desktop
    "/usr/local/bin/docker",  # Docker Desktop's symlink, Colima on Intel
    "/opt/homebrew/bin/docker",  # Homebrew on Apple silicon (Colima's client)
    "/Applications/Docker.app/Contents/Resources/bin/docker",  # Desktop, symlinks declined
    "/Applications/OrbStack.app/Contents/MacOS/xbin/docker",  # OrbStack, never opened yet
    "/usr/bin/docker",  # distro packages
)

BIN_ENV_VAR = "EMBEDDINGTON_DOCKER_BIN"


# Why a container runtime can't be used. `case_of` names the case, and `docker_ladder.words` says
# it: the plan, the wizard, `status`, `logs` and `metrics` all go by these two.
NOT_INSTALLED = "not installed"  # no docker command, and no runtime was found
CLIENT_ONLY = "client only"  # the command or its context, without the runtime behind it
STOPPED = "stopped"  # it is on this computer, and nothing answers
REFUSED = "refused"  # it runs, and this user may not use it
UNKNOWN = "unknown"  # none of these for certain


@dataclass(frozen=True)
class Case:
    """Why the container runtime can't be used, as far as that can be told.

    Attributes:
        kind: `NOT_INSTALLED`, `CLIENT_ONLY`, `STOPPED`, `REFUSED` or `UNKNOWN`.
        name: The runtime docker asked, a `Runtime.name`; ``unknown`` when that can't be told.
        here: Whether that runtime is on this computer; None when that can't be told.
        instead: Another runtime that is, when the one docker asked isn't.
        windows: True for Docker Desktop on Windows, seen from WSL2.
    """

    kind: str
    name: str = "unknown"
    here: bool | None = None
    instead: str | None = None
    windows: bool = False


@dataclass(frozen=True)
class DockerDiagnosis:
    """What could be established about a docker that did or didn't answer.

    Every field except `reachable` is best-effort: absent detail reads as None/empty,
    which the renderers below simply omit.
    """

    reachable: bool
    stderr_tail: str = ""
    timed_out: bool = False
    docker_host: str | None = None  # a DOCKER_HOST override, which beats the context
    active_context: str | None = None
    endpoint: str | None = None  # the socket/host the client actually dialed
    other_contexts: tuple[str, ...] = field(default_factory=tuple)


def stderr_tail(text, lines=3):
    """The last few non-blank lines — the part that names the actual failure."""
    kept = [line for line in (text or "").splitlines() if line.strip()]
    return "\n".join(kept[-lines:]).strip()


def find_docker_binaries(*, exists, home, env):
    """Every docker CLI on disk, most- to least-specific, for when `which` came back empty.

    Args:
        exists: callable(Path) -> bool (production: Path.exists).
        home: the user's home directory, used to resolve the "~" candidates.
        env: environment mapping; an explicit BIN_ENV_VAR override comes first.

    Returns:
        Every candidate that exists, deduplicated by resolved path (a symlink and its
        target are one binary). Empty means "we found nothing", which callers must
        render as a question, never as a suggested location.
    """
    home = Path(home)
    override = (env or {}).get(BIN_ENV_VAR, "").strip()
    candidates = ([override] if override else []) + list(CANDIDATE_PATHS)
    found, seen = [], set()
    for raw in candidates:
        # A stale override falls through to sensing rather than dead-ending the run.
        path = home / raw[2:] if raw.startswith("~/") else Path(raw)
        if not exists(path):
            continue
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key not in seen:
            seen.add(key)
            found.append(path)
    return found


def find_docker_binary(*, exists, home, env):
    """The first docker CLI on disk, or None. See `find_docker_binaries`."""
    return next(iter(find_docker_binaries(exists=exists, home=home, env=env)), None)


# At most this many `info` probes per sensing run, across every binary and context. Each
# can cost its full timeout against a wedged daemon, so the total is what bounds the wait.
INFO_PROBE_BUDGET = 6
INFO_PROBE_TIMEOUT = 5


@dataclass(frozen=True)
class Runtime:
    """One container runtime seen on this machine, and whether it answered.

    Attributes:
        name: orbstack, docker-desktop, colima, rancher-desktop, docker-engine, podman
            or unknown.
        binary: The docker CLI used to reach it.
        context: The docker context it is reached through, if any.
        current: True when that context is the one docker uses by default.
        answering: True when `info` came back in time.
        answer_ms: Milliseconds the answer took, when it answered.
        server_version: The server version it reported, when it answered.
        compose_version: The `docker compose` plugin version, when present.
        supported: False for runtimes we don't run the stack on yet.
        detail: A short plain-words note.
        refuses_user: True when it runs and only this user may not use it: they aren't in the
            ``docker`` group (Linux and WSL2; see `refuses_this_user`).
        case: Why it can't be used, when it didn't answer.
    """

    name: str
    binary: str
    context: str | None
    current: bool
    answering: bool
    answer_ms: int | None
    server_version: str | None
    compose_version: str | None
    supported: bool
    detail: str
    refuses_user: bool = False
    case: Case | None = None

    @property
    def gone(self):
        """True when only its command or its context is left on this computer."""
        return self.case is not None and self.case.here is False


# What people call each runtime. ``unknown`` is a docker command that isn't known to belong
# to one of the others, so all that can be said about it is that it is docker.
RUNTIME_NAMES = {
    "orbstack": "OrbStack",
    "docker-desktop": "Docker Desktop",
    "colima": "Colima",
    "rancher-desktop": "Rancher Desktop",
    "docker-engine": "Docker Engine",
    "podman": "Podman",
    "unknown": "docker",
}


def runtime_name(name):
    """The name people know a runtime by, for display.

    Args:
        name: A `Runtime.name`, such as ``docker-desktop``.

    Returns:
        Its display name, or ``name`` itself for one not in `RUNTIME_NAMES`.
    """
    return RUNTIME_NAMES.get(name, name)


def _name_runtime(context, binary, platform, said=""):
    """Name a runtime by its context, then by where its binary lives, then by what it dialed."""
    ctx = (context or "").lower()
    if ctx.startswith("orbstack"):
        return "orbstack"
    if ctx.startswith("desktop"):
        return "docker-desktop"
    if ctx.startswith("colima"):
        return "colima"
    if ctx.startswith("rancher-desktop"):
        return "rancher-desktop"
    if ctx == "default" and platform in ("linux", "wsl2"):
        return "docker-engine"
    path = str(binary)
    if ".orbstack" in path or "OrbStack.app" in path:
        return "orbstack"
    if ".rd/" in path:
        return "rancher-desktop"
    if "Docker.app" in path or ".docker/bin" in path:
        return "docker-desktop"
    if platform in ("linux", "wsl2") and _ENGINE_SOCKET in said.lower():
        return "docker-engine"
    return "unknown"


def _contexts(run, binary):
    """[(name, current)] from `docker context ls`; [] when it can't say; None when it hung."""
    try:
        res = run(
            [binary, "context", "ls", "--format", "{{.Name}}\\t{{.Current}}"],
            timeout=INFO_PROBE_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None  # hung or vanished: distinct from "no contexts listed"
    if res.rc != 0:
        return []
    rows = []
    for line in res.out.splitlines():
        parts = line.split()
        if parts:
            rows.append((parts[0], len(parts) > 1 and parts[1].lower() == "true"))
    # The current context is probed first, so a spent budget never skips the likely answer.
    return sorted(rows, key=lambda row: not row[1])


def _compose_version(run, binary):
    try:
        res = run([binary, "compose", "version", "--short"], timeout=INFO_PROBE_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return res.out.strip() or None if res.rc == 0 else None


def find_runtimes(ctx, *, clock=None):
    """Probe every docker CLI on disk and report what each context answers.

    Only the server version and context names are kept from docker: the full `info` and
    `context inspect` output can carry registry and proxy settings, and what this returns
    ends up in reports.

    Args:
        ctx: An EngineContext (uses run, which, exists, home, env, platform).
        clock: Monotonic seconds callable (default: time.monotonic); injected in tests.

    Returns:
        One Runtime per (binary, context), in discovery order, plus a Runtime for podman
        when it is on PATH. At most INFO_PROBE_BUDGET info probes are made in total; a
        context left unprobed is reported as not answering with a detail saying so.
    """
    import time

    clock = time.monotonic if clock is None else clock
    binaries = []
    on_path = ctx.which("docker")
    candidates = [Path(on_path)] if on_path else []
    candidates += find_docker_binaries(exists=ctx.exists, home=ctx.home, env=ctx.env)
    seen = set()
    for path in candidates:
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key not in seen:
            seen.add(key)
            binaries.append(path)

    def case(said, rc, binary, context):
        return case_of(
            said, rc=rc, platform=ctx.platform, which=ctx.which, exists=ctx.exists, home=ctx.home,
            env=ctx.env, binary=binary, context=context,
        )  # fmt: skip

    def named(context, binary, said=""):
        name = _name_runtime(context, binary, ctx.platform, said)
        if name == "docker-engine" and ctx.platform == "wsl2":
            return _engine_in_wsl(binary, ctx.which, ctx.exists)
        return name

    runtimes, probes = [], 0
    for path in binaries:
        binary = str(path)
        listed = _contexts(ctx.run, binary)
        compose = _compose_version(ctx.run, binary)
        if listed is None:
            # A hung `context ls` is a runtime that didn't answer; it spends no info probe.
            runtimes.append(
                Runtime(
                    named(None, binary), binary, None, True, False,
                    None, None, compose, True, "no answer in time",
                )
            )  # fmt: skip
            continue
        contexts = listed or [(None, True)]
        for name, current in contexts:
            answering, ms, server, detail, said = False, None, None, "didn't answer", ""
            rc = RC_TIMEOUT
            if probes >= INFO_PROBE_BUDGET:
                detail = "not probed (probe limit reached)"
            else:
                probes += 1
                cmd = [binary]
                if name is not None:
                    cmd += ["--context", name]
                plain = [*cmd, "info"]
                cmd = [*plain, "--format", "{{.ServerVersion}}"]
                started = clock()
                try:
                    res = ctx.run(cmd, timeout=INFO_PROBE_TIMEOUT)
                except subprocess.TimeoutExpired:
                    res = None
                    detail = "no answer in time"
                if res is not None:
                    said, rc = res.err or "", res.rc
                # The version, not only rc: Docker 23 to 28.0 ends an `info` that has a format
                # with 0 when nothing answered it, and says so on stderr alone.
                if res is not None and res.rc == 0 and res.out.strip():
                    answering = True
                    ms = round((clock() - started) * 1000)
                    server = res.out.strip()
                    detail = "answering"
                elif rc == RC_TIMEOUT:
                    detail = "no answer in time"
                elif not _says_why(said) and probes < INFO_PROBE_BUDGET:
                    # Docker 20.10 keeps the reason to itself when `info` has a format.
                    probes += 1
                    try:
                        said = ctx.run(plain, timeout=INFO_PROBE_TIMEOUT).err or said
                    except subprocess.TimeoutExpired:
                        detail, rc = "no answer in time", RC_TIMEOUT
            why = None if answering else case(said, rc or 1, binary, name)
            refuses = why is not None and why.kind == REFUSED
            if refuses:
                detail = "refuses your user"
            elif why is not None and why.here is False:
                detail = "only the docker command was found"
                if why.name not in ("docker-engine", "unknown"):
                    detail = "not found, though docker still has a context for it"
            runtimes.append(
                Runtime(
                    name=named(name, binary, said),
                    binary=binary,
                    context=name,
                    current=current,
                    answering=answering,
                    answer_ms=ms,
                    server_version=server,
                    compose_version=compose,
                    supported=True,
                    detail=detail,
                    refuses_user=refuses,
                    case=why,
                )
            )
    podman = ctx.which("podman")
    if podman:
        runtimes.append(
            Runtime(
                "podman", podman, None, False, False, None, None, None, False, "not supported yet"
            )
        )
    if not runtimes and ctx.platform == "wsl2":
        # Docker Desktop's docker is a link into what it mounts here, which leads nowhere while
        # it is closed: there is no command to find, and still a runtime.
        why = case("", 127, None, None)
        if why.windows:
            detail = "closed on Windows, or its WSL integration is off"
            runtimes.append(
                Runtime(
                    why.name, "docker", None, True, False, None, None, None, True, detail, case=why
                )
            )
    return runtimes


def rank_runtimes(runtimes):
    """Order runtimes so the one that actually answers comes first.

    Supported and answering first (the current context, then the quickest), then
    supported ones that are installed but silent (one with a name before a docker command
    that isn't known to have a runtime, and before one that is gone), then unsupported ones. A
    runtime that is merely first on disk gains nothing from that.

    Args:
        runtimes: Runtime list from `find_runtimes`.

    Returns:
        A new list, best first. Ties keep their discovery order.
    """

    def key(rt):
        if not rt.supported:
            return (2, False, 0)
        if rt.answering:
            return (0, not rt.current, rt.answer_ms if rt.answer_ms is not None else 10**9)
        return (1, rt.gone or rt.name == "unknown", 0)

    return sorted(runtimes, key=key)


def installed(runtimes, name):
    """Whether a runtime is on this machine, answering or not.

    Args:
        runtimes: Runtime list from `find_runtimes`.
        name: A `Runtime.name`, such as ``orbstack``.

    Returns:
        True when one of them has that name. One of which only the docker command or a context
        is left isn't there (`Runtime.gone`). One that can't be told may only be stopped, so it
        counts.
    """
    return any(
        (rt.name == name and not rt.gone) or (rt.case is not None and rt.case.instead == name)
        for rt in runtimes
    )


def docker_info(run, *, timeout=DEFAULT_INFO_TIMEOUT):
    """`docker info`, bounded.

    [CRITIC] Unbounded, this is the call that makes a cold-starting or wedged daemon
    look like a frozen installer rather than a failing one. A timeout comes back as
    RC_TIMEOUT so the ladder can say "didn't answer in time" instead of misreporting
    it as a runtime that isn't installed.

    Args:
        run: runner.run-compatible callable.
        timeout: seconds to wait for the daemon.

    Returns:
        RunResult; rc is RC_TIMEOUT when the call timed out.
    """
    from installer.runner import RunResult

    try:
        return run(["docker", "info"], timeout=timeout)
    except subprocess.TimeoutExpired:
        return RunResult(RC_TIMEOUT, "", f"`docker info` did not answer within {timeout}s")


def _active_context(run):
    """(name, endpoint) from `docker context inspect`, or (None, None).

    Client-side, so it still answers when the daemon does not — which is the only
    situation this is called in.
    """
    res = run(["docker", "context", "inspect"])
    if res.rc != 0:
        return None, None
    try:
        entry = json.loads(res.out)[0]
        return entry.get("Name"), entry.get("Endpoints", {}).get("docker", {}).get("Host")
    except (ValueError, KeyError, IndexError, TypeError):
        return None, None


def _other_contexts(run, active):
    """The other configured context names, in the order docker lists them."""
    res = run(["docker", "context", "ls", "--format", "{{.Name}}"])
    if res.rc != 0:
        return ()
    return tuple(n for n in res.out.split() if n != active)


def diagnose(run, info, *, env=None):
    """Explain an info result, probing the docker client only when that can help.

    Args:
        run: runner.run-compatible callable.
        info: the RunResult from docker_info().
        env: environment mapping (a DOCKER_HOST override is reported when set).

    Returns:
        DockerDiagnosis. A reachable daemon or an absent binary (rc 127) short-circuits:
        there is nothing the context probes could add, and they would only spend two
        subprocess calls to fail.
    """
    if info.rc == 0:
        return DockerDiagnosis(reachable=True)
    tail = stderr_tail(info.err) or stderr_tail(info.out)
    if info.rc == 127:
        return DockerDiagnosis(reachable=False, stderr_tail=tail)

    host = ((env or {}).get("DOCKER_HOST") or "").strip() or None
    active, endpoint = _active_context(run)
    return DockerDiagnosis(
        reachable=False,
        stderr_tail=tail,
        timed_out=info.rc == RC_TIMEOUT,
        docker_host=host,
        active_context=active,
        endpoint=endpoint,
        other_contexts=_other_contexts(run, active),
    )


# Where Docker Engine listens, as docker names it: under /run, or /var/run, which leads there.
_ENGINE_SOCKET = "/run/docker.sock"


def refuses_this_user(said):
    """Whether docker's own words are that it runs and this user may not use it.

    Only the socket the ``docker`` group opens counts, by its path: a denied config file, an
    ssh login that failed or somebody else's rootless socket is not fixed by joining the
    group. The words around the path differ between versions of docker.

    Args:
        said: What a failing `docker info` wrote to stderr.

    Returns:
        True when a line has both "permission denied" and that socket.
    """
    return any(
        "permission denied" in line and _ENGINE_SOCKET in line for line in said.lower().splitlines()
    )


# How docker says that nothing answered: since 29, before that, and through a proxy or ssh.
_NO_ANSWER = (
    "cannot connect to the docker daemon",
    "failed to connect to the docker api",
    "error during connect",
)
# What the stand-in for docker says that Docker Desktop puts on Windows' own PATH.
_NOT_IN_WSL = "could not be found in this wsl"
_ADDRESS = re.compile(r"\b(unix|tcp|ssh|npipe|https?|fd)://[^\s;,\"']*[^\s;,\"'.:]")
_MAC = ("darwin", "macos")  # as `sys.platform` has it, and as `docker_ladder.detect_platform`
_APPS = {
    "orbstack": "OrbStack.app",
    "docker-desktop": "Docker.app",
    "rancher-desktop": "Rancher Desktop.app",
}
_COLIMA = ("/opt/homebrew/bin/colima", "/usr/local/bin/colima", "/opt/local/bin/colima")
# The engine itself, or the service that starts it. `apt remove` takes these along, and leaves
# /etc/init.d/docker, which therefore proves nothing.
_ENGINE_FILES = (
    "/usr/bin/dockerd",
    "/usr/sbin/dockerd",
    "/usr/local/bin/dockerd",
    "/snap/docker/current/bin/dockerd",
    "/lib/systemd/system/docker.service",
    "/usr/lib/systemd/system/docker.service",
    "/etc/systemd/system/docker.service",
)
_ENGINE_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")
# Docker Desktop as WSL2 sees it: what it mounts into a distribution, and where Windows has it.
_DESKTOP_IN_WSL = ("/mnt/wsl/docker-desktop", "/mnt/c/Program Files/Docker/Docker")
# The context that each runtime answers on, for `docker context use`.
CONTEXTS = {
    "orbstack": "orbstack",
    "docker-desktop": "desktop-linux",
    "colima": "colima",
    "rancher-desktop": "rancher-desktop",
    "docker-engine": "default",
}


def _leads_to(path):
    """Where a command really is, also when its link leads nowhere now."""
    return os.path.realpath(path)


def _says_why(said):
    low = said.lower()
    return "permission denied" in low or any(words in low for words in (*_NO_ANSWER, _NOT_IN_WSL))


def _address(said):
    """The address docker says it tried, or None. Its own words come before what they quote."""
    found = _ADDRESS.search(said)
    return found.group(0) if found else None


def _asked(context, address, platform):
    """The runtime docker asked, by its context and then by its address; None when it can't say."""
    name = _name_runtime(context, "", platform)
    engine = [f"unix://{path}" for path in _ENGINE_SOCKETS]
    # DOCKER_HOST beats the context, and the default one is named all the same.
    if name != "unknown" and not (name == "docker-engine" and address and address not in engine):
        return name
    for part, by_address in (
        ("/.orbstack/", "orbstack"),
        ("/.colima/", "colima"),
        ("/.rd/", "rancher-desktop"),
        ("/.docker/", "docker-desktop"),
    ):
        if part in (address or ""):
            return by_address
    if platform not in _MAC and address in engine:
        return "docker-engine"
    return None


def _engine_in_wsl(binary, which, exists):
    """``docker-desktop`` or ``docker-engine``: in WSL2 both answer on the engine's socket."""
    if binary and any(_leads_to(binary).startswith(place) for place in _DESKTOP_IN_WSL):
        return "docker-desktop"
    if which("dockerd") or any(exists(Path(file)) for file in _ENGINE_FILES):
        return "docker-engine"
    if any(exists(Path(place)) for place in _DESKTOP_IN_WSL):
        return "docker-desktop"
    return "docker-engine"


def is_here(name, *, platform, which, exists, home, env=None):
    """Whether a runtime is on this computer, by its files. Nothing is asked or started.

    Args:
        name: A `Runtime.name`.
        platform: "darwin" or "macos", "wsl2" or "linux".
        which: shutil.which-compatible.
        exists: callable(Path) -> bool.
        home: The home directory.
        env: The environment, for the folder Homebrew was told to put apps in.

    Returns:
        True when it is, False when it is in none of its usual places, None when that says
        nothing: it can be anywhere, or its socket is there without it.
    """
    if name == "colima":
        there = which("colima") or any(exists(Path(file)) for file in _COLIMA)
        return True if there else (False if platform in _MAC else None)
    if platform in _MAC:
        if name not in _APPS:
            return None
        folders = [Path("/Applications"), Path(home) / "Applications"]
        told = re.search(r"--appdir[= ](\S+)", (env or {}).get("HOMEBREW_CASK_OPTS", ""))
        if told:
            folders.append(Path(told.group(1).strip("\"'")))
        return any(exists(folder / _APPS[name]) for folder in folders)
    if name == "docker-desktop":
        places = _DESKTOP_IN_WSL if platform == "wsl2" else ("/opt/docker-desktop",)
        return any(exists(Path(place)) for place in places)
    if name == "docker-engine":
        if which("dockerd") or any(exists(Path(file)) for file in _ENGINE_FILES):
            return True
        return None if any(exists(Path(socket)) for socket in _ENGINE_SOCKETS) else False
    return None


def case_of(said, *, platform, which, exists, home, env=None, rc=1, binary=None, context=None):
    """Name the case when docker didn't do what it was asked. Reads files, runs nothing.

    What it says decides, and then what is on the disk. Without words that are known to mean
    that nothing answered it is `UNKNOWN`: nobody is told to install what may only be stopped.

    Args:
        said: What a docker command wrote to stderr.
        platform: "darwin" or "macos", "wsl2" or "linux".
        which: shutil.which-compatible.
        exists: callable(Path) -> bool.
        home: The home directory.
        env: The environment (`is_here`).
        rc: The command's exit code: 127 without a docker command, `RC_TIMEOUT` when it didn't
            answer in time.
        binary: The docker command that was used, when it is known.
        context: The docker context that was used, when it is known.

    Returns:
        The `Case`.
    """

    def here(name):
        return is_here(name, platform=platform, which=which, exists=exists, home=home, env=env)

    low, wsl = said.lower(), platform == "wsl2"
    present = [name for name in CONTEXTS if here(name)]
    desktop = Case(STOPPED, "docker-desktop", True, windows=True)
    if wsl and _NOT_IN_WSL in low:
        return desktop
    if rc == 127 or "command not found: docker" in low:
        if wsl and "docker-desktop" in present:
            return desktop
        if present or find_docker_binaries(exists=exists, home=home, env=env):
            return Case(UNKNOWN, present[0] if len(present) == 1 else "unknown", True)
        return Case(NOT_INSTALLED, here=False)

    address = _address(said)
    name = _asked(context, address, platform)
    if name == "docker-engine" and wsl:
        name = _engine_in_wsl(binary, which, exists)
    windows = wsl and name == "docker-desktop"
    if platform not in _MAC and refuses_this_user(said):
        return Case(REFUSED, name or "docker-engine", True, windows=windows)
    if address and not address.startswith("unix://"):
        return Case(UNKNOWN)  # on another computer, or behind a tunnel
    if rc == RC_TIMEOUT:
        return Case(UNKNOWN, name or "unknown", True, windows=windows)  # something took the call
    if not any(words in low for words in _NO_ANSWER):
        return Case(UNKNOWN, name or "unknown", here(name) if name else None, windows=windows)
    if name is None:
        # On a Mac this address is a link that a runtime makes when it starts.
        if platform not in _MAC or address not in [f"unix://{s}" for s in _ENGINE_SOCKETS]:
            return Case(UNKNOWN)
        if present:
            return Case(STOPPED, present[0] if len(present) == 1 else "unknown", True)
        return Case(CLIENT_ONLY, here=False)
    there = True if windows else here(name)
    if there is None:
        return Case(UNKNOWN, name)
    if there:
        return Case(STOPPED, name, True, windows=windows)
    if present:
        return Case(UNKNOWN, name, False, instead=present[0])
    return Case(CLIENT_ONLY, name, False)


def case_for(ctx, said, *, rc=1):
    """`case_of` for a command of an EngineContext that failed; see there.

    Args:
        ctx: The EngineContext.
        said: What docker wrote to stderr.
        rc: Its exit code.

    Returns:
        The `Case`.
    """
    return case_of(
        said, rc=rc, platform=ctx.platform, which=ctx.which, exists=ctx.exists, home=ctx.home,
        env=ctx.env, binary=ctx.which("docker"),
    )  # fmt: skip


def short_detail(diag):
    """One line for the preflight/doctor `docker` row."""
    if diag.reachable:
        return "daemon reachable"
    if diag.timed_out:
        return "no answer in time"
    first = diag.stderr_tail.splitlines()[0] if diag.stderr_tail else ""
    if not first:
        return "not reachable"
    # Real daemon errors run long ("...check if the path is correct and if the daemon is
    # running: dial unix ..."); the row is one line in a table, so cut at a word.
    return first if len(first) <= 110 else first[:110].rsplit(" ", 1)[0] + " ..."


def summary_lines(diag):
    """The indented detail block shown under a docker failure.

    Only facts that were actually established appear; a probe that came back empty
    contributes no line at all, so the block never pads itself with unknowns.
    """
    if diag.reachable:
        return []
    lines = []
    if diag.timed_out:
        lines.append("no answer within the timeout — the daemon may be starting, or wedged")
    if diag.docker_host:
        lines.append(f"DOCKER_HOST: {diag.docker_host}  (overrides the docker context)")
    if diag.endpoint:
        lines.append(f"dialed: {diag.endpoint}")
    if diag.active_context:
        lines.append(f"context: {diag.active_context} (active)")
    if diag.other_contexts:
        lines.append(f"also configured: {', '.join(diag.other_contexts)}")
    if diag.stderr_tail and not diag.timed_out:
        lines.append(f"docker said: {diag.stderr_tail}")
    return lines


def context_hint(diag):
    """A concrete next step when another configured context might be the live one.

    Returns "" unless there IS an alternative to name — the suggestion is only made
    because `docker context ls` listed the name, never because it seemed likely.
    """
    if diag.reachable or diag.docker_host or not diag.other_contexts:
        return ""
    names = ", ".join(f"`docker context use {n}`" for n in diag.other_contexts)
    return f"If the runtime you're running owns one of the other contexts, switch to it: {names}."
