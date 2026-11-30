"""Latency and memory profile: Neo4j vs Arango+Qdrant (#149, spec 5.6).

Reuses the Task 9 parity sweep for everything that touches a store: the sweep's
per-store subprocess worker measures wall time per tool call *inside* the worker
(so interpreter start-up is never counted) and the sweep's verdict decides
step-down pass/fail. This module adds:

* latency statistics per tool and store: "first call (fresh client)" (first call of a
  tool in a fresh worker; DB caches are NOT cold) and "repeat-call warm" p50/p95 over
  ``SWEEP_REPS`` repeats (default 5);
* container memory sampled every second from ``docker stats`` in a background
  thread (Neo4j alone, battery Arango + Qdrant combined, embed sidecar reported
  separately because it is shared);
* image size, on-disk volume size, cold-start-to-ready and Task 4 import/index
  timings;
* the memory-cap step-down: restart only the Neo4j container at each cap (data
  volume kept, never ``down -v``), re-run the sweep, stop at the first failure and
  restore the original cap.

Heap/pagecache scaling rule (recorded in every report): ``heap = max(512 MiB,
25% of cap)``, ``pagecache = 50% of cap``; the remaining 25% is off-heap/JVM room.

Credential hazard: the login shell exports PROD's ``ARANGO_ROOT_PASSWORD`` and
docker compose gives shell env priority over ``--env-file``. Every compose
invocation here runs with an allowlisted environment that never contains it.

CLI (live, controller-run)::

    python -m tests.neo4j_eval.perf_memory --dataset P
    python -m tests.neo4j_eval.perf_memory --dataset C --step-down 8g,6g,4g,3g
"""

from __future__ import annotations

import argparse
import atexit
import datetime as dt
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from tests.neo4j_eval import parity_sweep as ps
from tests.neo4j_eval.safety import assert_test_endpoint

TESTS_DIR = Path(__file__).resolve().parent.parent
NEO4J_COMPOSE = TESTS_DIR / "docker-compose.neo4j.yml"
BATTERY_COMPOSE = TESTS_DIR / "docker-compose.battery.yml"
TEST_ENV_FILE = Path("~/.config/embeddington-neo4j-eval/test.env").expanduser()
NEO4J_PROJECT = "embeddington-neo4j"
BATTERY_PROJECT = "embeddington-battery"
NEO4J_HTTP = "http://localhost:19413"
NEO4J_BOLT = "bolt://localhost:19414"
DEFAULT_REPS = 5
READY_TIMEOUT_S = 300
SAMPLE_INTERVAL_S = 1.0
IDLE_SAMPLES = 5
HEAP_FRACTION = 0.25
HEAP_MIN_MIB = 512
PAGECACHE_FRACTION = 0.5
SCALING_RULE = (
    f"heap = max({HEAP_MIN_MIB}m, {int(HEAP_FRACTION * 100)}% of cap); "
    f"pagecache = {int(PAGECACHE_FRACTION * 100)}% of cap; rest is off-heap/JVM headroom"
)

# Variables a compose child may inherit. ARANGO_*/NEO4J_*/QDRANT_* are deliberately
# absent so the shell's PROD ARANGO_ROOT_PASSWORD can never reach docker compose.
_COMPOSE_ENV_NAMES = frozenset({"PATH", "HOME", "USER", "LANG", "XDG_RUNTIME_DIR"})
_COMPOSE_ENV_PREFIXES = ("DOCKER_", "LC_")

_UNIT_MIB = {
    "B": 1 / 1048576,
    "KIB": 1 / 1024,
    "MIB": 1.0,
    "GIB": 1024.0,
    "TIB": 1048576.0,
    "KB": 1 / 1024,
    "MB": 1.0,
    "GB": 1024.0,
    "TB": 1048576.0,
}

Run = Callable[..., Any]


# ------------------------------------------------------------------ statistics


