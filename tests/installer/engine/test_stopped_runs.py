"""A run that is stopped leaves a trace: a history entry, a closed step, a calm last line.

Real processes and real signals: Ctrl-C (SIGINT), the app's Stop and `kill` (SIGTERM), and a
terminal that is closed (SIGHUP).
"""

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from installer.engine import history, progress

ROOT = Path(__file__).resolve().parents[3]
SIGNALS = [signal.SIGINT, signal.SIGTERM, signal.SIGHUP]


@pytest.fixture
def start(tmp_path):
    """Start a run and wait until it hangs in a step; every one still going is killed."""
    started = []

    def begin(flow, how="hang"):
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(tmp_path / "home"),
            "EMBEDDINGTON_HOME": str(tmp_path),
            "PYTHONPATH": str(ROOT),
            progress.ENV_VAR: str(tmp_path / "progress.jsonl"),
        }
        proc = subprocess.Popen(
            [sys.executable, "-m", "tests.installer.engine.stopped_run", flow, how],
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        started.append(proc)
        seen = []
        for line in proc.stderr:
            seen.append(line)
            if line == "ready\n":
                return proc
        pytest.fail("the run ended before its step: " + "".join(seen[-15:]))

    yield begin
    for proc in started:
        if proc.poll() is None:
            proc.kill()
        proc.communicate()


@pytest.mark.parametrize("flow", ["install", "update", "setup"])
@pytest.mark.parametrize("sig", SIGNALS, ids=lambda s: s.name)
def test_a_stopped_run_is_in_the_history(start, tmp_path, flow, sig):
    proc = start(flow)
    proc.send_signal(sig)
    _out, err = proc.communicate(timeout=10)
    [run] = history.read(tmp_path)
    kind = "install" if flow == "install" else "update"
    assert (run["flow"], run["ok"], run["code"], run["stopped"]) == (kind, False, None, True)
    assert proc.returncode == 128 + sig
    assert err.splitlines()[-1] == "Stopped. Run it again when you're ready."
    assert "Traceback" not in err


@pytest.mark.parametrize("flow", ["install", "update"])
def test_the_step_it_was_in_is_closed(start, tmp_path, flow):
    proc = start(flow, "json")
    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=10)
    events = progress.ProgressFile(tmp_path / "progress.jsonl").read()
    assert [(e["step"], e["state"], e["detail"]) for e in events[-2:]] == [
        ("stack", "start", None),
        ("stack", "failed", None),
    ]


def test_a_step_that_catches_every_error_does_not_catch_the_stop(start, tmp_path):
    proc = start("update", "swallow")
    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=10)
    assert proc.returncode == 128 + signal.SIGTERM
    assert history.read(tmp_path)[0]["stopped"] is True


def test_a_second_signal_does_not_cut_the_first_ones_work_short(start, tmp_path):
    """A closed terminal can bring a SIGHUP and a SIGTERM."""
    proc = start("update")
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGHUP, signal.SIGTERM):
        proc.send_signal(sig)
    proc.communicate(timeout=10)
    assert proc.returncode in (128 + signal.SIGHUP, 128 + signal.SIGTERM)
    assert len(history.read(tmp_path)) == 1


def test_a_run_under_nohup_outlives_its_terminal(start, tmp_path):
    proc = start("update", "nohup")
    proc.send_signal(signal.SIGHUP)
    proc.communicate(timeout=20)
    [run] = history.read(tmp_path)
    assert run["ok"] is True and not run.get("stopped") and proc.returncode == 0
