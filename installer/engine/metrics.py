"""Graph, container and volume metrics: what the app's meters and bar charts draw from.

``collect(ctx)`` reads four independent sections and never raises for a down stack: a
section that can't be read is ``None`` in the document, and its error card sits under
``unavailable``. Everything is read-only. Containers and volumes come from the container
runtime through ``ctx.run`` (``docker stats``, ``docker inspect`` for each container's own
memory limit, ``docker info`` and ``docker system df -v``); the graph counts
come from the same stores the release verbs use (``release_changes.connect_stores``);
free disk is ``shutil.disk_usage``, or in WSL2 the Windows drive's when that is less. Every
command and every store call has a time limit (`installer.engine.reading`), and before each store
call `EngineContext.go_on` may end it all.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from installer import docker_case, docker_probe, windows_side
from installer.engine import cards, reading, release_cards, release_changes
from installer.engine.bundle import SERVICES
from installer.errors import SetupError

SCHEMA = 1
KIND = "metrics"
# Rows a type or predicate chart keeps.
TOP = 12
_COMPOSE_LABEL = "com.docker.compose.project"
_UNITS = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}
_SIZE = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*([A-Za-z]*)\s*$")


@dataclass
class GraphCounts:
    """What the stores hold for one release (``release`` is None on a single-release install)."""

    release: str | None
    points: int
    entities: int
    edges: int
    types: list[tuple[str, int]] = field(default_factory=list)
    predicates: list[tuple[str, int]] = field(default_factory=list)


@dataclass
class ServiceUsage:
    """One container service's state and resource use (None where the runtime gave none).

    ``mem_limit_bytes`` is the container's own limit, and None when it has none.
    """

    name: str
    state: str
    mem_used_bytes: int | None
    mem_limit_bytes: int | None
    cpu_percent: float | None


@dataclass
class VolumeUsage:
    """One of the stack's named volumes and the bytes it holds."""

    name: str
    bytes: int | None


def parse_size(text) -> int | None:
    """Turn a runtime's size text (``612MiB``, ``1.2GB``, ``0B``) into bytes.

    Args:
        text: The size as the container runtime prints it.

    Returns:
        The bytes, or None when the text isn't a size.
    """
    found = _SIZE.match(str(text))
    if not found:
        return None
    scale = _UNITS.get((found.group(2) or "b").lower())
    return None if scale is None else int(float(found.group(1)) * scale)


def compose_project(ctx) -> str:
    """The compose project name of this install's stack.

    Compose names the project ``COMPOSE_PROJECT_NAME`` when set, else the compose file's
    directory (``consumer``), lowercased with other characters dropped.

    Args:
        ctx: The EngineContext.

    Returns:
        The project name containers and volumes are labelled with.
    """
    raw = ctx.env.get("COMPOSE_PROJECT_NAME") or (Path(ctx.repo_root) / "consumer").name
    return re.sub(r"[^a-z0-9_-]", "", raw.lower())


def _json_lines(text: str) -> list:
    """The JSON values on a runtime's output, one per line; lines that aren't JSON are skipped."""
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def _docker_down(ctx, what: str, result) -> SetupError:
    """The EMB-21 for a docker command that failed, saying what docker's own words allow."""
    case = docker_probe.case_for(ctx, result)
    if not case.says_more:
        return SetupError(
            "EMB-21",
            f"The container runtime didn't answer ({what}).",
            "Start your container runtime, then run `embeddington start`.",
            fix_command="embeddington start",
        )
    if case.way == docker_case.JOIN_GROUP:  # there is nothing to start
        wrong, fix = docker_case.advice(case, "try again")
        return SetupError("EMB-21", wrong, fix)
    wrong, fix = docker_case.advice(case, "run `embeddington start`")
    return SetupError("EMB-21", wrong, fix, fix_command="embeddington start")