def percentile(values: list[float], q: float) -> float:
    """Linear-interpolated percentile (the numpy default method).

    Args:
        values: Samples (any order, non-empty).
        q: Percentile in ``[0, 100]``.

    Returns:
        The interpolated percentile.

    Raises:
        ValueError: On an empty list.
    """
    if not values:
        raise ValueError("percentile of empty list")
    xs = sorted(values)
    pos = (len(xs) - 1) * q / 100.0
    lo, hi = math.floor(pos), math.ceil(pos)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def parse_mem_mib(text: str) -> float:
    """Parse a docker size such as ``2.405GiB`` or ``512KiB`` into MiB.

    Args:
        text: Number with unit (``B``, ``KiB``, ``MiB``, ``GiB``, ``TiB``).

    Returns:
        Size in MiB.

    Raises:
        ValueError: On an unparseable value.
    """
    m = re.fullmatch(r"\s*([0-9]*\.?[0-9]+)\s*([A-Za-z]+)\s*", text)
    if not m or m.group(2).upper() not in _UNIT_MIB:
        raise ValueError(f"cannot parse docker size {text!r}")
    return float(m.group(1)) * _UNIT_MIB[m.group(2).upper()]


def parse_docker_stats_mem(text: str) -> tuple[float, float]:
    """Parse a ``docker stats`` MemUsage cell ``"2.405GiB / 10GiB"``.

    Args:
        text: ``used / limit`` string.

    Returns:
        ``(used_mib, limit_mib)``.

    Raises:
        ValueError: If the cell is not ``used / limit``.
    """
    parts = text.split("/")
    if len(parts) != 2:
        raise ValueError(f"cannot parse docker stats memory {text!r}")
    return parse_mem_mib(parts[0]), parse_mem_mib(parts[1])


def latency_stats(first_ms: list[float], warm_ms: list[float]) -> dict:
    """Summarise one tool's timings.

    Args:
        first_ms: First call of the tool in a fresh worker (one per worker run).
        warm_ms: Every later call.

    Returns:
        ``cold_ms`` (first cold sample), ``warm_p50_ms``, ``warm_p95_ms``, ``n_warm``.
    """
    return {
        "first_call_ms": round(first_ms[0], 2) if first_ms else None,
        "repeat_p50_ms": round(percentile(warm_ms, 50), 2) if warm_ms else None,
        "repeat_p95_ms": round(percentile(warm_ms, 95), 2) if warm_ms else None,
        "n_repeat": len(warm_ms),
    }


def summarize_timings(plan: list[dict], results: dict[str, dict]) -> dict[str, dict]:
    """Aggregate worker timings into per-tool latency stats.

    Args:
        plan: The plan sent to the worker (``key``, ``tool``).
        results: Worker output ``{key: {"ok"|"error", "ms": [..]}}``.

    Returns:
        ``{tool: latency_stats}``. The very first call of each tool is "cold";
        the first call of every other key of that tool and all repeats are warm.
        Calls that errored contribute nothing.
    """
    tool_of = {c["key"]: c["tool"] for c in plan}
    cold: dict[str, list[float]] = {}
    warm: dict[str, list[float]] = {}
    for call in plan:
        res = results.get(call["key"], {})
        if "ok" not in res:
            continue
        times = res.get("ms") or []
        tool = tool_of[call["key"]]
        if tool not in cold and times:
            cold[tool] = [times[0]]
            times = times[1:]
        warm.setdefault(tool, []).extend(times)
    return {
        t: latency_stats(cold.get(t, []), warm.get(t, [])) for t in sorted(set(tool_of.values()))
    }


# -------------------------------------------------------------- compose + caps


def parse_cap_mib(cap: str) -> int:
    """Parse a cap such as ``8g`` / ``512m`` into MiB.

    Args:
        cap: Docker-style size.

    Returns:
        MiB.

    Raises:
        ValueError: On a malformed value.
    """
    m = re.fullmatch(r"(\d+)([mMgG])", cap.strip())
    if not m:
        raise ValueError(f"bad memory cap {cap!r}")
    return int(m.group(1)) * (1024 if m.group(2).lower() == "g" else 1)


def scale_memory(cap: str) -> dict[str, str]:
    """Apply the heap/pagecache scaling rule to a cap.

    Args:
        cap: Container cap such as ``4g``.

    Returns:
        ``NEO4J_MEMORY_CAP``, ``NEO4J_HEAP``, ``NEO4J_PAGECACHE`` (MiB strings).
    """
    mib = parse_cap_mib(cap)
    heap = max(HEAP_MIN_MIB, int(mib * HEAP_FRACTION))
    page = int(mib * PAGECACHE_FRACTION)
    return {
        "NEO4J_MEMORY_CAP": cap,
        "NEO4J_HEAP": f"{heap}m",
        "NEO4J_PAGECACHE": f"{page}m",
    }


