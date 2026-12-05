"""Read-only detection of what already exists — powers idempotent re-runs and doctor mode.

Never mutates anything: pure reads of the filesystem, docker compose ps, and the store
counters the consumer already ships (point_count / entity_count).
"""

import os
from dataclasses import dataclass
from pathlib import Path

from consumer import state_paths
from installer import claude_step, mcp_env


@dataclass(frozen=True)
class InstallState:
    env_present: bool
    containers_running: bool  # qdrant + arango (menu gating)
    embed_running: bool  # separate: builds late; doctor cares, menu gating doesn't
    stores_populated: bool
    cursor_present: bool
    mcp_deps: bool  # importable by the interpreter that actually RUNS the server
    # Docker reachability is reported separately from container state on purpose: a failed
    # `docker compose ps` means we could not ASK, not that the containers are down, and
    # conflating the two makes a complete install look like a bare machine (issue #87).
    docker_present: bool = True  # the binary exists (a missing one comes back as rc 127)
    docker_reachable: bool = True  # `docker info` succeeded
    mcp_password_resolvable: bool = False  # from mcp/.env or the consumer stack's .env
    mcp_registered: bool = False  # reachable outside the clone
    # Which compose services are running, so a caller can say which one is down. Only
    # meaningful when services_known: an unreachable daemon or a failed `compose ps` means
    # we could not ask, and an empty set would otherwise read as "all down".
    services: frozenset[str] = frozenset()
    services_known: bool = False
    # True only when both stores answered a count. stores_populated is False for "read
    # zero" and for "could not read" alike; this tells them apart.
    stores_read: bool = False


def _has_key(env_file, key):
    """True iff env_file assigns key a non-empty value.

    A present-but-empty assignment is the shape `cp .env.example .env` leaves behind, and
    it fails exactly like a missing file — so it must not read as configured.
    """
    try:
        lines = env_file.read_text().splitlines()
    except OSError:
        return False
    return any(line.startswith(f"{key}=") and line.split("=", 1)[1].strip() for line in lines)


def _mcp_password_resolvable(repo_root):
    """True iff the server can find a password, in the order server.py resolves them:
    an explicit one in mcp/.env, else the consumer stack's own credential."""
    return _has_key(repo_root / "mcp" / ".env", "ARANGO_PASSWORD") or _has_key(
        repo_root / "consumer" / ".env", "ARANGO_ROOT_PASSWORD"
    )


def detect_state(repo_root, run, point_count, entity_count, *, env=None, home=None, find_spec=None):
    """Detect install state.

    Args:
        repo_root: the clone root (consumer/ lives beneath it).
        run: runner.run-compatible callable.
        point_count: callable() -> int (QdrantConsumerWriter.point_count or a fake).
        entity_count: callable() -> int (ArangoConsumerWriter.entity_count or a fake).
        env / home: forwarded to consumer.state_paths for cursor resolution.
        find_spec: accepted for call-compatibility; no longer used (see the note on
            mcp_deps below).

    Returns:
        InstallState. Any store error reads as "not populated" — detection must never
        crash a doctor run; the preflight/docker checks own reporting connectivity.
        `docker_present` / `docker_reachable` let a caller tell "the containers are down"
        apart from "we could not ask", which routing depends on (issue #87).
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)

    repo_root = Path(repo_root)
    env_present = (repo_root / "consumer" / ".env").exists()

    # Ask whether Docker can be talked to at all before asking it anything. rc 127 is a
    # missing binary (runner.run's contract); any other non-zero is a daemon that is not
    # answering. Querying compose in that state buys a guaranteed failure and a confusing
    # error line, so skip it and report the container state as unknown-hence-not-running.
    info = run(["docker", "info"])
    docker_present = info.rc != 127
    docker_reachable = info.rc == 0

    services = set()
    services_known = False
    if docker_reachable:
        ps = run(
            ["docker", "compose", "ps", "--services", "--status", "running"],
            cwd=repo_root / "consumer",
        )
        services_known = ps.rc == 0
        services = set(ps.out.split()) if services_known else set()
    containers_running = {"qdrant", "arango"} <= services
    embed_running = "embed" in services

    try:
        points, entities = point_count(), entity_count()
        stores_populated = points > 0 and entities > 0
        stores_read = True
    except Exception:
        stores_populated = False
        stores_read = False

    cursor_present = state_paths.default_cursor_path(env, home).exists()

    # [CRITIC] NOT find_spec from this process. That tests the wizard's interpreter, not
    # the one .mcp.json launches — and the repo's own `mcp/` directory (no __init__.py)
    # is importable as a namespace package, so find_spec("mcp") can report success on a
    # machine with no SDK installed at all. Ask the interpreter that does the work.
    mcp_deps = mcp_env.mcp_deps_installed(run, repo_root)
    return InstallState(
        env_present,
        containers_running,
        embed_running,
        stores_populated,
        cursor_present,
        mcp_deps,
        docker_present,
        docker_reachable,
        _mcp_password_resolvable(repo_root),
        claude_step.user_scope_present(run),
        frozenset(services),
        services_known,
        stores_read,
    )
