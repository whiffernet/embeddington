"""Unit tests for the perf/memory profiler (stubs only; no docker, no live stores)."""

from __future__ import annotations

import types
from pathlib import Path

import pytest
from tests.neo4j_eval import perf_memory as pm


def test_percentiles():
    xs = [10, 20, 30, 40, 50]
    assert pm.percentile(xs, 50) == 30
    assert pm.percentile(xs, 95) == pytest.approx(48.0)
    assert pm.percentile([5], 95) == 5
    assert pm.percentile([3, 1, 2], 50) == 2
    with pytest.raises(ValueError):
        pm.percentile([], 50)


def test_parse_docker_stats_mem():
    used, limit = pm.parse_docker_stats_mem("2.405GiB / 10GiB")
    assert used == pytest.approx(2.405 * 1024)
    assert limit == pytest.approx(10 * 1024)
    assert pm.parse_docker_stats_mem("512MiB / 8GiB") == (512.0, 8192.0)
    assert pm.parse_docker_stats_mem("2048KiB / 1GiB")[0] == pytest.approx(2.0)
    with pytest.raises(ValueError):
        pm.parse_docker_stats_mem("garbage")


def test_step_down_stops_at_first_failure():
    attempted = []

    def run(cap):
        attempted.append(cap)
        return {"passed": cap not in ("4g", "3g")}

    restored = []
    res = pm.step_down(["8g", "6g", "4g", "3g"], run, restore=lambda: restored.append(1))
    assert attempted == ["8g", "6g", "4g"]
    assert [r["passed"] for r in res] == [True, True, False]
    assert pm.smallest_passing(res) == "6g"
    assert restored == [1]


def test_step_down_exception_is_failure_and_still_restores():
    restored = []

    def run(cap):
        raise TimeoutError("startup")

    res = pm.step_down(["8g", "6g"], run, restore=lambda: restored.append(1))
    assert len(res) == 1 and not res[0]["passed"] and "TimeoutError" in res[0]["error"]
    assert restored == [1]


def test_scale_memory_rule():
    m = pm.scale_memory("8g")
    assert (m["NEO4J_HEAP"], m["NEO4J_PAGECACHE"]) == ("2048m", "4096m")
    s = pm.scale_memory("1g")
    assert s["NEO4J_HEAP"] == "512m"  # floor
    for cap in ("8g", "6g", "4g", "3g"):
        mem = pm.scale_memory(cap)
        heap, page = int(mem["NEO4J_HEAP"][:-1]), int(mem["NEO4J_PAGECACHE"][:-1])
        assert heap + page < pm.parse_cap_mib(cap)


def test_compose_env_never_carries_prod_password():
    base = {
        "PATH": "/bin",
        "HOME": "/h",
        "ARANGO_ROOT_PASSWORD": "PROD-SECRET",
        "NEO4J_PASSWORD": "x",
        "DOCKER_HOST": "unix:///d",
        "ANTHROPIC_API_KEY": "k",
    }
    env = pm.compose_env({"NEO4J_MEMORY_CAP": "4g"}, base)
    assert "ARANGO_ROOT_PASSWORD" not in env and "NEO4J_PASSWORD" not in env
    assert "PROD-SECRET" not in env.values() and "ANTHROPIC_API_KEY" not in env
    assert env["NEO4J_MEMORY_CAP"] == "4g" and env["DOCKER_HOST"]


def test_restart_argv_env_file_no_down_and_clean_env(monkeypatch):
    monkeypatch.setenv("ARANGO_ROOT_PASSWORD", "PROD-SECRET")
    seen = {}

    def fake_run(argv, env=None, **kw):
        seen.update(argv=argv, env=env)
        return types.SimpleNamespace(returncode=0, stderr="")

    pm.restart_neo4j(pm.scale_memory("4g"), run=fake_run, env_file=Path("/x/test.env"))
    argv = seen["argv"]
    assert argv[argv.index("--env-file") + 1] == "/x/test.env"
    assert argv[:4] == ["docker", "compose", "-p", "embeddington-neo4j"]
    assert "down" not in argv and "-v" not in argv and "--force-recreate" in argv
    assert "PROD-SECRET" not in seen["env"].values() and "ARANGO_ROOT_PASSWORD" not in seen["env"]
    assert "PROD-SECRET" not in " ".join(argv)
    assert seen["env"]["NEO4J_MEMORY_CAP"] == "4g"


