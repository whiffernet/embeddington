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
import shlex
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
        windows: True for a runtime on Windows, seen from WSL2.
        sign: What on this computer points to a runtime, when none can be told for sure: a noun
            phrase, such as "the docker context `far`".
        start: How to start what `sign` is about, a sentence, when that is known.
        mac: With `sign`, whether this is a Mac, which decides what can be installed instead.
    """

    kind: str
    name: str = "unknown"
    here: bool | None = None
    instead: str | None = None
    windows: bool = False
    sign: str | None = None
    start: str | None = None
    mac: bool = False

    @property
    def install_first(self):
        """True when nothing here points to a runtime, so that an install is the way to go.

        The plan's default and the wizard's way both go by this.
        """
        return self.kind in (NOT_INSTALLED, CLIENT_ONLY)

    @property
    def says_more(self):
        """True when `docker_ladder.words` can say more than that nothing answered."""
        return self.kind != UNKNOWN or bool(self.instead or self.windows or self.sign)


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
        return self.case is not None and (self.case.install_first or self.case.here is False)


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
            env=ctx.env, binary=binary, context=context, contexts=lambda: listed_names,
        )  # fmt: skip

    def named(context, binary, said=""):
        name = _name_runtime(context, binary, ctx.platform, said)
        if name == "docker-engine" and ctx.platform == "wsl2":
            return _engine_in_wsl(binary, ctx.which, ctx.exists)
        return name

    listed_names = []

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
        listed_names[:] = [name for name, _current in listed]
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
                    said, rc = what_it_said(res), res.rc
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
                        said = what_it_said(ctx.run(plain, timeout=INFO_PROBE_TIMEOUT)) or said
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
    if not binaries:
        # No docker command, and still a runtime: closed on Windows, where its command is a link
        # into what it mounts here, or one that brings its command only when it is opened.
        why = case("", 127, None, None)
        if not why.install_first:
            detail = "no docker command was found for it"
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
    supported ones that are installed but silent (one that is gone last, one with a name before a
    docker command that isn't known to have a runtime, then the current context), then
    unsupported ones. A runtime that is merely first on disk gains nothing from that.

    Args:
        runtimes: Runtime list from `find_runtimes`.

    Returns:
        A new list, best first. Ties keep their discovery order.
    """

    def key(rt):
        if not rt.supported:
            return (2, False, False, 0)
        if rt.answering:
            return (0, not rt.current, False, rt.answer_ms if rt.answer_ms is not None else 10**9)
        return (1, rt.gone, rt.name == "unknown", not rt.current)

    return sorted(runtimes, key=key)


def installed(runtimes, name):
    """Whether a runtime is on this machine, answering or not.

    Args:
        runtimes: Runtime list from `find_runtimes`.
        name: A `Runtime.name`, such as ``orbstack``.

    Returns:
        True when one of them has that name. One of which only the docker command or a context
        is left isn't there (`Runtime.gone`), and neither is one that only a sign of another
        runtime keeps from being gone (`Case.sign`). One that can't be told otherwise may only be
        stopped, so it counts.
    """

    def there(rt):
        if rt.case is None:
            return rt.name == name
        if rt.case.sign and not rt.case.here:
            return False
        return (rt.name == name and not rt.gone) or rt.case.instead == name

    return any(there(rt) for rt in runtimes)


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
    tail = stderr_tail(what_it_said(info)) or stderr_tail(info.out)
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