def _own_limits(ctx, names: list[str]) -> dict[str, int]:
    """The memory limit of each container that has one, by container name.

    ``docker stats`` can't say: for a container without a limit it prints the runtime's whole
    memory. A container that has just gone away fails the call, but not the rest of its answer.
    """
    result = ctx.run(["docker", "inspect", "--format", "{{.Name}} {{.HostConfig.Memory}}", *names])
    limits = {}
    for line in result.out.splitlines():
        name, _, size = line.strip().removeprefix("/").partition(" ")
        if size.isdecimal() and int(size) > 0:  # 0 is how the runtime says "no limit"
            limits[name] = int(size)
    return limits


def read_memory_total(ctx) -> int | None:
    """The container runtime's whole memory (`stack.runtime_memory_bytes`), or None."""
    from installer import stack

    return stack.runtime_memory_bytes(ctx.run)


def read_services(ctx) -> list[ServiceUsage]:
    """Each of the stack's three services, with memory and CPU while it is running.

    Args:
        ctx: The EngineContext.

    Returns:
        One ServiceUsage per service in ``bundle.SERVICES``: ``running`` with its figures, or
        ``down`` with none (``docker stats`` lists only running containers).

    Raises:
        SetupError: EMB-21 when the container runtime doesn't answer.
    """
    result = ctx.run(["docker", "stats", "--no-stream", "--format", "{{json .}}"])
    if result.rc != 0:
        raise _docker_down(ctx, "docker stats", result)
    project = re.escape(compose_project(ctx))
    rows = {}
    for row in _json_lines(result.out):
        name = str(row.get("Name", "")) if isinstance(row, dict) else ""
        for service in SERVICES:
            if re.fullmatch(rf"{project}[-_]{service}[-_]\d+", name):
                rows[service] = row
    limits = _own_limits(ctx, [str(row["Name"]) for row in rows.values()]) if rows else {}
    usage = []
    for service in SERVICES:
        row = rows.get(service)
        if row is None:
            usage.append(ServiceUsage(service, "down", None, None, None))
            continue
        used = str(row.get("MemUsage", "")).partition("/")[0]
        cpu = str(row.get("CPUPerc", "")).rstrip("% ")
        try:
            cpu_percent = float(cpu)
        except ValueError:
            cpu_percent = None
        usage.append(
            ServiceUsage(
                service, "running", parse_size(used), limits.get(str(row["Name"])), cpu_percent
            )
        )
    return usage


def read_volumes(ctx) -> list[VolumeUsage]:
    """The stack's volumes (those labelled with its compose project) and their sizes.

    Args:
        ctx: The EngineContext.

    Returns:
        One VolumeUsage per volume, by name; ``bytes`` is None when the runtime can't size it.

    Raises:
        SetupError: EMB-21 when the container runtime doesn't answer.
    """
    result = ctx.run(
        ["docker", "system", "df", "-v", "--format", "{{json .}}"],
        timeout=reading.VOLUMES_SECONDS,
    )
    if result.rc != 0:
        raise _docker_down(ctx, "docker system df", result)
    wanted = f"{_COMPOSE_LABEL}={compose_project(ctx)}"
    volumes = []
    for doc in _json_lines(result.out):
        if not isinstance(doc, dict):
            continue
        # One document holding every list, or (older runtimes) one volume per line.
        for vol in doc["Volumes"] if isinstance(doc.get("Volumes"), list) else [doc]:
            if not isinstance(vol, dict) or "Name" not in vol or "Size" not in vol:
                continue
            if wanted not in str(vol.get("Labels", "")).split(","):
                continue
            # "N/A" and "-1" are what the runtime says for a volume it can't measure.
            size = parse_size(vol["Size"])
            volumes.append(VolumeUsage(str(vol["Name"]), size))
    return sorted(volumes, key=lambda v: v.name)


