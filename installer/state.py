"""Read-only detection of what already exists — powers idempotent re-runs and doctor mode.

Never mutates anything: pure reads of the filesystem, docker compose ps, and the store
counters the consumer already ships (point_count / entity_count).
"""

import hmac
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from consumer import state_paths
from installer import claude_step, docker_ladder, docker_probe, mcp_env, stack, windows_side
from installer import docker_case as cases
from installer.errors import SetupError
from installer.runner import RunResult, in_time

if TYPE_CHECKING:
    from installer.engine.release_health import Health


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
    # A per-release install: it has a release state, and each held release keeps its own
    # cursor in it (a migrate deletes the single-release cursor). cursor_present then means
    # the release state is there, so the install still counts as set up; the doctor reads
    # these fields to say which releases lack a cursor.
    release_install: bool = False
    releases_held: tuple[str, ...] = ()
    releases_without_cursor: tuple[str, ...] = ()
    # The held releases whose data is gone from the stores: a store can lose one release and
    # still hold another, so stores_populated doesn't say it. None when a store can't tell.
    releases_emptied: tuple[str, ...] | None = ()
    # What the release state and its folder say about the held releases: which are incomplete,
    # which are no longer offered, whether a migrate or an undo didn't finish, or a change is
    # running (`installer.engine.release_health.Health`). None when there is no state to read.
    release_health: "Health | None" = None
    release_state_damaged: bool = False  # the release state is there but can't be read
    # When the single-release feed stops updating ("YYYY-MM-DD"): the day its last manifest
    # named, else the built-in one. None on a per-release install or with nothing installed.
    retires_on: str | None = None
    # Free bytes where the container runtime keeps its data (so the stores' data), or None
    # when the runtime doesn't say where that is or the folder isn't on this machine (a
    # runtime that keeps its data inside a virtual machine).
    container_free_bytes: int | None = None
    # Those are the Windows drive's, which has less free than Linux sees (WSL2).
    container_free_on_windows: bool = False
    # Arango answered HTTP 401 to consumer/.env's password when its entities were counted
    # (issue 193). False when it answered, failed in any other way, or wasn't asked.
    arango_unauthorized: bool = False
    # Arango answered 401, and this process's environment exports an ARANGO_ROOT_PASSWORD
    # that differs from consumer/.env's. The two are compared for equality only; neither
    # value is kept. Never True without arango_unauthorized.
    exported_password_differs: bool = False
    # Arango counted its entities for consumer/.env's password, so it is this folder's own:
    # every copy's compose project is called "consumer", and a second copy sees the first
    # one's containers as running. False when it refused, or didn't answer.
    arango_accepted: bool = False
    # True when Qdrant answered HTTP 401: it runs with another key than consumer/.env's.
    qdrant_unauthorized: bool = False
    # consumer/.env is there but can't be read: not UTF-8 text, or not this user's to read.
    env_unreadable: bool = False
    # `docker info` ran out of the time a reading gives it: the runtime may be busy or stopped.
    # docker_reachable is False then. Never True in a flow, which waits.
    docker_late: bool = False
    # Why docker can't be used, after a failed `docker info`.
    docker_case: cases.Case | None = None

    def release_troubles(self):
        """What is wrong with each held release that isn't whole, sorted by name.

        Returns:
            A tuple of `installer.engine.release_health.Trouble`.
        """
        from installer.engine.release_health import Health

        health = self.release_health or Health(held=self.releases_held)
        return health.troubles(self.releases_emptied or ())

    @property
    def release_change(self):
        """``"migrate"`` or ``"undo"`` when that didn't finish, ``"running"``, or None."""
        return self.release_health.change if self.release_health is not None else None


def _has_key(env_file, key):
    """True iff env_file assigns key a non-empty value.

    A present-but-empty assignment is the shape `cp .env.example .env` leaves behind, and
    it fails exactly like a missing file — so it must not read as configured. Neither does
    a file that can't be read.
    """
    try:
        lines = env_file.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    return any(line.startswith(f"{key}=") and line.split("=", 1)[1].strip() for line in lines)


def _unreadable(env_file):
    """True iff env_file is there but can't be read as text."""
    try:
        env_file.read_text()
    except FileNotFoundError:
        return False
    except (OSError, UnicodeDecodeError):
        return True
    return False