def what_it_said(result):
    """What a failed docker command says about why, whichever stream that is on.

    The answer of `docker info` has the client's half on stdout, and Docker 20.10 may put the
    server's error there too, with only "errors pretty printing info" on stderr.

    Args:
        result: The RunResult.

    Returns:
        The lines of stdout that give a reason, then all of stderr.
    """
    reasons = [line.strip() for line in (result.out or "").splitlines() if _says_why(line)]
    return "\n".join([*reasons, result.err or ""]).strip("\n")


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
# The runtimes on Windows as WSL2 sees them: what each mounts into a distribution, where Windows
# has it, and what the path of its docker command has in it, on whichever drive it is.
_ON_WINDOWS = {
    "docker-desktop": (
        "/mnt/wsl/docker-desktop",
        "/mnt/c/Program Files/Docker/Docker",
        re.compile(r"^/mnt/wsl/docker-desktop|^/mnt/[a-z]/.*/Docker/Docker/", re.IGNORECASE),
    ),
    "rancher-desktop": (
        "/mnt/wsl/rancher-desktop",
        "/mnt/c/Program Files/Rancher Desktop",
        re.compile(r"^/mnt/.*/rancher[ -]desktop/", re.IGNORECASE),
    ),
}
# Where a docker command is on WSL2. A link there that leads nowhere is found by no `which`.
_COMMANDS_IN_WSL = ("/usr/bin/docker", "/usr/local/bin/docker")
_ROOTLESS = "a rootless Docker of your own user"
_HOST = "DOCKER_HOST, which is set"
_START_ROOTLESS = "Start it with `systemctl --user start docker`."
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


def _on_windows(binary, exists):
    """The runtimes on Windows that WSL2 can see, by the best sign there is of any."""
    commands = [binary] if binary else _COMMANDS_IN_WSL
    leads = [_leads_to(str(command)) for command in commands]
    by_command = [name for name, (*_, path) in _ON_WINDOWS.items() if any(map(path.search, leads))]
    if by_command:
        return by_command
    for which_place in (0, 1):  # what is mounted now says more than what is installed
        found = [name for name, places in _ON_WINDOWS.items() if exists(Path(places[which_place]))]
        if found:
            return found
    return []


def _engine_in_wsl(binary, which, exists):
    """Whose the engine's socket is in WSL2, where the runtimes on Windows answer on it too.

    Returns:
        ``docker-engine``, a runtime on Windows, or ``unknown`` when it can be either of those.
    """
    windows = _on_windows(binary, exists)
    by_command = binary and any(
        path.search(_leads_to(str(binary))) for *_, path in _ON_WINDOWS.values()
    )
    engine = which("dockerd") or any(exists(Path(file)) for file in _ENGINE_FILES)
    if not windows or (engine and not by_command):
        return "docker-engine"
    return windows[0] if len(windows) == 1 else "unknown"


def _in_a_subfolder(folder, app):
    """Whether an app is one folder deeper than where apps go, as somebody sorted them."""
    try:
        return any((entry / app).exists() for entry in Path(folder).iterdir())
    except OSError:
        return False


def _app_folders(home, env):
    """Where apps go on a Mac, with the folder that Homebrew was told to put them in."""
    folders = [Path("/Applications"), Path(home) / "Applications"]
    try:
        options = shlex.split((env or {}).get("HOMEBREW_CASK_OPTS", ""))
    except ValueError:  # a quote that isn't closed
        options = []
    for option, following in zip(options, [*options[1:], ""], strict=False):
        told = following if option == "--appdir" else option.removeprefix("--appdir=")
        if told and option.startswith("--appdir"):
            folders.append(Path(home) / told[2:] if told.startswith("~/") else Path(told))
    return folders


