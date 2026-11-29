"""Tests for the Neo4j eval isolation and memory-safety guards."""

from __future__ import annotations

import subprocess

import pytest
from tests.neo4j_eval import safety
from tests.neo4j_eval.safety import (
    PreflightError,
    UnsafeEndpointError,
    assert_test_endpoint,
    mem_available_gb,
    preflight,
    watchdog,
)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:6333",
        "http://127.0.0.1:8529",
        "http://localhost:6334/x",
        "bolt://localhost:7687",
        "http://otherhost:19413",
        "http://localhost",
        "http://lan-host.local:19411",
    ],
)
def test_rejects_non_test_endpoints(url):
    with pytest.raises(UnsafeEndpointError):
        assert_test_endpoint(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:19411",
        "http://127.0.0.1:19412",
        "bolt://localhost:19414",
        "http://localhost:18100/embed",
    ],
)
def test_accepts_test_endpoints(url):
    assert assert_test_endpoint(url) is None


def test_mem_available_parses_meminfo(tmp_path):
    p = tmp_path / "meminfo"
    p.write_text("MemTotal: 127000000 kB\nMemAvailable: 20971520 kB\n")
    assert mem_available_gb(str(p)) == pytest.approx(20.0)


def test_mem_available_missing_field_raises(tmp_path):
    p = tmp_path / "meminfo"
    p.write_text("MemTotal: 1 kB\n")
    with pytest.raises(PreflightError):
        mem_available_gb(str(p))


def test_preflight_refuses_below_threshold(monkeypatch):
    monkeypatch.setattr(safety, "mem_available_gb", lambda *_: 15.9)
    with pytest.raises(PreflightError, match="16"):
        preflight(16.0)


def test_preflight_passes_at_threshold(monkeypatch):
    monkeypatch.setattr(safety, "mem_available_gb", lambda *_: 16.0)
    preflight(16.0)


def test_watchdog_stops_only_test_projects_and_exits_nonzero(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(safety, "mem_available_gb", lambda *_: 7.5)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(cmd) or None)
    with pytest.raises(SystemExit) as exc:
        watchdog(stop_below_gb=8.0, interval_s=0.0)
    assert exc.value.code != 0
    assert calls == [
        ["docker", "compose", "-p", "embeddington-neo4j", "stop"],
        ["docker", "compose", "-p", "embeddington-battery", "stop"],
    ]
    assert "7.5" in capsys.readouterr().out


def test_watchdog_keeps_polling_while_healthy(monkeypatch):
    readings = iter([20.0, 20.0, 5.0])
    monkeypatch.setattr(safety, "mem_available_gb", lambda *_: next(readings))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(safety.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit):
        watchdog(stop_below_gb=8.0, interval_s=0.0)