def _mcp_password_resolvable(repo_root):
    """True iff the server can find a password, in the order server.py resolves them:
    an explicit one in mcp/.env, else the consumer stack's own credential."""
    return _has_key(repo_root / "mcp" / ".env", "ARANGO_PASSWORD") or _has_key(
        repo_root / "consumer" / ".env", "ARANGO_ROOT_PASSWORD"
    )


def refused_credentials(exc):
    """True iff a store error is Arango answering HTTP 401, i.e. rejecting the password.

    python-arango raises one exception class for every failed response and carries the
    status on ``http_code``; anything without one (a refused connection) is not a 401.

    Args:
        exc: What python-arango raised.

    Returns:
        Whether it is a 401.
    """
    return getattr(exc, "http_code", None) == 401


REFUSED_KEY = (
    "Qdrant refused consumer/.env's key (HTTP 401). Fix: run: embeddington start, which starts "
    "Qdrant with that key; your data stays"
)


def qdrant_refused(exc):
    """True iff a store error is Qdrant answering HTTP 401, i.e. rejecting the key.

    Args:
        exc: What qdrant-client raised; it carries the status on ``status_code``.

    Returns:
        False for anything without one, such as a refused connection.
    """
    return getattr(exc, "status_code", None) == 401


def refused_store_login_text(exported_differs):
    """The plain-language line for Arango refusing consumer/.env's password (issue 193).

    Args:
        exported_differs: True when this shell exports a different ARANGO_ROOT_PASSWORD.

    Returns:
        The sentence the doctor's ``stores`` row and ``embeddington metrics`` both show.
    """
    refused = "Arango refused consumer/.env's password (HTTP 401)"
    if not exported_differs:
        return f"{refused}: the store's password doesn't match consumer/.env"
    return (
        f"{refused}. This shell exports a different ARANGO_ROOT_PASSWORD, which may have set "
        "the store's password when the store was first created. Fix: set "
        "ARANGO_ROOT_PASSWORD in consumer/.env to that same value, or unset the export and "
        "recreate the store, which deletes its data"
    )


def exported_password_differs(repo_root, env):
    """True iff env exports an ARANGO_ROOT_PASSWORD that differs from consumer/.env's.

    Compared for equality only, and neither value leaves this function. A store created
    while the compose file took the password from the shell holds the exported value, so
    this is the likely cause of a 401 to consumer/.env's password (issue 193). False when
    nothing is exported, or consumer/.env holds no usable password (that is EMB-33's case)
    or can't be read as text.

    Args:
        repo_root: The clone root, whose ``consumer/.env`` is read.
        env: The environment to look in.

    Returns:
        Whether the two differ; never what they are.
    """
    exported = env.get("ARANGO_ROOT_PASSWORD") or ""
    if not exported.strip():
        return False
    try:
        in_file = stack.read_password(repo_root / "consumer" / ".env")
    except (SetupError, ValueError):  # ValueError: a file that isn't valid UTF-8
        return False
    # surrogateescape: os.environ keeps bytes that aren't UTF-8 as lone surrogates, and a
    # strict encode would raise on them instead of comparing.
    return not hmac.compare_digest(
        exported.encode("utf-8", "surrogateescape"), in_file.encode("utf-8", "surrogateescape")
    )


def _release_fields(env, home):
    """The release-install fields of `InstallState`, as keyword arguments."""
    # Imported on use: they bring in the release engine and import_step's store clients,
    # which this module's other users (InstallState in tests and scripts) don't need.
    from consumer.releases import state as release_state
    from consumer.releases.errors import ReleaseStateError
    from installer import import_step
    from installer.engine import release_health

    state_dir = state_paths.resolve_state_dir(env, home)
    if not release_state.state_path(state_dir).exists():
        return {"retires_on": import_step.legacy_retires_on(env, home)}
    try:
        loaded = release_state.load(state_dir)
    except ReleaseStateError:
        return {"release_install": True, "release_state_damaged": True}
    held = tuple(sorted(loaded.held)) if loaded is not None else ()
    return {
        "release_install": True,
        "releases_held": held,
        "releases_without_cursor": tuple(n for n in held if not loaded.held[n].cursor),
        "release_health": release_health.read(state_dir, loaded),
    }