def test_restart_failure_raises():
    def bad(argv, **kw):
        return types.SimpleNamespace(returncode=1, stderr="boom")

    with pytest.raises(RuntimeError):
        pm.restart_neo4j(pm.scale_memory("4g"), run=bad)


def test_wait_ready_needs_both_and_times_out():
    t = [0.0]

    def clock():
        return t[0]

    def sleep(s):
        t[0] += s

    http = iter([False, True, True, True])
    bolt = iter([False, False, True])
    waited = pm.wait_ready(
        30, http_ok=lambda: next(http), bolt_ok=lambda: next(bolt), sleep=sleep, clock=clock
    )
    assert waited >= 4
    with pytest.raises(TimeoutError):
        pm.wait_ready(5, http_ok=lambda: True, bolt_ok=lambda: False, sleep=sleep, clock=clock)


def test_classify_and_stats_grouping():
    assert pm.classify_container("neo4j", "embeddington-neo4j") == "neo4j"
    assert pm.classify_container("arangodb", "embeddington-battery") == "battery"
    assert pm.classify_container("qdrant", "embeddington-battery") == "battery"
    assert pm.classify_container("embed", "embeddington-battery") == "embed"
    assert pm.classify_container("qdrant", "prod") is None
    groups = {"n": "neo4j", "a": "battery", "q": "battery", "e": "embed"}
    out = "n|1GiB / 8GiB\na|512MiB / 4GiB\nq|256MiB / 1GiB\ne|2GiB / 3GiB\nprod|9GiB / 10GiB\n"
    got = pm.parse_stats_lines(out, groups)
    assert got == {"neo4j": 1024.0, "battery": 768.0, "embed": 2048.0}


def test_summarize_memory_peak():
    s = pm.summarize_memory([(0, {"neo4j": 100.0}), (1, {"neo4j": 300.0}), (2, {"neo4j": 200.0})])
    assert s["neo4j"]["peak_mib"] == 300.0 and s["neo4j"]["mean_mib"] == 200.0


def test_parse_df_volume_size():
    out = (
        "VOLUME NAME   LINKS   SIZE\nembeddington-neo4j_neo4j_data   1   12.3GB\nother   0   1kB\n"
    )
    assert pm.parse_df_volume_size(out, "embeddington-neo4j_neo4j_data") == "12.3GB"
    assert pm.parse_df_volume_size(out, "missing") is None


def test_summarize_timings_cold_and_warm():
    plan = [
        {"key": "a", "tool": "enrich"},
        {"key": "b", "tool": "enrich"},
        {"key": "c", "tool": "find"},
    ]
    res = {
        "a": {"ok": 1, "ms": [100, 10, 20]},
        "b": {"ok": 1, "ms": [50, 30]},
        "c": {"error": "x", "ms": [5]},
    }
    s = pm.summarize_timings(plan, res)
    assert s["enrich"]["first_call_ms"] == 100 and s["enrich"]["n_repeat"] == 4
    assert s["enrich"]["repeat_p50_ms"] == 25
    assert s["find"]["first_call_ms"] is None


def test_timing_runner_adds_reps_and_strips_ms():
    calls = []

    def base(store, plan):
        calls.append(plan)
        return {c["key"]: {"ok": "r", "ms": [1.0] * c["reps"]} for c in plan}

    rec = {}
    out = pm.make_timing_runner(base, 5, rec)("neo4j", [{"key": "k", "tool": "t", "args": {}}])
    assert calls[0][0]["reps"] == 6
    assert out == {"k": {"ok": "r"}}
    assert len(rec["neo4j"]["results"]["k"]["ms"]) == 6


