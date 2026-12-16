"""The progress file: events appended as JSON lines, read back, never breaking a run."""

import json
import os
import stat
from datetime import datetime, timezone

from installer.engine import progress

NOW = lambda: datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)  # noqa: E731


def test_progress_file_round_trip(tmp_path):
    f = progress.ProgressFile(tmp_path / "p.jsonl")
    f.reset()
    f.emit("check", "start", now=NOW)
    f.emit("check", "done", now=NOW)
    f.emit("docker", "failed", "EMB-20", now=NOW)
    with open(f.path, "a") as fh:
        fh.write('{"step": "stack", "sta')  # a torn last line
    got = f.read()
    assert [(e["step"], e["state"], e["detail"]) for e in got] == [
        ("check", "start", None),
        ("check", "done", None),
        ("docker", "failed", "EMB-20"),
    ]
    assert got[0]["at"].startswith("2026-12-12T09:00")
    assert stat.S_IMODE(os.stat(f.path).st_mode) == 0o600


def test_reset_truncates_and_read_of_missing_file_is_empty(tmp_path):
    f = progress.ProgressFile(tmp_path / "sub" / "p.jsonl")
    assert f.read() == []
    f.reset()
    f.emit("check", "start", now=NOW)
    f.reset()
    assert f.read() == []


def test_from_env_without_the_variable_is_a_noop(tmp_path):
    cb = progress.from_env({}, now=NOW)
    cb("check", "start", None)  # does nothing, raises nothing


def test_from_env_writes_a_fresh_file(tmp_path):
    path = tmp_path / "p.jsonl"
    path.write_text("stale\n")
    cb = progress.from_env({progress.ENV_VAR: str(path)}, now=NOW)
    cb("check", "start", None)
    assert json.loads(path.read_text().splitlines()[0])["step"] == "check"
    assert len(path.read_text().splitlines()) == 1


def test_unwritable_file_degrades_with_one_stderr_line(tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    cb = progress.from_env({progress.ENV_VAR: str(blocker / "p.jsonl")}, now=NOW)
    cb("check", "start", None)
    cb("check", "done", None)
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1


def test_step_names_are_the_documented_frames():
    assert len(progress.INSTALL_STEPS) == 10
    assert progress.INSTALL_STEPS[0] == "check" and progress.INSTALL_STEPS[-1] == "receipt"
    assert progress.UPDATE_STEPS[-1] == "receipt"
    assert progress.STATES == ("start", "done", "skipped", "failed", "waiting")