def install_recorded(env, home):
    """Whether the state folder says that an install is here: a cursor, or releases.

    Args:
        env: Environment mapping the state folder is resolved from.
        home: The user's home directory.

    Returns:
        True for a single-release install and for one that holds releases, damaged or not.
    """
    from consumer.releases import state as release_state

    releases = release_state.state_path(state_paths.resolve_state_dir(env, home))
    return state_paths.default_cursor_path(env, home).exists() or releases.exists()


def _emptied(ask):
    """What ``ask`` says is gone from the stores, or None when that isn't known."""
    try:
        return None if ask is None else tuple(ask())
    except Exception:  # like a count that fails: detection never crashes a doctor run
        return None


_ROOT_DIR = "Docker Root Dir"


def _container_disk(info, disk_usage):
    """``disk_usage`` of the folder `docker info` names as its data root, or None.

    None when the daemon didn't answer, its answer names no data root (a runtime that
    doesn't print one), or the folder isn't on this machine (the runtime runs in a virtual
    machine, as on macOS) or can't be measured.
    """
    if info.rc != 0:
        return None
    for line in info.out.splitlines():
        key, sep, value = line.strip().partition(":")
        if sep and key == _ROOT_DIR and value.strip():
            try:
                return disk_usage(value.strip())
            except OSError:  # not on this machine (FileNotFoundError), or unreadable
                return None
    return None


# A daemon that accepts the call and never answers would hold up every check otherwise.
_COMPOSE_PS_TIMEOUT = 20