def compose_env(
    extra: dict[str, str] | None = None, base: dict[str, str] | None = None
) -> dict[str, str]:
    """Build the allowlisted environment for a docker compose child.

    Args:
        extra: Variables to add (e.g. the scaled Neo4j memory settings).
        base: Environment to filter (default ``os.environ``).

    Returns:
        Environment with no ``ARANGO_*``/``NEO4J_*``/``QDRANT_*`` leakage from the shell.
    """
    src = os.environ if base is None else base
    env = {
        k: v
        for k, v in src.items()
        if k in _COMPOSE_ENV_NAMES or k.startswith(_COMPOSE_ENV_PREFIXES)
    }
    env.update(extra or {})
    return env


def neo4j_up_argv(env_file: Path = TEST_ENV_FILE) -> list[str]:
    """Argv that recreates only the Neo4j container (data volume kept).

    Args:
        env_file: Test credentials file passed with ``--env-file``.

    Returns:
        The ``docker compose ... up -d --force-recreate neo4j`` argv.
    """
    return [
        "docker",
        "compose",
        "-p",
        NEO4J_PROJECT,
        "-f",
        str(NEO4J_COMPOSE),
        "--env-file",
        str(env_file),
        "up",
        "-d",
        "--force-recreate",
        "neo4j",
    ]


