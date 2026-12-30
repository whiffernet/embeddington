"""The flow runner: a child process with no stdin, its stderr and progress streamed back."""

import asyncio
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from installer.tui import flows
from installer.tui.flows import FlowResult, FlowRunner

FAKE = Path(__file__).with_name("fake_flow.py")


def _runner(tmp_path):
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home")}
    return FlowRunner([sys.executable, str(FAKE)], env, tmp_path / "state")


def _run(coro, timeout=20):
    return asyncio.run(asyncio.wait_for(coro, timeout))


def _gone(pid, within=3.0):
    """True once ``pid`` no longer exists (an unreaped zombie still counts as present)."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_flow_streams_lines_and_steps_and_parses_doc(tmp_path):
    lines, steps = [], []
    runner = _runner(tmp_path)
    result = _run(runner.run(["ok", "3"], on_line=lines.append, on_step=steps.append))
    assert lines == ["Checking this computer", "[bold]x[/] [link=y]z", "Done"]
    assert [(s["step"], s["state"]) for s in steps] == [
        ("check", "start"),
        ("check", "done"),
        ("docker", "start"),
    ]
    assert result.exit_code == 3
    progress = Path(result.doc.pop("progress"))
    assert result == FlowResult(3, {"schema": 1, "kind": "fake"})
    # The progress file was this run's own, under the state folder, and is cleaned up.
    assert progress.parent == tmp_path / "state" / "progress"
    assert progress.suffix == ".jsonl"
    assert not progress.exists()


def test_flow_doc_is_none_when_stdout_is_not_json(tmp_path):
    result = _run(_runner(tmp_path).run(["garbage"], on_line=lambda _l: None, on_step=print))
    assert result == FlowResult(0, None)


def test_flow_child_has_no_stdin(tmp_path):
    # Give this process a stdin with something in it, so a child that inherited it would
    # read it: the child must get /dev/null instead.
    read_end, write_end = os.pipe()
    os.write(write_end, b"CANARY typed answer\n")
    os.close(write_end)
    saved = os.dup(0)
    os.dup2(read_end, 0)
    try:
        lines = []
        result = _run(_runner(tmp_path).run(["stdin"], on_line=lines.append, on_step=print))
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(read_end)
    assert result == FlowResult(0, {"schema": 1, "kind": "fake", "stdin": "empty"}), lines


def test_the_child_knows_that_a_person_started_it(tmp_path):
    runner = _runner(tmp_path)
    runner.env["PYTHONPATH"] = str(Path(__file__).resolve().parents[3])
    result = _run(runner.run(["who"], on_line=print, on_step=print))
    assert result.doc["who"] == "you"


def test_default_command_runs_the_embeddington_entry_point(tmp_path):
    runner = FlowRunner(env={}, state_dir=tmp_path)
    assert runner.command == [
        sys.executable,
        "-P",
        "-c",
        "from installer.command import main; raise SystemExit(main())",
    ]


def test_stop_terminates_child(tmp_path):
    runner = _runner(tmp_path)
    pids = {}

    async def scenario():
        ready = asyncio.Event()

        def on_line(line):
            name, _, pid = line.partition(" ")
            pids[name] = int(pid)
            if name == "grandchild":
                ready.set()

        task = asyncio.create_task(runner.run(["sleep"], on_line=on_line, on_step=print))
        await asyncio.wait_for(ready.wait(), 10)
        started = time.monotonic()
        await runner.stop()
        elapsed = time.monotonic() - started
        return elapsed, await asyncio.wait_for(task, 5)

    elapsed, result = _run(scenario())
    assert elapsed < 6
    assert result.exit_code != 0 and result.doc is None
    assert _gone(pids["child"])
    assert _gone(pids["grandchild"])  # the whole process group, so no orphan is left


def test_stop_kills_a_child_that_ignores_sigterm(tmp_path, monkeypatch):
    monkeypatch.setattr(flows, "STOP_GRACE", 0.5)
    runner = _runner(tmp_path)
    pids = {}

    async def scenario():
        ready = asyncio.Event()

        def on_line(line):
            pids["child"] = int(line.split()[1])
            ready.set()

        task = asyncio.create_task(runner.run(["stubborn"], on_line=on_line, on_step=print))
        await asyncio.wait_for(ready.wait(), 10)
        started = time.monotonic()
        await runner.stop()
        return time.monotonic() - started, await asyncio.wait_for(task, 5)

    elapsed, result = _run(scenario())
    assert elapsed < 3
    assert result.exit_code == -9
    assert _gone(pids["child"])


def test_stop_without_a_run_is_a_no_op(tmp_path):
    _run(_runner(tmp_path).stop())


def _kill(pid):
    """Make sure a test's grandchild never outlives the test."""
    for kill in (os.killpg, os.kill):
        try:
            kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def test_run_ends_when_the_child_exits_though_a_grandchild_holds_its_pipes(tmp_path, monkeypatch):
    monkeypatch.setattr(flows, "DRAIN_SECONDS", 0.5)
    pids = {}

    def on_line(line):
        name, _, pid = line.partition(" ")
        pids[name] = int(pid)

    started = time.monotonic()
    try:
        result = _run(_runner(tmp_path).run(["orphan"], on_line=on_line, on_step=print))
        elapsed = time.monotonic() - started
    finally:
        if "grandchild" in pids:
            _kill(pids["grandchild"])
    # The grandchild sleeps 6 s holding stderr open; the run must not wait for it.
    assert elapsed < 3, elapsed
    assert result == FlowResult(0, {"schema": 1, "kind": "fake", "orphan": True})
    assert _gone(pids["grandchild"])


def test_stop_returns_when_the_child_dies_though_another_session_holds_its_pipes(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(flows, "DRAIN_SECONDS", 0.5)
    runner = _runner(tmp_path)
    pids = {}

    async def scenario():
        ready = asyncio.Event()

        def on_line(line):
            name, _, pid = line.partition(" ")
            pids[name] = int(pid)
            if name == "child":
                ready.set()

        task = asyncio.create_task(runner.run(["detached"], on_line=on_line, on_step=print))
        await asyncio.wait_for(ready.wait(), 10)
        started = time.monotonic()
        await runner.stop()
        elapsed = time.monotonic() - started
        return elapsed, await asyncio.wait_for(task, 5)

    try:
        elapsed, result = _run(scenario())
    finally:
        if "grandchild" in pids:
            _kill(pids["grandchild"])
    assert elapsed < 2, elapsed  # not the full STOP_GRACE: the child died on SIGTERM
    assert result.exit_code == -signal.SIGTERM
    assert _gone(pids["child"]) and _gone(pids["grandchild"])


def test_a_failing_line_callback_does_not_stop_the_drain(tmp_path):
    seen = []

    def on_line(line):
        seen.append(line)
        if len(seen) == 1:
            raise RuntimeError("a screen bug")

    with pytest.raises(RuntimeError, match="a screen bug"):
        _run(_runner(tmp_path).run(["ok", "0"], on_line=on_line, on_step=lambda _e: None))
    # Every line was still read and handed on, and the run ended with the child.
    assert seen == ["Checking this computer", "[bold]x[/] [link=y]z", "Done"]
    assert list((tmp_path / "state" / "progress").iterdir()) == []
