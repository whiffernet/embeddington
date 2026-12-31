"""The flow runner: a child process with no stdin, its stderr and progress streamed back."""

import asyncio
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from installer.tui import flows
from installer.tui.flows import FlowResult, FlowRunner
from tests.installer.tui.fake_flow import FLOOD_CHUNK, FLOOD_TURNS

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


# ---- one child at a time -----------------------------------------------------------------


def _ignore(_what):
    """A callback for a run whose lines and steps don't matter."""


async def _started(runner, mode, lines):
    """Start ``mode`` and return its task once its first line is there."""
    first = asyncio.Event()

    def on_line(line):
        lines.append(line)
        first.set()

    task = asyncio.create_task(runner.run(mode, on_line=on_line, on_step=_ignore))
    await asyncio.wait_for(first.wait(), 10)
    return task


def test_a_second_run_is_refused_and_the_first_goes_on_untouched(tmp_path, monkeypatch):
    runner = _runner(tmp_path)
    lines, others = [], []
    prepared, make = [], flows.ProgressFile
    monkeypatch.setattr(flows, "ProgressFile", lambda path: prepared.append(path) or make(path))

    async def scenario():
        first = await _started(runner, ["ok", "3"], lines)
        child = runner._proc
        with pytest.raises(RuntimeError, match="one run at a time"):
            await runner.run(["ok", "0"], on_line=others.append, on_step=others.append)
        assert runner._proc is child  # `stop` still reaches the first child
        assert len(prepared) == 1  # the refused run set nothing up
        return await first

    result = _run(scenario())
    assert result.exit_code == 3 and result.doc["kind"] == "fake"
    assert lines == ["Checking this computer", "[bold]x[/] [link=y]z", "Done"]
    assert others == []


def test_of_two_runs_asked_for_at_the_same_moment_one_is_refused(tmp_path):
    """The first has no child yet when the second asks: the claim comes before the start."""
    runner = _runner(tmp_path)

    async def scenario():
        runs = [runner.run(["silent"], on_line=_ignore, on_step=_ignore) for _ in range(2)]
        return await asyncio.gather(*runs, return_exceptions=True)

    first, second = _run(scenario())
    assert first == FlowResult(0, None)
    assert isinstance(second, RuntimeError)


def test_of_two_threads_that_ask_at_once_one_is_refused(tmp_path):
    runner = _runner(tmp_path)
    together = threading.Barrier(2, timeout=10)
    ends = []

    def ask():
        async def one():
            together.wait()
            return await runner.run(["ok", "0"], on_line=_ignore, on_step=_ignore)

        try:
            ends.append(_run(one()).exit_code)
        except RuntimeError as exc:
            ends.append(str(exc))

    threads = [threading.Thread(target=ask) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(ends) == 2 and ends.count(0) == 1, ends
    assert any("one run at a time" in str(end) for end in ends)


def test_the_next_run_starts_once_the_one_before_has_ended_however_it_ended(tmp_path):
    runner = _runner(tmp_path)
    command = runner.command

    def fine():
        return runner.run(["silent"], on_line=_ignore, on_step=_ignore)

    async def scenario():
        assert await fine() == FlowResult(0, None)
        runner.command = [str(tmp_path / "missing")]
        with pytest.raises(FileNotFoundError):
            await fine()
        runner.command = command
        assert await fine() == FlowResult(0, None)
        stopped = await _started(runner, ["sleep"], [])
        await runner.stop()
        assert (await stopped).exit_code == -signal.SIGTERM
        assert await fine() == FlowResult(0, None)

    _run(scenario())


def test_a_run_given_up_on_counts_until_its_child_has_gone(tmp_path, monkeypatch):
    monkeypatch.setattr(flows, "STOP_GRACE", 0.5)
    runner = _runner(tmp_path)

    async def scenario():
        lines = []
        given_up = await _started(runner, ["stubborn"], lines)  # SIGTERM alone doesn't end it
        given_up.cancel()
        with pytest.raises(asyncio.CancelledError):
            await given_up
        with pytest.raises(RuntimeError, match="one run at a time"):
            await runner.run(["silent"], on_line=_ignore, on_step=_ignore)
        while runner.running:  # until the SIGKILL that follows
            await asyncio.sleep(0.05)
        assert _gone(int(lines[0].split()[1]))
        return await runner.run(["silent"], on_line=_ignore, on_step=_ignore)

    assert _run(scenario()) == FlowResult(0, None)


# ---- a last line without a newline -------------------------------------------------------


def test_the_childs_last_line_needs_no_newline(tmp_path):
    lines = []
    result = _run(_runner(tmp_path).run(["unfinished", "1"], on_line=lines.append, on_step=_ignore))
    assert (result.exit_code, lines) == (1, ["whole", "no newline"])


def test_a_stopped_childs_last_line_needs_no_newline(tmp_path):
    runner, lines = _runner(tmp_path), []

    async def scenario():
        task = await _started(runner, ["unfinished", "sleep"], lines)
        await asyncio.sleep(0.2)  # the rest of its output is in the pipe by now
        assert lines == ["whole"]  # not handed on while more may come
        await runner.stop()
        return await task

    assert _run(scenario()).exit_code == -signal.SIGTERM
    assert lines == ["whole", "no newline"]


def test_a_child_that_writes_nothing_hands_on_no_line(tmp_path):
    lines = []
    _run(_runner(tmp_path).run(["silent"], on_line=lines.append, on_step=_ignore))
    assert lines == []


# ---- a lot of output -----------------------------------------------------------------------


def test_five_megabytes_on_both_pipes_at_once_end_and_keep_the_document(tmp_path):
    """Both pipes are emptied side by side; one after the other would leave the child stuck."""
    lines = []
    result = _run(_runner(tmp_path).run(["flood"], on_line=lines.append, on_step=_ignore))
    assert result.exit_code == 0
    assert result.doc is not None and len(result.doc["filler"]) == FLOOD_CHUNK * FLOOD_TURNS
    assert len(lines) == FLOOD_TURNS
    assert set(lines) == {"y" * (FLOOD_CHUNK - 1)}