def restart_neo4j(
    cap_env: dict[str, str], run: Run = subprocess.run, env_file: Path = TEST_ENV_FILE
) -> None:
    """Recreate Neo4j with a new cap (never ``down -v``).

    Args:
        cap_env: Output of :func:`scale_memory`.
        run: ``subprocess.run`` stand-in for tests.
        env_file: Test credentials file.

    Raises:
        RuntimeError: If compose exits non-zero.
    """
    argv = neo4j_up_argv(env_file)
    assert "down" not in argv and "-v" not in argv
    proc = run(argv, env=compose_env(cap_env), capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(f"compose up failed: {str(proc.stderr)[-300:]}")


def wait_ready(
    timeout_s: float = READY_TIMEOUT_S,
    http_ok: Callable[[], bool] | None = None,
    bolt_ok: Callable[[], bool] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> float:
    """Wait for HTTP 19413 and a Bolt ``RETURN 1``.

    Args:
        timeout_s: Give up after this long.
        http_ok: Probe returning True when the HTTP port answers (default: real probe).
        bolt_ok: Probe returning True when ``RETURN 1`` works (default: real probe).
        sleep: Sleep function (injectable).
        clock: Monotonic clock (injectable).

    Returns:
        Seconds waited until both probes passed.

    Raises:
        TimeoutError: If readiness is not reached in time.
    """
    http_ok, bolt_ok = http_ok or _http_probe, bolt_ok or _bolt_probe
    start = clock()
    while clock() - start < timeout_s:
        try:
            if http_ok() and bolt_ok():
                return clock() - start
        except Exception:  # noqa: BLE001 - not up yet
            pass
        sleep(2.0)
    raise TimeoutError(f"neo4j not ready within {timeout_s}s")


def _http_probe() -> bool:
    assert_test_endpoint(NEO4J_HTTP)
    with urllib.request.urlopen(NEO4J_HTTP, timeout=5) as resp:  # noqa: S310 - loopback test port
        return resp.status == 200


def _bolt_probe() -> bool:
    from neo4j import GraphDatabase
    from tests.neo4j_eval.stage_data import load_test_env

    assert_test_endpoint(NEO4J_BOLT.replace("bolt://", "http://"))
    pw = load_test_env()["NEO4J_PASSWORD"]
    with GraphDatabase.driver(NEO4J_BOLT, auth=("neo4j", pw)) as drv:
        with drv.session() as s:
            return s.run("RETURN 1 AS x").single()["x"] == 1


# ------------------------------------------------------------------- sampling


def classify_container(service: str, project: str) -> str | None:
    """Map a compose service to a report group.

    Args:
        service: ``com.docker.compose.service`` label.
        project: ``com.docker.compose.project`` label.

    Returns:
        ``neo4j``, ``battery`` (Arango + Qdrant), ``embed`` or None (not ours).
    """
    if project == NEO4J_PROJECT and service == "neo4j":
        return "neo4j"
    if project == BATTERY_PROJECT:
        if service in ("arangodb", "qdrant"):
            return "battery"
        if service == "embed":
            return "embed"
    return None


def parse_stats_lines(output: str, groups: dict[str, str]) -> dict[str, float]:
    """Sum MiB per group from ``docker stats --no-stream`` output.

    Args:
        output: Lines of ``<name>|<used / limit>``.
        groups: Container name -> group (from :func:`classify_container`).

    Returns:
        ``{group: used_mib}`` (battery = Arango + Qdrant combined).
    """
    totals: dict[str, float] = {}
    for line in output.splitlines():
        name, _, cell = line.partition("|")
        group = groups.get(name.strip())
        if group is None:
            continue
        try:
            used, _limit = parse_docker_stats_mem(cell)
        except ValueError:
            continue
        totals[group] = totals.get(group, 0.0) + used
    return totals


def discover_groups(run: Run = subprocess.run) -> dict[str, str]:
    """Resolve container names to report groups via compose labels.

    Args:
        run: ``subprocess.run`` stand-in.

    Returns:
        ``{container_name: group}`` for the test stacks only.
    """
    fmt = (
        '{{.Names}}|{{.Label "com.docker.compose.project"}}|{{.Label "com.docker.compose.service"}}'
    )
    out = run(["docker", "ps", "--format", fmt], capture_output=True, text=True, timeout=30).stdout
    groups: dict[str, str] = {}
    for line in str(out).splitlines():
        name, project, service = (line.split("|") + ["", ""])[:3]
        g = classify_container(service, project)
        if g:
            groups[name] = g
    return groups


class MemorySampler:
    """Background 1 Hz ``docker stats`` sampler; use as a context manager."""

    def __init__(
        self, groups: dict[str, str], run: Run = subprocess.run, interval: float = SAMPLE_INTERVAL_S
    ):
        """Create a sampler.

        Args:
            groups: Container name -> group.
            run: ``subprocess.run`` stand-in.
            interval: Seconds between samples.
        """
        self.groups, self._run, self._interval = groups, run, interval
        self.samples: list[tuple[float, dict[str, float]]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                out = self._run(
                    ["docker", "stats", "--no-stream", "--format", "{{.Name}}|{{.MemUsage}}"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                ).stdout
                self.samples.append((time.time(), parse_stats_lines(str(out), self.groups)))
            except Exception:  # noqa: BLE001 - a failed sample must not kill the sweep
                pass
            self._stop.wait(self._interval)

    def __enter__(self) -> "MemorySampler":
        """Start sampling."""
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        """Stop sampling."""
        self._stop.set()
        self._thread.join(timeout=60)


def summarize_memory(samples: list[tuple[float, dict[str, float]]]) -> dict[str, dict]:
    """Per-group min/peak/mean MiB over a sample window.

    Args:
        samples: ``(timestamp, {group: mib})`` rows.

    Returns:
        ``{group: {peak_mib, mean_mib, min_mib, n}}``.
    """
    series: dict[str, list[float]] = {}
    for _, row in samples:
        for g, v in row.items():
            series.setdefault(g, []).append(v)
    return {
        g: {
            "peak_mib": round(max(v), 1),
            "mean_mib": round(sum(v) / len(v), 1),
            "min_mib": round(min(v), 1),
            "n": len(v),
        }
        for g, v in series.items()
    }


def measure_idle(
    groups: dict[str, str], run: Run = subprocess.run, n: int = IDLE_SAMPLES
) -> dict[str, dict]:
    """Sample idle memory (after load/restart, before the sweep).

    Args:
        groups: Container name -> group.
        run: ``subprocess.run`` stand-in.
        n: Samples to take (1 s apart).

    Returns:
        :func:`summarize_memory` over the idle window.
    """
    with MemorySampler(groups, run) as sampler:
        time.sleep(n * SAMPLE_INTERVAL_S)
    return summarize_memory(sampler.samples)


# ------------------------------------------------------------------ static sizes


def sample_cadence(samples: list[tuple[float, dict[str, float]]]) -> float | None:
    """Measured mean interval between docker stats samples.

    Args:
        samples: ``(timestamp, row)`` rows.

    Returns:
        Mean seconds between samples, or None with fewer than two.
    """
    if len(samples) < 2:
        return None
    return round((samples[-1][0] - samples[0][0]) / (len(samples) - 1), 2)


def require_groups(groups: dict[str, str]) -> None:
    """Refuse to measure without a Neo4j container to sample.

    Args:
        groups: Container name -> group.

    Raises:
        RuntimeError: If no container maps to ``neo4j``.
    """
    if "neo4j" not in groups.values():
        raise RuntimeError("no neo4j container discovered; memory evidence would be empty")


def guarded_restore(restore: Callable[[], None]) -> str | None:
    """Run the cap restore, converting a failure into a loud message.

    Args:
        restore: Restore callable.

    Returns:
        None on success, else the warning to record in the report.
    """
    try:
        restore()
    except Exception as exc:  # noqa: BLE001 - must not lose step-down results
        return (
            f"RESTORE FAILED ({type(exc).__name__}: {exc}); "
            "the Neo4j stack may be left at a lower cap"
        )
    return None


def run_step_down(
    caps: list[str], run_at_cap: Callable[[str], dict], restore: Callable[[], None]
) -> tuple[list[dict], str | None]:
    """Step down and restore, never losing results to a restore failure.

    Args:
        caps: Caps, largest first.
        run_at_cap: Per-cap runner.
        restore: Restore callable.

    Returns:
        ``(results, restore_error_or_None)``.
    """
    results = step_down(caps, run_at_cap)
    return results, guarded_restore(restore)


def run_cap(
    cap: str,
    restart: Callable[[dict], None],
    wait: Callable[[], Any],
    discover: Callable[[], dict[str, str]],
    profile: Callable[[dict[str, str]], dict],
    oom: Callable[[], bool],
) -> dict:
    """Measure one cap: recreate, wait, rediscover containers, sweep, judge.

    Args:
        cap: Cap such as ``4g``.
        restart: Recreates Neo4j with the scaled settings.
        wait: Blocks until ready.
        discover: Re-resolves container groups (the container id changed).
        profile: Runs the profiled sweep for the groups.
        oom: Whether Docker reports OOMKilled.

    Returns:
        Record with ``passed`` False if the sweep did not PASS, the container was
        OOM-killed, or no Neo4j memory sample exists (``memory_missing``).

    Raises:
        RuntimeError: If no Neo4j container is discovered after the restart.
    """
    mem = scale_memory(cap)
    t0 = time.monotonic()
    restart(mem)
    wait()
    started_s = time.monotonic() - t0
    groups = discover()
    require_groups(groups)
    prof = profile(groups)
    lat = prof["latency"].get("neo4j", {})
    peak = prof["memory"].get("neo4j", {}).get("peak_mib")
    firsts = [v["first_call_ms"] for v in lat.values() if v.get("first_call_ms") is not None]
    killed = oom()
    return {
        "heap": mem["NEO4J_HEAP"],
        "pagecache": mem["NEO4J_PAGECACHE"],
        "start_to_ready_s": round(started_s, 1),
        "cold_after_restart_ms": round(sum(firsts) / len(firsts), 2) if firsts else None,
        "verdict": prof["verdict"],
        "oom_killed": killed,
        "neo4j_peak_mib": peak,
        "memory_missing": peak is None,
        "max_repeat_p95_ms": max_p95(lat),
        "latency": lat,
        "passed": prof["verdict"] == "PASS" and not killed and peak is not None,
    }


def parse_df_volume_size(df_output: str, volume: str) -> str | None:
    """Find a volume's size in ``docker system df -v`` output.

    Args:
        df_output: Full command output.
        volume: Volume name.

    Returns:
        The SIZE cell (e.g. ``12.3GB``) or None if the volume is not listed.
    """
    for line in df_output.splitlines():
        cols = line.split()
        if len(cols) >= 3 and cols[0] == volume:
            return cols[-1]
    return None


def compose_images(compose_path: Path) -> list[str]:
    """List image references declared in a compose file.

    Args:
        compose_path: Compose file.

    Returns:
        Image refs (``image:`` values; digest suffix kept).
    """
    return re.findall(r"^\s*image:\s*(\S+)", compose_path.read_text(), flags=re.M)


def static_sizes(run: Run = subprocess.run) -> dict:
    """Image and volume sizes (read-only docker queries).

    Args:
        run: ``subprocess.run`` stand-in.

    Returns:
        ``images`` (ref -> bytes or None), ``volumes`` (name -> size string or None).
    """
    images: dict[str, int | None] = {}
    for ref in compose_images(NEO4J_COMPOSE) + compose_images(BATTERY_COMPOSE):
        p = run(
            ["docker", "image", "inspect", "--format", "{{.Size}}", ref],
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = str(p.stdout).strip()
        images[ref.split("@")[0]] = int(out) if p.returncode == 0 and out.isdigit() else None
    df = run(["docker", "system", "df", "-v"], capture_output=True, text=True, timeout=120)
    volumes = {
        v: parse_df_volume_size(str(df.stdout), v)
        for v in (
            f"{NEO4J_PROJECT}_neo4j_data",
            f"{BATTERY_PROJECT}_battery_qdrant",
            f"{BATTERY_PROJECT}_battery_arango",
        )
    }
    return {"images": images, "volumes": volumes}


# ----------------------------------------------------------------- profiling


def make_timing_runner(base: ps.Runner, reps: int, record: dict[str, dict[str, Any]]) -> ps.Runner:
    """Wrap a sweep runner so each call repeats and timings are captured.

    Comparison semantics are unchanged: the wrapper strips the ``ms`` field and
    returns the same ``{key: {"ok"|"error"}}`` mapping the sweep expects.

    Args:
        base: Runner from :func:`parity_sweep.subprocess_runner` (or a stub).
        reps: Warm repeats; each call runs ``reps + 1`` times (the first is the first-call sample).
        record: Filled with ``{store: {"plan": [...], "results": {...}}}`` per plan
            (accumulated across phases).

    Returns:
        A runner for :func:`parity_sweep.run_sweep`.
    """

    def run(store: str, plan: list[dict]) -> dict[str, dict]:
        out = base(store, [dict(c, reps=reps + 1) for c in plan])
        slot = record.setdefault(store, {"plan": [], "results": {}})
        slot["plan"].extend(plan)
        slot["results"].update(out)
        return {k: {kk: vv for kk, vv in v.items() if kk != "ms"} for k, v in out.items()}

    return run


def profile_sweep(
    queries: list[dict],
    base_runner: ps.Runner,
    dangling: set[str],
    dataset: str,
    groups: dict[str, str],
    reps: int = DEFAULT_REPS,
    run: Run = subprocess.run,
    judge: Any = None,
) -> dict:
    """Run the parity sweep once with timing and memory sampling.

    Args:
        queries: Battery queries.
        base_runner: Per-store subprocess runner.
        dangling: Explained dangling source-edge keys.
        dataset: Dataset label.
        groups: Container name -> group.
        reps: Warm repeats.
        run: ``subprocess.run`` stand-in for docker stats.
        judge: Optional live tie judge (:class:`tie_explain.LiveJudge`). When given, the
            verdict is the JUDGED sweep verdict (provable tie diffs explained), exactly as
            the parity sweep reports it. Its counterfactual replays use the untimed
            ``base_runner``, and memory sampling stops when the sweep's store traffic ends,
            so judging never perturbs latency or peak-memory figures.

    Returns:
        ``verdict`` (sweep status, judged when ``judge`` is given), ``latency`` per
        store/tool, ``memory`` per group (``peak_mib`` is the sweep-window peak),
        ``sweep_seconds``.
    """
    record: dict[str, dict] = {}
    t0 = time.monotonic()
    sampler = MemorySampler(groups, run)
    if judge is not None and hasattr(judge, "bind_runner"):
        judge.bind_runner(base_runner)  # untimed: replays must not enter the latency record
    sampler.__enter__()
    try:
        report = ps.run_sweep(
            queries,
            make_timing_runner(base_runner, reps, record),
            dangling,
            dataset,
            judge=judge,
            after_collect=lambda: sampler.__exit__(None, None, None),
        )
    finally:
        sampler.__exit__(None, None, None)  # idempotent
    return {
        "judged": judge is not None,
        "explained_tie": report.get("explained_tie", []),
        "verdict": report["status"],
        "unexplained": report["unexplained"],
        "store_errors": report["store_errors"],
        "latency": {s: summarize_timings(v["plan"], v["results"]) for s, v in record.items()},
        "memory": summarize_memory(sampler.samples),
        "sample_cadence_s": sample_cadence(sampler.samples),
        "sweep_seconds": round(time.monotonic() - t0, 1),
    }


def max_p95(latency: dict[str, dict]) -> float | None:
    """Largest warm p95 across tools of one store.

    Args:
        latency: ``{tool: latency_stats}``.

    Returns:
        Max ``warm_p95_ms`` or None when nothing was timed.
    """
    vals = [v["repeat_p95_ms"] for v in latency.values() if v.get("repeat_p95_ms") is not None]
    return max(vals) if vals else None


def step_down(
    caps: list[str],
    run_at_cap: Callable[[str], dict],
    restore: Callable[[], None] | None = None,
) -> list[dict]:
    """Walk caps in order, stopping at the first failure.

    Args:
        caps: Caps, largest first (e.g. ``["8g","6g","4g","3g"]``).
        run_at_cap: Restarts at the cap and returns a dict with ``passed`` (bool);
            may raise (startup timeout, OOM) which counts as a failure.
        restore: Called in ``finally`` to restore the original cap.

    Returns:
        One record per attempted cap; the last is the failing one, if any. Caps after
        the first failure are never attempted.
    """
    results: list[dict] = []
    try:
        for cap in caps:
            try:
                rec = dict(run_at_cap(cap))
            except Exception as exc:  # noqa: BLE001 - any failure at a cap stops the walk
                rec = {"passed": False, "error": f"{type(exc).__name__}: {exc}"}
            rec["cap"] = cap
            results.append(rec)
            if not rec.get("passed"):
                break
    finally:
        if restore:
            restore()
    return results


def smallest_passing(results: list[dict]) -> str | None:
    """Smallest cap that passed.

    Args:
        results: Output of :func:`step_down`.

    Returns:
        The last passing cap in the walk, or None.
    """
    passed = [r["cap"] for r in results if r.get("passed")]
    return passed[-1] if passed else None


def was_oom_killed(run: Run = subprocess.run) -> bool:
    """Whether the Neo4j container was OOM-killed (read-only inspect).

    Args:
        run: ``subprocess.run`` stand-in.

    Returns:
        True if Docker reports ``OOMKilled``.
    """
    p = run(
        ["docker", "inspect", "--format", "{{.State.OOMKilled}}", f"{NEO4J_PROJECT}-neo4j-1"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return str(p.stdout).strip().lower() == "true"


def render_md(report: dict) -> str:
    """Render the profile as Markdown.

    Args:
        report: Report from :func:`main`.

    Returns:
        Markdown text.
    """
    lines = [
        f"# Neo4j perf/memory profile - dataset {report['dataset']}",
        "",
        f"Scaling rule: {report['scaling_rule']}",
        f"Repeat-call reps: {report['reps']}",
        "",
        f"Sweep verdict: **{report['baseline']['verdict']}**",
        "",
        "## Latency (ms)",
        "",
        "| store | tool | first call (fresh client) | repeat-call warm p50 "
        "| repeat-call warm p95 |",
        "|---|---|---|---|---|",
    ]
    for store, tools in report["baseline"]["latency"].items():
        for tool, s in tools.items():
            lines.append(
                f"| {store} | {tool} | {s['first_call_ms']} | {s['repeat_p50_ms']} "
                f"| {s['repeat_p95_ms']} |"
            )
    lines += ["", "## Memory (MiB)", "", "| group | idle mean | sweep peak |", "|---|---|---|"]
    for g, m in report["baseline"]["memory"].items():
        idle = report["idle_memory"].get(g, {}).get("mean_mib")
        lines.append(f"| {g} | {idle} | {m['peak_mib']} |")
    lines += [
        "",
        f"Cap in effect: {report.get('baseline_cap')}",
        f"Measured docker-stats sample cadence: {report['baseline'].get('sample_cadence_s')} s "
        "(peaks can miss spikes shorter than this)",
        "Latency labels: 'first call (fresh client)' is the first call in a new worker with warm "
        "DB caches, NOT a cold start; only step-down rows carry cold-after-restart.",
        "",
    ]
    if report.get("restore_error"):
        lines += [f"**{report['restore_error']}**", ""]
    if report.get("step_down"):
        lines += [
            "## Step-down",
            "",
            "| cap | heap | pagecache | passed | verdict | neo4j peak MiB | max repeat p95 ms "
            "| cold-after-restart ms (neo4j first call) | start-to-ready s |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for r in report["step_down"]:
            lines.append(
                f"| {r['cap']} | {r.get('heap')} | {r.get('pagecache')} | {r.get('passed')} | "
                f"{r.get('verdict', r.get('error'))} | {r.get('neo4j_peak_mib')} | "
                f"{r.get('max_repeat_p95_ms')} | {r.get('cold_after_restart_ms')} | "
                f"{r.get('start_to_ready_s')} |"
            )
        lines += [
            "",
            f"Smallest passing cap: **{report.get('smallest_passing_cap')}**",
            f"8g consumer bar: **{report.get('passes_8g')}**",
            "",
        ]
    lines += [
        "## Sizes and build",
        "",
        "```json",
        json.dumps({"static": report["static"], "load_timings": report["load_timings"]}, indent=2),
        "```",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI: profile a dataset, optionally stepping the Neo4j cap down.

    Args:
        argv: Argument list (default ``sys.argv[1:]``).

    Returns:
        0 on completion with a PASS baseline, 1 otherwise.
    """
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dataset", choices=["P", "C"], required=True)
    ap.add_argument("--step-down", default="", help="comma list of caps, e.g. 8g,6g,4g,3g")
    ap.add_argument("--reps", type=int, default=int(os.environ.get("SWEEP_REPS", DEFAULT_REPS)))
    ap.add_argument(
        "--restore-cap",
        default=os.environ.get("NEO4J_MEMORY_CAP", "8g"),
        help="cap to restore after a step-down (the cap the stack was running at)",
    )
    args = ap.parse_args(argv)

    from tests.battery_queries import IDENTIFIER_QUERIES, QUERIES
    from tests.neo4j_eval.safety import preflight, secure_scratch_root

    secure_scratch_root(ps.SCRATCH)
    from tests.neo4j_eval.stage_data import load_test_env

    manifest = json.loads((ps.SCRATCH / args.dataset / "manifest.json").read_text())
    envs = {s: ps.store_env(s, manifest, load_test_env()) for s in ps.STORES}
    base = ps.subprocess_runner(envs)
    queries = [*QUERIES, *IDENTIFIER_QUERIES]
    dangling = ps.load_dangling_keys(ps.SCRATCH / args.dataset / "dangling_edges.json")
    groups = discover_groups()
    require_groups(groups)
    from tests.neo4j_eval.tie_explain import LiveJudge

    test_env = load_test_env()
    judge = LiveJudge(
        test_env["ARANGO_ROOT_PASSWORD"],
        test_env["NEO4J_PASSWORD"],
        manifest["arango_database"],
        args.dataset,
    )
    atexit.register(judge.close)
    timings_f = ps.SCRATCH / args.dataset / "load_timings.json"

    report: dict[str, Any] = {
        "dataset": args.dataset,
        "reps": args.reps,
        "scaling_rule": SCALING_RULE,
        "baseline_cap": args.restore_cap,
        "idle_memory": measure_idle(groups),
        "static": static_sizes(),
        "load_timings": json.loads(timings_f.read_text()) if timings_f.exists() else None,
        "baseline": profile_sweep(
            queries, base, dangling, args.dataset, groups, args.reps, judge=judge
        ),
    }

    caps = [c for c in args.step_down.split(",") if c]
    if caps:
        preflight()

        def at_cap(cap: str) -> dict:
            return run_cap(
                cap,
                restart=restart_neo4j,
                wait=wait_ready,
                discover=discover_groups,
                profile=lambda g: profile_sweep(
                    queries, base, dangling, args.dataset, g, args.reps, judge=judge
                ),
                oom=was_oom_killed,
            )

        def restore() -> None:
            restart_neo4j(scale_memory(args.restore_cap))
            wait_ready()

        report["step_down"], report["restore_error"] = run_step_down(caps, at_cap, restore)
        if report["restore_error"]:
            print(f"WARNING: {report['restore_error']}", file=sys.stderr)
        report["smallest_passing_cap"] = smallest_passing(report["step_down"])
        report["passes_8g"] = any(r["cap"] == "8g" and r.get("passed") for r in report["step_down"])

    ps.RESULTS_DIR.mkdir(exist_ok=True)
    stem = ps.RESULTS_DIR / f"{dt.date.today().isoformat()}-neo4j-perf-{args.dataset}"
    stem.with_suffix(".json").write_text(json.dumps(report, indent=2, default=str) + "\n")
    stem.with_suffix(".md").write_text(render_md(report))
    print(f"{report['baseline']['verdict']}: wrote {stem}.{{json,md}}")
    return 0 if report["baseline"]["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