def test_worker_records_ms_and_keeps_first_result(monkeypatch):
    import asyncio
    import sys

    from tests.neo4j_eval import parity_sweep as ps

    n = {"i": 0}

    async def tool(**kw):
        n["i"] += 1
        return n["i"]

    async def check():
        pass

    fake = types.SimpleNamespace(_isolation_sanity_check=check, enrich=tool)
    monkeypatch.setitem(sys.modules, "server", fake)
    out = asyncio.run(ps._worker_async([{"key": "k", "tool": "enrich", "args": {}, "reps": 3}]))
    assert out["k"]["ok"] == 1 and len(out["k"]["ms"]) == 3 and n["i"] == 3


def _prof(verdict="PASS", mem=None, p95=12.0):
    return {
        "verdict": verdict,
        "memory": {"neo4j": {"peak_mib": 900.0}} if mem is None else mem,
        "latency": {"neo4j": {"enrich": {"first_call_ms": 40.0, "repeat_p95_ms": p95}}},
    }


def _cap(profile, oom=False, groups=None, calls=None):
    calls = calls if calls is not None else []
    return pm.run_cap(
        "4g",
        restart=lambda mem: calls.append(("restart", mem["NEO4J_MEMORY_CAP"])),
        wait=lambda: calls.append("wait"),
        discover=lambda: calls.append("discover") or (groups or {"c": "neo4j"}),
        profile=lambda g: profile,
        oom=lambda: oom,
    )


def test_run_cap_pass_and_labels_cold_after_restart():
    calls = []
    rec = _cap(_prof(), calls=calls)
    assert rec["passed"] and rec["cold_after_restart_ms"] == 40.0
    assert rec["max_repeat_p95_ms"] == 12.0 and rec["neo4j_peak_mib"] == 900.0
    assert calls.index("discover") > calls.index("wait")  # rediscovered after recreate


def test_run_cap_oom_fails_even_when_sweep_passed():
    rec = _cap(_prof("PASS"), oom=True)
    assert rec["verdict"] == "PASS" and rec["oom_killed"] and not rec["passed"]


def test_run_cap_failing_verdict_fails():
    assert not _cap(_prof("FAIL"))["passed"]


def test_run_cap_no_neo4j_samples_is_failure_not_pass():
    rec = _cap(_prof(mem={}))
    assert not rec["passed"] and rec["memory_missing"] and rec["neo4j_peak_mib"] is None


def test_run_cap_requires_neo4j_container_in_groups():
    with pytest.raises(RuntimeError):
        _cap(_prof(), groups={"x": "battery"})


def test_require_groups():
    pm.require_groups({"a": "neo4j"})
    with pytest.raises(RuntimeError):
        pm.require_groups({"a": "battery"})


def test_sample_cadence_measured():
    rows = [(0.0, {}), (1.5, {}), (3.0, {}), (4.5, {})]
    assert pm.sample_cadence(rows) == pytest.approx(1.5)
    assert pm.sample_cadence(rows[:1]) is None


def test_restore_failure_is_recorded_not_lost():
    out = pm.guarded_restore(lambda: (_ for _ in ()).throw(RuntimeError("compose died")))
    assert "compose died" in out and "lower cap" in out
    assert pm.guarded_restore(lambda: None) is None


def test_step_down_and_restore_error_in_report():
    res, err = pm.run_step_down(
        ["8g", "6g"],
        lambda cap: {"passed": cap == "8g"},
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert [r["cap"] for r in res] == ["8g", "6g"] and "boom" in err


def test_restart_targets_neo4j_service_only():
    argv = pm.neo4j_up_argv(Path("/x/test.env"))
    assert argv[-1] == "neo4j" and argv[-2] == "--force-recreate"
    assert argv.count("neo4j") == 1 and "arangodb" not in argv and "qdrant" not in argv
