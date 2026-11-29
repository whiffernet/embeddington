"""Isolation and memory-safety guards for the Neo4j side-by-side eval (#149).

Every harness entry point must call :func:`assert_test_endpoint` on each URL it
uses so a typo can never reach production Qdrant/Arango. :func:`preflight`
refuses to start work when host memory is low, and :func:`watchdog` stops the
two test compose projects (and only those) if memory drops dangerously.

CLI::

    python -m tests.neo4j_eval.safety preflight
    python -m tests.neo4j_eval.safety watchdog
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

SCRATCH_ENV = "NEO4J_EVAL_SCRATCH"


class ScratchDirError(RuntimeError):
    """Raised when the scratch root is not a private directory of the current user."""


def eval_scratch_root() -> Path:
    """Scratch root for restores, dumps, manifests and per-run JSON (no side effects).

    Returns:
        ``$NEO4J_EVAL_SCRATCH`` when set, else ``$XDG_CACHE_HOME/neo4j-eval-scratch``,
        else ``~/.cache/neo4j-eval-scratch``. Never a shared temp path.
    """
    raw = os.environ.get(SCRATCH_ENV, "").strip()
    if raw:
        return Path(raw)
    cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(cache) if cache else Path.home() / ".cache"
    return base / "neo4j-eval-scratch"


def secure_scratch_root(root: Path | None = None) -> Path:
    """Create (mode 0700) if missing, then verify the scratch root is private.

    Checked with ``os.lstat`` on every call, for the default and for an explicit
    ``$NEO4J_EVAL_SCRATCH`` alike: it must be a real directory (not a symlink),
    owned by the current uid, with no group or other permission bits (0700). The harness
    writes restores and dumps of production data there, so a shared or
    attacker-controlled directory is refused rather than used.

    Args:
        root: Directory to check (default: :func:`eval_scratch_root`).

    Returns:
        ``root``.

    Raises:
        ScratchDirError: If any check fails.
    """
    root = eval_scratch_root() if root is None else Path(root)
    if not os.path.lexists(root):
        root.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(root, 0o700)
            os.chmod(root, 0o700)  # mkdir's mode is filtered by the umask
        except FileExistsError:
            pass  # created concurrently: the checks below still decide
    st = os.lstat(root)
    if stat.S_ISLNK(st.st_mode):
        raise ScratchDirError(f"scratch root {root} is a symlink; set {SCRATCH_ENV} to a real dir")
    if not stat.S_ISDIR(st.st_mode):
        raise ScratchDirError(f"scratch root {root} is not a directory")
    if st.st_uid != os.getuid():
        raise ScratchDirError(
            f"scratch root {root} is owned by uid {st.st_uid}, not the current uid {os.getuid()}"
        )
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ScratchDirError(
            f"scratch root {root} is accessible to group or others "
            f"(mode {stat.S_IMODE(st.st_mode):o}); chmod 700 it"
        )
    return root


# Resolved once at import (path only; nothing is created). Every harness module
# aliases this (tests monkeypatch the alias); live entry points call
# secure_scratch_root(SCRATCH_ROOT) before touching it.
SCRATCH_ROOT = eval_scratch_root()

ALLOWED_PORTS: frozenset[int] = frozenset({19411, 19412, 19413, 19414, 18100})
FORBIDDEN_PORTS: frozenset[int] = frozenset({6333, 6334, 8529})
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class UnsafeEndpointError(ValueError):
    """Raised when a URL does not point at an allowed local test endpoint."""


class PreflightError(RuntimeError):
    """Raised when host memory is too low to start (or read) safely."""


def assert_test_endpoint(url: str) -> None:
    """Verify ``url`` targets an allowed local test endpoint.

    Args:
        url: Any http/bolt URL the harness is about to use.

    Raises:
        UnsafeEndpointError: If the host is not loopback, the port is missing,
            forbidden (prod) or not in ``ALLOWED_PORTS``.
    """
    parsed = urlparse(url)
    host, port = parsed.hostname, parsed.port
    if host not in _LOCAL_HOSTS:
        raise UnsafeEndpointError(f"{url!r}: host {host!r} is not loopback")
    if port is None:
        raise UnsafeEndpointError(f"{url!r}: explicit test port required")
    if port in FORBIDDEN_PORTS:
        raise UnsafeEndpointError(f"{url!r}: port {port} is a production port")
    if port not in ALLOWED_PORTS:
        raise UnsafeEndpointError(f"{url!r}: port {port} is not an allowed test port")


def mem_available_gb(meminfo_path: str = "/proc/meminfo") -> float:
    """Return host ``MemAvailable`` in GiB.

    Args:
        meminfo_path: Path to a /proc/meminfo-format file.

    Returns:
        Available memory in GiB.

    Raises:
        PreflightError: If ``MemAvailable`` cannot be found.
    """
    with open(meminfo_path) as fh:
        for line in fh:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    raise PreflightError(f"MemAvailable not found in {meminfo_path}")


def preflight(min_gb: float = 16.0) -> None:
    """Refuse to proceed when host available memory is below ``min_gb``.

    Raises:
        PreflightError: If ``MemAvailable`` is below the threshold.
    """
    avail = mem_available_gb()
    if avail < min_gb:
        raise PreflightError(
            f"MemAvailable {avail:.1f} GB is below the {min_gb:g} GB pre-flight minimum"
        )


def watchdog(
    stop_below_gb: float = 8.0,
    interval_s: float = 5.0,
    projects: tuple[str, ...] = ("embeddington-neo4j", "embeddington-battery"),
) -> None:
    """Poll host memory; stop the test compose projects if it falls too low.

    Only the named compose projects are stopped (never prod). Does not return
    normally: on trigger it logs the reading and exits non-zero.

    Args:
        stop_below_gb: Trigger threshold for ``MemAvailable`` in GiB.
        interval_s: Seconds between readings.
        projects: Compose project names to ``stop``.
    """
    while True:
        avail = mem_available_gb()
        if avail < stop_below_gb:
            print(
                f"watchdog: MemAvailable {avail:.1f} GB < {stop_below_gb:g} GB; "
                f"stopping {', '.join(projects)}",
                flush=True,
            )
            for project in projects:
                subprocess.run(["docker", "compose", "-p", project, "stop"], check=False)
            sys.exit(2)
        time.sleep(interval_s)


def _main(argv: list[str]) -> int:
    """CLI entry: ``preflight`` or ``watchdog``."""
    if len(argv) == 1 and argv[0] == "preflight":
        try:
            preflight()
        except PreflightError as exc:
            print(f"preflight FAILED: {exc}", file=sys.stderr)
            return 1
        print(f"preflight ok: MemAvailable {mem_available_gb():.1f} GB")
        return 0
    if len(argv) == 1 and argv[0] == "watchdog":
        watchdog()
        return 0
    print("usage: python -m tests.neo4j_eval.safety {preflight|watchdog}", file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
