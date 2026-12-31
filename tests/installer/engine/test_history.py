"""Tests for the run history and its recording at the end of install and update runs."""

import io
import json
import stat
from datetime import datetime, timedelta, timezone

import pytest
from rich.console import Console

from installer import cli, errors
from installer.engine import history
from tests.installer.test_cli import ALL_GOOD, FRESH, Recorder, make_deps

T0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)


def _rec(state_dir, n=0, **kw):
    fields = {
        "flow": "update",
        "ok": True,
        "code": None,
        "started": T0 + timedelta(minutes=n),
        "finished": T0 + timedelta(minutes=n, seconds=42),
        "actor": "you",
        "points": None,
        "entities": None,
    }
    history.record(state_dir, **{**fields, **kw})


def _console():
    return Console(file=io.StringIO(), force_terminal=False, width=100)


def test_record_and_read_newest_first(tmp_path):
    _rec(tmp_path, 0, flow="install", points=10, entities=3)
    _rec(tmp_path, 1, ok=False, code="EMB-30")
    runs = history.read(tmp_path)
    assert [r["flow"] for r in runs] == ["update", "install"]
    assert runs[0] == {
        "at": (T0 + timedelta(minutes=1, seconds=42)).isoformat(timespec="seconds"),
        "flow": "update",
        "ok": False,
        "code": "EMB-30",
        "seconds": 42.0,
        "actor": "you",
        "points": None,
        "entities": None,
        "waiting": False,
        "stopped": False,
        "warnings": [],
    }
    assert runs[1]["points"] == 10 and runs[1]["entities"] == 3
    assert len(history.read(tmp_path, limit=1)) == 1


def test_keeps_last_200(tmp_path):
    for i in range(205):
        _rec(tmp_path, i)
    lines = (tmp_path / history.NAME).read_text().splitlines()
    assert history.KEEP == 200 and len(lines) == 200
    assert history.read(tmp_path, limit=500)[0]["at"].startswith("2026-12-12T13:24")


def test_history_file_is_private(tmp_path):
    _rec(tmp_path)
    assert stat.S_IMODE((tmp_path / history.NAME).stat().st_mode) == 0o600


def test_unreadable_file_reads_empty(tmp_path):
    assert history.read(tmp_path) == []
    (tmp_path / history.NAME).write_bytes(b"\xff\xfe not json\n")
    assert history.read(tmp_path) == []
    (tmp_path / history.NAME).write_text('{"flow": "x"}\nnot json\n')
    assert history.read(tmp_path) == [{"flow": "x"}]