def running_services(run, repo_root):
    """The names of this install's running compose services, or None when compose couldn't say.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root.

    Returns:
        A set of service names, or None (compose failed, or didn't answer in time).
    """
    try:
        ps = run(
            ["docker", "compose", "ps", "--services", "--status", "running"],
            cwd=Path(repo_root) / "consumer",
            timeout=_COMPOSE_PS_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return None
    return set(ps.out.split()) if ps.rc == 0 else None


def _case_here(env, home, run):
    """`docker_case.case_of` for this computer, for `detect_state`."""

    def case(info):
        def which(name):
            return shutil.which(name, path=env.get("PATH"))

        return cases.case_of(
            cases.what_it_said(info), rc=info.rc, platform=docker_ladder.detect_platform(),
            which=which, exists=Path.exists, home=home, env=env, binary=which("docker"),
            contexts=lambda: docker_probe.contexts_of(run),
        )  # fmt: skip

    return case


def detect_state(
    repo_root,
    run,
    point_count,
    entity_count,
    *,
    emptied=None,
    env=None,
    home=None,
    find_spec=None,
    disk_usage=shutil.disk_usage,
    docker_case=None,
    docker_seconds=None,
):
    """Detect install state.

    Args:
        repo_root: the clone root (consumer/ lives beneath it).
        run: runner.run-compatible callable.
        point_count: callable() -> int (QdrantConsumerWriter.point_count or a fake).
        entity_count: callable() -> int (ArangoConsumerWriter.entity_count or a fake).
        emptied: callable() -> the held releases whose data is gone from the stores
            (`import_step.emptied_releases`). Asked only on a per-release install, once both
            stores have counted. None: nobody can tell.
        env / home: forwarded to consumer.state_paths for cursor resolution.
        find_spec: accepted for call-compatibility; no longer used (see the note on
            mcp_deps below).
        disk_usage: ``shutil.disk_usage``-compatible callable, for the free space where
            the container runtime keeps its data (injected in tests).
        docker_case: ``info -> docker_case.Case``, asked only after a failed
            ``docker info`` (default: `docker_case.case_of` for this computer).
        docker_seconds: limit for ``docker info`` (default: what ``run`` gives it). Out of
            time reads as a runtime that is there and doesn't answer.

    Returns:
        InstallState. Any store error reads as "not populated" — detection must never
        crash a doctor run; the preflight/docker checks own reporting connectivity.
        `docker_present` / `docker_reachable` let a caller tell "the containers are down"
        apart from "we could not ask", which routing depends on (issue #87). A per-release
        install has a cursor when its release state is there (``release_install``); the
        state's own fields say which held releases lack one, or that it can't be read.
        A point count that Qdrant refused with HTTP 401 sets ``qdrant_unauthorized``.
        An entity count that came back as a number, 0 included, sets ``arango_accepted``.
        An entity count that Arango refused with HTTP 401 sets ``arango_unauthorized``,
        and ``exported_password_differs`` when env exports a different password. Arango
        is counted only when compose says it is running or, when compose couldn't say,
        after Qdrant answered: a stopped Arango would add python-arango's retries.
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)

    repo_root = Path(repo_root)
    env_present = (repo_root / "consumer" / ".env").exists()

    # Ask whether Docker can be talked to at all before asking it anything. rc 127 is a
    # missing binary (runner.run's contract); any other non-zero is a daemon that is not
    # answering. Querying compose in that state buys a guaranteed failure and a confusing
    # error line, so skip it and report the container state as unknown-hence-not-running.
    # What is read for a person gives its `run` a time limit, and the nightly run gives this one
    # call its own (`docker_seconds`); the other flows wait.
    no_answer = RunResult(docker_probe.RC_TIMEOUT, "", "")
    limit = {} if docker_seconds is None else {"timeout": docker_seconds}
    info = in_time(lambda: run(["docker", "info"], **limit), no_answer)
    docker_present = info.rc != 127
    docker_reachable = info.rc == 0
    case = None
    if not docker_reachable:
        case = (docker_case or _case_here(env, home, run))(info)

    asked = running_services(run, repo_root) if docker_reachable else None
    services_known = asked is not None
    services = asked or set()
    containers_running = {"qdrant", "arango"} <= services
    embed_running = "embed" in services

    points = entities = None
    arango_unauthorized = qdrant_unauthorized = False
    try:
        points = point_count()
    except Exception as exc:
        qdrant_unauthorized = qdrant_refused(exc)
    # Arango is asked only when it can answer: python-arango retries a refused connection
    # with backoff for about 18 s, which a stopped stack would add to every check. When
    # compose says it is running, it is asked even if Qdrant failed, because its 401 is
    # the doctor's only evidence that the store's password isn't consumer/.env's. When
    # compose couldn't say, it is asked only after Qdrant answered, as before; when compose
    # says it isn't running, it isn't asked at all.
    if "arango" in services or (not services_known and points is not None):
        try:
            entities = entity_count()
        except Exception as exc:
            arango_unauthorized = refused_credentials(exc)
    stores_read = stores_populated = False
    if points is not None and entities is not None:
        try:
            stores_populated = points > 0 and entities > 0
            stores_read = True
        except Exception:  # a count that isn't a number reads as unreadable, as it did
            stores_populated = False
    differs = arango_unauthorized and exported_password_differs(repo_root, env)

    releases = _release_fields(env, home)
    if releases.get("releases_held"):
        # During a change nobody can say what is missing: it may be on its way.
        known = stores_read and releases["release_health"].change is None
        releases["releases_emptied"] = _emptied(emptied) if known else None
    cursor_present = install_recorded(env, home)

    # [CRITIC] NOT find_spec from this process. That tests the wizard's interpreter, not
    # the one .mcp.json launches — and the repo's own `mcp/` directory (no __init__.py)
    # is importable as a namespace package, so find_spec("mcp") can report success on a
    # machine with no SDK installed at all. Ask the interpreter that does the work.
    mcp_deps = in_time(lambda: mcp_env.mcp_deps_installed(run, repo_root), False)
    disk = _container_disk(info, disk_usage)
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
        in_time(lambda: claude_step.user_scope_present(run), False),
        frozenset(services),
        services_known,
        stores_read,
        container_free_bytes=None if disk is None else int(disk[2]),
        container_free_on_windows=disk is not None and bool(windows_side.on_drive(disk[2])),
        arango_unauthorized=arango_unauthorized,
        arango_accepted=isinstance(entities, int),
        exported_password_differs=differs,
        qdrant_unauthorized=qdrant_unauthorized,
        env_unreadable=_unreadable(repo_root / "consumer" / ".env"),
        docker_late=info is no_answer,
        docker_case=case,
        **releases,
    )