def read_graph(ctx) -> list[GraphCounts]:
    """The stores' counts: one row per held release, or one for a single-release install.

    Args:
        ctx: The EngineContext.

    Returns:
        The rows.

    Raises:
        SetupError: EMB-33 without a usable password, EMB-92 for a damaged release state.
        Exception: Whatever the stores raise when they don't answer.
    """

    def ask(question, *args, **how):
        ctx.go_on()
        return question(*args, **how)

    state = release_changes.load_state(ctx)
    _endpoints, qdrant, arango = release_changes.connect_stores(ctx, timeout=reading.STORE_SECONDS)
    if state is not None and state.held:
        rows = []
        for name in sorted(state.held):
            rows.append(
                GraphCounts(
                    name,
                    ask(qdrant.count_points_in_release, name),
                    ask(arango.count_entities_tagged, name),
                    ask(arango.count_edges_with_release, name),
                    ask(arango.counts_by_type, TOP, release=name),
                    ask(arango.counts_by_predicate, TOP, release=name),
                )
            )
        return rows
    # A single-release install's stores are named for the schema it installed, not the feeds'.
    from embeddington.apply.schema_names import resolve_schema_names
    from installer import import_step

    names = resolve_schema_names(import_step.installed_kg_schema(Path(ctx.repo_root) / "consumer"))
    arango.retarget(entities=names["entities"], relationships=names["relationships"])
    return [
        GraphCounts(
            None,
            ask(qdrant.point_count),
            ask(arango.entity_count),
            ask(arango.edge_count),
            ask(arango.counts_by_type, TOP),
            ask(arango.counts_by_predicate, TOP),
        )
    ]


def _error(ctx, exc) -> SetupError:
    """The card for a failed read; a store's 401 gets the installer's own wording (issue 193)."""
    from installer import state

    slow = reading.ran_out(exc)
    if slow is not None:
        return slow
    if state.qdrant_refused(exc):
        return SetupError(
            "EMB-33",
            "Qdrant refused consumer/.env's key (HTTP 401).",
            "Run `embeddington start`: it starts Qdrant with that key, and your data stays.",
            fix_command="embeddington start",
        )
    if state.refused_credentials(exc):
        differs = state.exported_password_differs(Path(ctx.repo_root), ctx.env)
        return SetupError(
            "EMB-33",
            state.refused_store_login_text(differs),
            "Set ARANGO_ROOT_PASSWORD in consumer/.env to the password the store was created "
            "with, then run `embeddington check`.",
            fix_command="embeddington check",
        )
    return release_cards.release_error(exc)


def collect(ctx, *, disk_usage=None) -> dict:
    """Read every metric; a section that can't be read becomes None with its card.

    Args:
        ctx: The EngineContext.
        disk_usage: ``shutil.disk_usage``-compatible callable (default: one that counts the
            Windows drive too in WSL2).

    Returns:
        ``{"schema": 1, "kind": "metrics", "graph", "services", "mem_total_bytes", "volumes",
        "disk_free_bytes", "unavailable"}``. ``unavailable`` maps each unreadable section's
        name to its error card; ``mem_total_bytes`` has none, and is None when the services
        can't be read either. Never raises for a down stack. What doesn't answer in time is
        unreadable, so this always ends. The container runtime isn't asked again then: what
        it would have been asked for gets the same card.
    """
    if disk_usage is None:
        # Before `Reading` gives each document a `run` of its own: a look at Windows is remembered
        # by its `run`, and has a time limit anyway.
        disk_usage = windows_side.disk_usage(ctx.run, platform=ctx.platform, env=ctx.env)
    ctx = reading.Reading(ctx).ctx
    unavailable: dict[str, dict] = {}

    def section(name, read, shape):
        try:
            return shape(read())
        except Exception as exc:  # noqa: BLE001 - every failure becomes that section's card
            unavailable[name] = cards.card(_error(ctx, exc))
            return None

    def rows(items):
        return [asdict(i) for i in items]

    graph = section("graph", lambda: read_graph(ctx), rows)
    services = section("services", lambda: read_services(ctx), rows)
    return {
        "schema": SCHEMA,
        "kind": KIND,
        "graph": graph,
        "services": services,
        "mem_total_bytes": None if services is None else read_memory_total(ctx),
        "volumes": section("volumes", lambda: read_volumes(ctx), rows),
        "disk_free_bytes": section(
            "disk_free_bytes", lambda: disk_usage(str(ctx.repo_root)).free, int
        ),
        "unavailable": unavailable,
    }