def test_recording_failure_is_swallowed_with_one_stderr_line(tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("")
    _rec(blocker / "state")
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1


def test_failed_update_is_recorded_with_code(tmp_path):
    deps = make_deps(Recorder(state=ALL_GOOD))

    def boom(_c):
        raise errors.SetupError("EMB-31", "pull failed", "fix it")

    deps["git_pull"] = boom
    assert cli.main(["--update"], console=_console(), deps=deps, input_fn=lambda: "") == 1
    [run] = history.read(tmp_path)
    assert (run["flow"], run["ok"], run["code"]) == ("update", False, "EMB-31")
    assert run["points"] is None and run["entities"] is None


def test_successful_install_records_counts(tmp_path):
    deps = make_deps(Recorder(state=FRESH))
    deps["proof_of_life"] = lambda _c: (193394, 310512)
    assert cli.main([], console=_console(), deps=deps, input_fn=lambda: "") == 0
    [run] = history.read(tmp_path)
    assert (run["flow"], run["ok"], run["code"]) == ("install", True, None)
    assert (run["points"], run["entities"]) == (193394, 310512)


def test_one_entry_per_run_and_output_unchanged(tmp_path):
    out = _console()
    deps = make_deps(Recorder(state=ALL_GOOD))
    assert cli.main(["--update"], console=out, deps=deps, input_fn=lambda: "") == 0
    assert len(history.read(tmp_path)) == 1
    assert "history" not in out.file.getvalue().lower()


@pytest.mark.parametrize(
    ("argv", "choice", "flow"),
    [(["--repair", "--yes"], "", "install"), ([], "r", "install"), ([], "u", "update")],
    ids=["--repair", "repair in the menu", "update in the menu"],
)
def test_the_flag_and_the_menu_record_one_line_each(tmp_path, argv, choice, flow):
    deps = make_deps(Recorder(state=ALL_GOOD))
    assert cli.main(argv, console=_console(), deps=deps, input_fn=lambda: choice) == 0
    lines = (tmp_path / history.NAME).read_text().splitlines()
    assert [json.loads(line)["flow"] for line in lines] == [flow]


def test_history_json_twin_matches_file(tmp_path):
    _rec(tmp_path, 0)
    assert json.loads(json.dumps({"runs": history.read(tmp_path)}))["runs"][0]["flow"] == "update"


def _failed_release_import(code="EMB-48"):
    card = errors.SetupError(code, "release failed", "retry")
    doc = {"outcomes": [{"outcome": "failed", "card": card, "release": "brazil"}], "proposals": []}
    return {"mode": "releases", "applied": 0, "cursor": None, "releases": doc}


def test_failed_release_run_records_the_releases_code(tmp_path):
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["propose"] = lambda kind, params, why: None
    deps["run_import"] = lambda *a, **k: _failed_release_import("EMB-46")
    assert cli.main(["--update"], console=_console(), deps=deps, input_fn=lambda: "") == 1
    [run] = history.read(tmp_path)
    assert run["ok"] is False and run["code"] == "EMB-46"


def test_failed_release_without_a_card_code_still_has_a_code(tmp_path):
    deps = make_deps(Recorder(state=ALL_GOOD))
    doc = {"outcomes": [{"outcome": "failed", "card": None, "release": "brazil"}], "proposals": []}
    deps["run_import"] = lambda *a, **k: {"mode": "releases", "applied": 0, "releases": doc}
    assert cli.main(["--update"], console=_console(), deps=deps, input_fn=lambda: "") == 1
    [run] = history.read(tmp_path)
    assert run["ok"] is False and run["code"] is not None and run["code"] in errors.CODES


def test_run_with_a_waiting_step_is_marked_waiting(tmp_path):
    deps = make_deps(Recorder(state=FRESH))
    deps["propose"] = lambda kind, params, why: f"id-{kind}"
    seen = []
    cli.main(
        ["--yes"], console=_console(), deps=deps, input_fn=lambda: "",
        on_step=lambda s, st, d=None: seen.append(st),
    )  # fmt: skip
    assert "waiting" in seen  # the caller's callback still hears every step
    [run] = history.read(tmp_path)
    assert run["waiting"] is True


def test_plain_ok_run_is_not_waiting(tmp_path):
    deps = make_deps(Recorder(state=ALL_GOOD))
    deps["cron_present"] = lambda: True  # the nightly update is there: nothing to propose
    seen = []
    assert cli.main(
        ["--update"], console=_console(), deps=deps, input_fn=lambda: "",
        on_step=lambda s, st, d=None: seen.append(st),
    ) == 0  # fmt: skip
    assert "waiting" not in seen
    [run] = history.read(tmp_path)
    assert run["ok"] is True and run["waiting"] is False


def test_recording_trouble_never_changes_the_outcome(tmp_path, monkeypatch, capsys):
    from installer.engine import levels

    def boom(*a, **k):
        raise RuntimeError("no")

    monkeypatch.setattr(levels, "actor", boom)
    deps = make_deps(Recorder(state=ALL_GOOD))
    assert cli.main(["--update"], console=_console(), deps=deps, input_fn=lambda: "") == 0
    assert len(capsys.readouterr().err.strip().splitlines()) == 1
    deps = make_deps(Recorder(state=ALL_GOOD))

    def stop(_c):
        raise errors.SetupError("EMB-31", "pull failed", "fix it")

    deps["git_pull"] = stop
    assert cli.main(["--update"], console=_console(), deps=deps, input_fn=lambda: "") == 1
