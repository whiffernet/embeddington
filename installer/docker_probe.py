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

    runtimes, probes = [], 0
    for path in binaries:
        binary = str(path)
        listed = _contexts(ctx.run, binary)
        compose = _compose_version(ctx.run, binary)
        if listed is None:
            # A hung `context ls` is a runtime that didn't answer; it spends no info probe.
            runtimes.append(
                Runtime(
                    _name_runtime(None, binary, ctx.platform), binary, None, True, False,
                    None, None, compose, True, "no answer in time",
                )
            )  # fmt: skip
            continue
        contexts = listed or [(None, True)]
        for name, current in contexts:
            answering, ms, server, detail, said = False, None, None, "didn't answer", ""
            if probes >= INFO_PROBE_BUDGET:
                detail = "not probed (probe limit reached)"
            else:
                probes += 1
                cmd = [binary]
                if name is not None:
                    cmd += ["--context", name]
                cmd += ["info", "--format", "{{.ServerVersion}}"]
                started = clock()
                try:
                    res = ctx.run(cmd, timeout=INFO_PROBE_TIMEOUT)
                except subprocess.TimeoutExpired:
                    res = None
                    detail = "no answer in time"
                if res is not None:
                    said = res.err or ""
                # The version, not only rc: Docker 23 to 28.0 ends an `info` that has a format
                # with 0 when nothing answered it, and says so on stderr alone.
                if res is not None and res.rc == 0 and res.out.strip():
                    answering = True
                    ms = round((clock() - started) * 1000)
                    server = res.out.strip()
                    detail = "answering"
                elif res is not None and res.rc == RC_TIMEOUT:
                    detail = "no answer in time"
            refuses = (
                not answering and ctx.platform in ("linux", "wsl2") and refuses_this_user(said)
            )
            if refuses:
                detail = "refuses your user"
            runtimes.append(
                Runtime(
                    name=_name_runtime(name, binary, ctx.platform, said),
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
                )
            )
    podman = ctx.which("podman")
    if podman:
        runtimes.append(
            Runtime(
                "podman", podman, None, False, False, None, None, None, False, "not supported yet"
            )
        )
    return runtimes


def rank_runtimes(runtimes):
    """Order runtimes so the one that actually answers comes first.

    Supported and answering first (the current context, then the quickest), then
    supported ones that are installed but silent (one with a name before a docker command
    that isn't known to have a runtime), then unsupported ones. A runtime that is merely
    first on disk gains nothing from that.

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
        return (1, rt.name == "unknown", 0)

    return sorted(runtimes, key=key)


def installed(runtimes, name):
    """Whether a runtime is on this machine, answering or not.

    Args:
        runtimes: Runtime list from `find_runtimes`.
        name: A `Runtime.name`, such as ``orbstack``.

    Returns:
        True when one of them has that name.
    """
    return any(rt.name == name for rt in runtimes)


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
