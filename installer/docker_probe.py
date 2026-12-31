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
from dataclasses import dataclass, field, replace
from pathlib import Path

from installer import docker_case
from installer.docker_case import RC_TIMEOUT, find_docker_binaries

DEFAULT_INFO_TIMEOUT = 20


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
            ``docker`` group (Linux and WSL2; see `docker_case.refuses_this_user`).
        case: Why no container runtime can be used. Only on the one docker is set to use, and
            only when that doesn't answer.
        gone: True when only its command or its context is left on this computer.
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
    case: docker_case.Case | None = None
    gone: bool = False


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

    def named(context, binary, said=""):
        return docker_case.name_of(
            context, binary, said, platform=ctx.platform, which=ctx.which, exists=ctx.exists
        )

    runtimes, probes, first = [], 0, None
    for path in binaries:
        binary = str(path)
        listed = _contexts(ctx.run, binary)
        compose = _compose_version(ctx.run, binary)
        if listed is None:
            # A hung `context ls` is a runtime that didn't answer; it spends no info probe.
            first = first or ("", RC_TIMEOUT, binary, None)
            runtimes.append(
                Runtime(
                    named(None, binary), binary, None, True, False,
                    None, None, compose, True, "no answer in time",
                )
            )  # fmt: skip
            continue
        contexts = listed or [(None, True)]
        chosen = contexts[0][0]  # the current one comes first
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
                    said, rc = docker_case.what_it_said(res), res.rc
                # The version, not only rc: Docker 23 to 28.0 ends an `info` that has a format
                # with 0 when nothing answered it, and says so on stderr alone.
                if res is not None and res.rc == 0 and res.out.strip():
                    answering = True
                    ms = round((clock() - started) * 1000)
                    server = res.out.strip()
                    detail = "answering"
                elif rc == RC_TIMEOUT:
                    detail = "no answer in time"
                elif (
                    name == chosen and not docker_case.says_why(said) and probes < INFO_PROBE_BUDGET
                ):
                    # Docker 20.10 keeps the reason to itself when `info` has a format.
                    probes += 1
                    try:
                        said = docker_case.what_it_said(ctx.run(plain, timeout=INFO_PROBE_TIMEOUT))
                    except subprocess.TimeoutExpired:
                        detail, rc = "no answer in time", RC_TIMEOUT
            if name == chosen and not answering:
                first = first or (said, rc or 1, binary, listed)
            refuses = (
                not answering and ctx.platform != "darwin" and docker_case.refuses_this_user(said)
            )
            if refuses:
                detail = "refuses your user"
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
                )
            )
    if not any(rt.current and rt.answering for rt in runtimes):
        runtimes = _with_the_case(ctx, runtimes, first)
    podman = ctx.which("podman")
    if podman:
        runtimes.append(
            Runtime(
                "podman", podman, None, False, False, None, None, None, False, "not supported yet"
            )
        )
    return runtimes


def _with_the_case(ctx, runtimes, first):
    """The runtimes, when the one docker is set to use doesn't answer: why, and which are gone.

    Args:
        ctx: The EngineContext.
        runtimes: The Runtime list so far.
        first: ``(what it said, exit code, docker command, contexts)`` for the one docker is set
            to use, or None without a docker command.
    """
    said, rc, binary, listed = first or ("", 127, None, ())
    case = docker_case.case_of(
        said, rc=rc, platform=ctx.platform, which=ctx.which, exists=ctx.exists, home=ctx.home,
        env=ctx.env, binary=binary, contexts=lambda: listed,
    )  # fmt: skip
    if not runtimes:
        # No docker command, and still something to say. Docker Desktop's is a link into what it
        # mounts in WSL2, for one, which leads nowhere while it is closed.
        if case.way == docker_case.INSTALL:
            return []
        detail = "no docker command was found for it"
        return [
            Runtime(
                case.name, "docker", None, True, False, None, None, None, True, detail, case=case
            )
        ]
    out = []
    for rt in runtimes:
        gone = not rt.answering and not rt.refuses_user and docker_case.is_gone(case, rt.name)
        if gone:
            detail = "only the docker command was found"
            if rt.name not in ("docker-engine", "unknown"):
                detail = "not found, though docker still has a context for it"
            rt = replace(rt, gone=True, detail=detail)
        out.append(rt)
    # Only a Docker that the group is for refuses a user in the sense of `Runtime.refuses_user`.
    refuses = out[0].refuses_user and case.way == docker_case.JOIN_GROUP
    return [replace(out[0], case=case, refuses_user=refuses), *out[1:]]


def case_in(runtimes):
    """Why no runtime can be used as docker is set up now, or None when one answers.

    Args:
        runtimes: Runtime list from `find_runtimes`.

    Returns:
        The `docker_case.Case`.
    """
    return next((rt.case for rt in runtimes if rt.case is not None), None)


def rank_runtimes(runtimes):
    """Order runtimes so the one that actually answers comes first.

    Supported and answering first (the current context, then the quickest), then
    supported ones that are installed but silent (one with a name before a docker command
    that isn't known to have a runtime), then unsupported ones. A runtime that is merely first
    on disk gains nothing from that.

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
    """Whether a runtime is on this machine, so that installing it again wouldn't help.

    Args:
        runtimes: Runtime list from `find_runtimes`.
        name: A `Runtime.name`, such as ``orbstack``.

    Returns:
        True when one of them has that name. When none can be used it is `docker_case` that says
        what is here; one whose install brings the missing docker command then doesn't count.
    """
    case = case_in(runtimes)
    if case is None:
        return any(rt.name == name for rt in runtimes)
    if case.way == docker_case.GET_COMMAND and case.install == name:
        return False
    return name in case.installed or any(rt.name == name and rt.answering for rt in runtimes)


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
    tail = stderr_tail(docker_case.what_it_said(info)) or stderr_tail(info.out)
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


def contexts_of(run):
    """Docker's contexts, for `docker_case.case_of`.

    Args:
        run: runner.run-compatible callable.

    Returns:
        ``[(name, current)]``, empty for a docker that has none, or None when it didn't list them
        in time.
    """
    return _contexts(run, "docker")


def case_for(ctx, result):
    """`docker_case.case_of` for a docker command of an EngineContext that failed.

    Args:
        ctx: The EngineContext.
        result: The command's RunResult.

    Returns:
        The `docker_case.Case`.
    """
    return docker_case.case_of(
        docker_case.what_it_said(result), rc=result.rc, platform=ctx.platform, which=ctx.which,
        exists=ctx.exists, home=ctx.home, env=ctx.env, binary=ctx.which("docker"),
        contexts=lambda: contexts_of(ctx.run),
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