def _commands(which, exists, home, env):
    """Every docker command there is, on the PATH or not."""
    on_path = which("docker")
    found = find_docker_binaries(exists=exists, home=home, env=env)
    return [str(path) for path in ([on_path] if on_path else []) + found]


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
        True when it is, also when a docker command leads into its app, False when it is in none
        of its usual places, None when that says nothing: it can be anywhere, or its socket is
        there without it.
    """
    if name == "colima":
        there = which("colima") or any(exists(Path(file)) for file in _COLIMA)
        return True if there else (False if platform in _MAC else None)
    if platform in _MAC:
        if name not in _APPS:
            return None
        app = _APPS[name]
        if name == "orbstack" and which("orbctl"):  # Homebrew links it into the app
            return True
        if any(f"/{app}/" in _leads_to(command) for command in _commands(which, exists, home, env)):
            return True
        return any(
            exists(folder / app) or _in_a_subfolder(folder, app)
            for folder in _app_folders(home, env)
        )
    if platform == "wsl2" and name in _ON_WINDOWS:
        # It can be on another drive, so not seeing it proves nothing.
        return True if name in _on_windows(which("docker"), exists) else None
    if name == "docker-desktop":
        return exists(Path("/opt/docker-desktop"))
    if name == "rancher-desktop":
        return True if exists(Path("/opt/rancher-desktop")) else None
    if name == "docker-engine":
        if which("dockerd") or any(exists(Path(file)) for file in _ENGINE_FILES):
            return True
        return None if any(exists(Path(socket)) for socket in _ENGINE_SOCKETS) else False
    return None


def _sign(*, platform, which, exists, home, env, contexts, here):
    """What on this computer points to a runtime other than the one docker asked.

    Args:
        platform, which, exists, home, env: As for `case_of`.
        contexts: The names of docker's contexts, or None when docker didn't list them in time.
        here: ``name -> True | False | None``, `is_here` for this computer.

    Returns:
        ``(name, sign, start)`` for `Case`, or None when there is nothing: then what is here is
        the command alone.
    """
    env, home = env or {}, Path(home)
    engine = [f"unix://{path}" for path in _ENGINE_SOCKETS]
    host = env.get("DOCKER_HOST", "").strip()
    if platform not in _MAC:
        rootless = (
            Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "docker.sock",
            home / ".config/systemd/user/docker.service",
            home / "bin/dockerd-rootless.sh",
        )
        by_context = "rootless" in (contexts or ())
        if by_context or which("dockerd-rootless.sh") or any(map(exists, rootless)):
            return "docker-engine", _ROOTLESS, _START_ROOTLESS
    if host and host not in engine and here(_asked(None, host, platform) or "unknown") is not False:
        return "unknown", _HOST, None
    if contexts is None:
        return "unknown", "docker, which didn't list its contexts", None
    for context in contexts:
        name = _name_runtime(context, "", platform)
        if context == "default":
            # The engine's own socket; on a Mac a link that a runtime makes when it starts.
            alive = any(exists(Path(socket)) for socket in _ENGINE_SOCKETS)
        else:
            alive = here(name) is not False
        if alive:
            return name, f"the docker context `{context}`", None
    for name, folder in (("rancher-desktop", ".rd"), ("docker-desktop", ".docker/desktop")):
        if exists(home / folder):
            return name, f"a folder of {runtime_name(name)}, ~/{folder}", None
    for command in _commands(which, exists, home, env):
        leads = _leads_to(command)
        if ".app/" in leads or (platform == "wsl2" and leads.startswith("/mnt/")):
            whose = "an app" if ".app/" in leads else "Windows"
            return "unknown", f"your docker command, which belongs to {whose}: {leads}", None
    return None


def case_of(
    said,
    *,
    platform,
    which,
    exists,
    home,
    env=None,
    rc=1,
    binary=None,
    context=None,
    contexts=tuple,
):
    """Name the case when docker didn't do what it was asked. Reads files, runs nothing itself.

    What it says decides, and then what is on the disk. Without words that are known to mean
    that nothing answered it is `UNKNOWN`, and so it is when anything on this computer points to
    another runtime (`_sign`): nobody is told to install what may only be stopped.

    Args:
        said: What a docker command said (`what_it_said`).
        platform: "darwin" or "macos", "wsl2" or "linux".
        which: shutil.which-compatible.
        exists: callable(Path) -> bool.
        home: The home directory.
        env: The environment (`is_here`).
        rc: The command's exit code: 127 without a docker command, `RC_TIMEOUT` when it didn't
            answer in time.
        binary: The docker command that was used, when it is known.
        context: The docker context that was used, when it is known.
        contexts: ``() -> names`` of all of docker's contexts, or None when it doesn't say. Only
            called when an install would be the answer otherwise.

    Returns:
        The `Case`.
    """

    def here(name):
        return is_here(name, platform=platform, which=which, exists=exists, home=home, env=env)

    def signs(names):
        return _sign(
            platform=platform, which=which, exists=exists, home=home, env=env, contexts=names,
            here=here,
        )  # fmt: skip

    def alone(kind, name, names):
        """`kind` when nothing points to a runtime, else what does."""
        found = signs(names)
        if found is None:
            return Case(kind, name, False)
        return by_sign(*found)

    def by_sign(name, sign, start=None, here=None):
        return Case(UNKNOWN, name, here, sign=sign, start=start, mac=platform in _MAC)

    low, wsl = said.lower(), platform == "wsl2"
    present = [name for name in CONTEXTS if here(name)]
    if wsl and _NOT_IN_WSL in low:
        return Case(STOPPED, "docker-desktop", True, windows=True)
    if rc == 127 or "command not found: docker" in low:
        windows = _on_windows(None, exists) if wsl else []
        if windows and "docker-engine" not in present:
            one = windows[0] if len(windows) == 1 else "unknown"
            return Case(STOPPED, one, True, windows=True)
        if present:
            one = present[0] if len(present) == 1 else "unknown"
            there = " and ".join(runtime_name(name) for name in present)
            return by_sign(one, f"{there}, without a docker command", here=True)
        if find_docker_binaries(exists=exists, home=home, env=env):
            return Case(UNKNOWN, here=True)
        return alone(NOT_INSTALLED, "unknown", ())

    address = _address(said)
    name = _asked(context, address, platform)
    windows = False
    if name == "docker-engine" and wsl:
        name = _engine_in_wsl(binary, which, exists)
        windows = name != "docker-engine"
    elif wsl and name in _ON_WINDOWS:
        windows = here(name) is True
    if platform not in _MAC and refuses_this_user(said):
        return Case(REFUSED, name or "docker-engine", True, windows=windows)
    mac_link = platform in _MAC and address in [f"unix://{s}" for s in _ENGINE_SOCKETS]
    denied = "permission denied" in low  # somebody else's: starting it isn't what it needs
    elsewhere = address and not address.startswith("unix://")
    if elsewhere or (address and not name and not mac_link and not denied):
        # On another computer, or a socket of the user's own.
        if "/run/user/" in address:
            return by_sign("unknown", _ROOTLESS, _START_ROOTLESS)
        if context and context != "default":
            return by_sign("unknown", f"the docker context `{context}`")
        host = (env or {}).get("DOCKER_HOST")
        return by_sign("unknown", _HOST if host else "docker's own settings")
    if rc == RC_TIMEOUT:
        return Case(UNKNOWN, name or "unknown", True, windows=windows)  # something took the call
    if not any(words in low for words in _NO_ANSWER):
        return Case(UNKNOWN, name or "unknown", here(name) if name else None, windows=windows)
    if windows:
        return Case(STOPPED, name, True, windows=True)
    if name is None:
        if not mac_link:
            if context and context != "default":
                return by_sign("unknown", f"the docker context `{context}`")
            return Case(UNKNOWN)
        if present:
            return Case(STOPPED, present[0] if len(present) == 1 else "unknown", True)
        return alone(CLIENT_ONLY, "unknown", contexts())
    there = here(name)
    if there:
        return Case(STOPPED, name, True)
    if there is None:
        return Case(UNKNOWN, name)
    if present:
        return Case(UNKNOWN, name, False, instead=present[0])
    return alone(CLIENT_ONLY, name, contexts())


def context_names(run):
    """The names of docker's contexts, or None when it didn't list them in time.

    Args:
        run: runner.run-compatible callable.

    Returns:
        The names; empty for a docker that has no contexts.
    """
    listed = _contexts(run, "docker")
    return None if listed is None else [name for name, _current in listed]


def case_for(ctx, said, *, rc=1):
    """`case_of` for a command of an EngineContext that failed; see there.

    Args:
        ctx: The EngineContext.
        said: What docker said (`what_it_said`).
        rc: Its exit code.

    Returns:
        The `Case`.
    """
    return case_of(
        said, rc=rc, platform=ctx.platform, which=ctx.which, exists=ctx.exists, home=ctx.home,
        env=ctx.env, binary=ctx.which("docker"), contexts=lambda: context_names(ctx.run),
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
