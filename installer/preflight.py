"""Preflight checks — the "rug check" table shown before anything is touched.

Each check returns a CheckResult; nothing here mutates state or raises. The CLI decides
what is fatal (too little disk → EMB-15, foreign port → EMB-24, docker → the ladder).
"""

import socket
import sys
from dataclasses import dataclass

from installer import disk_room, docker_probe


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


def _classify_port(port, service, http_get):
    """A listening port is "ours" if it answers like the embeddington service."""
    try:
        if service == "qdrant":
            status, body = http_get(f"http://localhost:{port}/collections")
            return status == 200 and '"result"' in body
        if service == "qdrant-grpc":
            # gRPC isn't classifiable over HTTP: ours iff the neighboring REST port is.
            return _classify_port(6333, "qdrant", http_get)
        if service == "arango":
            status, _ = http_get(f"http://localhost:{port}/_api/version")
            return status in (200, 401)
        status, _ = http_get(f"http://localhost:{port}/")
        return True  # embed: any HTTP answer on 8100 is treated as ours
    except OSError:
        return False  # listening but not speaking HTTP -> foreign


def _disk_row(free, limits):
    """The disk row. Whole GB, rounded down, so it never seems to meet a limit it missed."""
    free_gb, need, want = free // 2**30, limits.refuse_gb, limits.want_gb
    takes = f"a first install can take {limits.can_take_gb}; " if limits.can_take_gb else ""
    if free_gb < need:
        return CheckResult(
            "disk",
            False,
            f"{free_gb} GB free ({takes}it needs at least {need})",
            fix=f"Free up at least {need} GB ({want}+ recommended) and re-run.",
        )
    warn = free_gb < want
    detail = f"{takes}want {want}+" if takes and warn else f"want {want}+ for comfort"
    return CheckResult("disk", True, f"{free_gb} GB free ({detail})", warn=warn)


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
        disk_usage: shutil.disk_usage-compatible; injected in tests.
        connect: callable(port) -> bool (something listening?); injected in tests.
        disk_limits: the `disk_room.DiskLimits` that fit this machine and install.
        running: callable() -> the names of this install's running compose services (None
            when compose couldn't say). Asked only about a port that is taken and doesn't
            answer: a container of ours that is still starting looks just like that.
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

    results.append(_disk_row(disk_usage(disk_path).free, disk_limits))

    for port, service in PORT_SERVICES.items():
        if not connect(port):
            results.append(CheckResult(f"port {port}", True, f"free ({service})"))
        elif _classify_port(port, service, http_get):
            results.append(CheckResult(f"port {port}", True, f"already ours ({service})"))
        elif running is not None and service.removesuffix("-grpc") in (running() or ()):
            results.append(
                CheckResult(f"port {port}", True, f"already ours ({service}, still starting)")
            )
        else:
            results.append(
                CheckResult(
                    f"port {port}",
                    False,
                    f"taken by something that isn't {service}",
                )
            )

    # Bounded, and diagnosed: an unreachable daemon reports the reason docker gave
    # (a dead socket, a stale context, no answer in time) rather than the bare
    # "not reachable" that sent users to debug the wrong layer. Costs two extra
    # read-only calls, and only on the failure path.
    info = docker_probe.docker_info(run)
    diag = docker_probe.diagnose(run, info)
    results.append(CheckResult("docker", info.rc == 0, docker_probe.short_detail(diag)))
    return results
