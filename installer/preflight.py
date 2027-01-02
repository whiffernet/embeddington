"""Preflight checks — the "rug check" table shown before anything is touched.

Each check returns a CheckResult; nothing here mutates state or raises. The CLI decides
what is fatal (too little disk → EMB-15, foreign port → EMB-24, docker → the ladder).
"""

import socket
import sys
from dataclasses import dataclass

from installer import disk_room, docker_ladder, docker_probe, stack, windows_side


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str
    warn: bool = False
    fix: str | None = None  # what to do about a row that isn't ok, when the row knows


# port -> service. All four ports consumer/docker-compose.yml publishes.
PORT_SERVICES = {
    6333: "qdrant",
    6334: "qdrant-grpc",
    8529: "arango",
    8100: "embed",
}


def _default_connect(port):
    """True when something is listening on localhost:port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _answers_like(port, service, http_get):
    """Whether what listens there answers the way ``service`` does (ours, or another one)."""
    try:
        if service == "qdrant":
            status, body = http_get(f"http://127.0.0.1:{port}/collections")
            # 401: it asks for a key, and ours is none or another one. Still a Qdrant.
            return (status == 200 and '"result"' in body) or (status == 401 and "API key" in body)
        if service == "qdrant-grpc":
            # gRPC can't be asked over HTTP: it goes by the REST port beside it.
            return _answers_like(6333, "qdrant", http_get)
        if service == "arango":
            status, _ = http_get(f"http://127.0.0.1:{port}/_api/version")
            return status in (200, 401)
        status, _ = http_get(f"http://127.0.0.1:{port}/")
        return True  # embed: any HTTP answer will do
    except OSError:
        return False  # listening but not speaking HTTP


def _taken_row(port, service, http_get, services):
    """The row of a port something listens on: this install's own, somebody else's, or unsure.

    How it answers can't say whose it is: another Qdrant answers as ours does. So the row goes
    by whether compose says that service of ours is running.

    Args:
        services: this install's running compose services, or None when compose couldn't say.
    """
    name = service.removesuffix("-grpc")
    alike = _answers_like(port, service, http_get)
    if services is not None and name in services:
        # Taken but not answering: a container of ours that is still starting looks like that.
        detail = f"already ours ({service})" if alike else f"already ours ({service}, starting)"
        return CheckResult(f"port {port}", True, detail)
    if not alike:
        return CheckResult(f"port {port}", False, f"taken by something that isn't {service}")
    if services is None:
        detail = f"answers like {service}; I couldn't ask docker whether it's this install's"
        return CheckResult(f"port {port}", True, detail, warn=True)
    return CheckResult(f"port {port}", False, f"taken by another {service}, not this install's")


def _disk_row(usage, limits):
    """The disk row. Whole GB, rounded down, so it never seems to meet a limit it missed."""
    free_gb, need, want = usage.free // 2**30, limits.refuse_gb, limits.want_gb
    where = windows_side.on_drive(usage.free)
    takes = f"a first install can take {limits.can_take_gb}; " if limits.can_take_gb else ""
    if free_gb < need:
        return CheckResult(
            "disk",
            False,
            f"{free_gb} GB free{where} ({takes}it needs at least {need})",
            fix=f"Free up at least {need} GB ({want}+ recommended){where} and re-run.",
        )
    warn = free_gb < want
    detail = f"{takes}want {want}+" if takes and warn else f"want {want}+ for comfort"
    return CheckResult("disk", True, f"{free_gb} GB free{where} ({detail})", warn=warn)


def _memory_row(memory):
    """The row for the containers' memory: never a stop, since a small stack may still fit."""
    gib = f"{memory / 2**30:.0f} GB for containers"
    if not stack.low_memory(memory):
        return CheckResult("memory", True, gib)
    detail = f"{gib} (want 6-8; the search model alone takes about 2.3)"
    return CheckResult("memory", True, detail, warn=True, fix=docker_ladder.MORE_MEMORY)


def run_preflight(
    run,
    http_get,
    *,
    disk_path,
    version_info=None,
    disk_usage=None,
    connect=None,
    disk_limits=disk_room.USUAL,
    running=None,
):
    """Run every check; return the full list (the caller renders and judges).

    Args:
        run: runner.run-compatible callable (docker info).
        http_get: runner.http_get-compatible callable (port classification).
        disk_path: filesystem path whose volume is measured for free space.
        version_info: (major, minor, micro); defaults to sys.version_info.
        disk_usage: shutil.disk_usage-compatible (default: that one). In WSL2 it is
            `windows_side.disk_usage`, which counts the Windows drive too.
        connect: callable(port) -> bool (something listening?); injected in tests.
        disk_limits: the `disk_room.DiskLimits` that fit this machine and install.
        running: callable() -> the names of this install's running compose services (None
            when compose couldn't say). Asked once, and only when a port is taken: it is what
            tells this install's servers from others that answer the same way.
    """
    import shutil

    version_info = tuple(sys.version_info[:3]) if version_info is None else version_info
    disk_usage = shutil.disk_usage if disk_usage is None else disk_usage
    connect = _default_connect if connect is None else connect

    results = []

    py_ok = version_info >= (3, 12)
    results.append(
        CheckResult("python", py_ok, f"{version_info[0]}.{version_info[1]} (need 3.12+)")
    )

    results.append(_disk_row(disk_usage(disk_path), disk_limits))

    taken = {port for port in PORT_SERVICES if connect(port)}
    services = running() if taken and running is not None else None
    for port, service in PORT_SERVICES.items():
        if port in taken:
            results.append(_taken_row(port, service, http_get, services))
        else:
            results.append(CheckResult(f"port {port}", True, f"free ({service})"))

    # Bounded, and diagnosed: an unreachable daemon reports the reason docker gave
    # (a dead socket, a stale context, no answer in time) rather than the bare
    # "not reachable" that sent users to debug the wrong layer. Costs two extra
    # read-only calls, and only on the failure path.
    info = docker_probe.docker_info(run)
    diag = docker_probe.diagnose(run, info)
    results.append(CheckResult("docker", info.rc == 0, docker_probe.short_detail(diag)))
    if info.rc == 0 and (memory := stack.runtime_memory_bytes(run)) is not None:
        results.append(_memory_row(memory))
    return results
