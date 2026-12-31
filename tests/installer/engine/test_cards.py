"""Tests for error cards, the errors journal and the errors verb."""

import json

import pytest

from installer import cli, command, errors, stack
from installer.engine.cards import card, recent_cards, record
from installer.errors import Evidence, SetupError, anchor
from installer.runner import RunResult
from tests.installer.conftest import FakeRun
from tests.installer.test_cli import Recorder, make_deps


def _err(**kw):
    return SetupError("EMB-31", "The stack didn't start.", "Run embeddington start.", **kw)


def test_card_carries_code_summary_fix_and_evidence():
    err = _err(
        fix_command="embeddington start",
        evidence=Evidence("docker compose up -d --build", 1, "boom"),
    )
    assert card(err) == {
        "code": "EMB-31",
        "summary": "The stack didn't start.",
        "fix": "Run embeddington start.",
        "fix_command": "embeddington start",
        "repair": None,
        "evidence": {
            "command": "docker compose up -d --build",
            "exit_code": 1,
            "output_tail": "boom",
        },
        "anchor": anchor("EMB-31"),
    }


def test_card_without_evidence_has_none():
    c = card(_err())
    assert c["evidence"] is None and c["fix_command"] is None


def test_setup_error_keeps_its_positional_signature():
    err = SetupError("EMB-31", "friendly", "fix")
    assert (err.friendly, err.fix, err.evidence, err.fix_command) == ("friendly", "fix", None, None)


def test_record_keeps_last_200_and_never_raises(tmp_path):
    for i in range(205):
        record(tmp_path, _err(), flow=f"f{i}")
    lines = (tmp_path / "errors.jsonl").read_text().splitlines()
    assert len(lines) == 200
    assert json.loads(lines[-1])["flow"] == "f204"
    assert json.loads(lines[0])["flow"] == "f5"

    blocker = tmp_path / "file"
    blocker.write_text("x")
    record(blocker / "nested", _err(), flow="x")  # parent is a file: must not raise


def test_record_writes_only_inside_the_state_dir(tmp_path):
    state = tmp_path / "state"
    record(state, _err(), flow="install")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state"]
    assert [p.name for p in state.iterdir()] == ["errors.jsonl"]


def test_recent_cards_newest_first_skips_junk_and_honours_limit(tmp_path):
    record(tmp_path, _err(), flow="a", at="2026-12-05T01:00:00+00:00")
    with (tmp_path / "errors.jsonl").open("a") as fh:
        fh.write("not json\n")
    record(tmp_path, _err(), flow="b", at="2026-12-05T02:00:00+00:00")
    got = recent_cards(tmp_path)
    assert [c["flow"] for c in got] == ["b", "a"]
    assert got[0]["code"] == "EMB-31" and got[0]["at"] == "2026-12-05T02:00:00+00:00"
    assert len(recent_cards(tmp_path, limit=1)) == 1
    assert recent_cards(tmp_path / "missing") == []


def test_wizard_failure_is_journaled_as_a_card(tmp_path, capsys):
    rec = Recorder()
    deps = make_deps(rec)

    def boom(*_a, **_k):
        raise errors.SetupError("EMB-31", "compose died", "fix it")

    deps["detect_state"] = boom
    assert cli.main(["--update", "--yes"], deps=deps) == 1
    got = recent_cards(tmp_path)
    assert got[0]["code"] == "EMB-31" and got[0]["flow"] == "update"
    assert got[0]["summary"] == "compose died"


NO_CONTAINERS = RunResult(0, "", "")  # so none of another copy: asked before each start


def test_compose_failure_card_has_the_log_tail(tmp_path):
    (tmp_path / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARY-pw\n")  # compose_up reads it
    logs = "\n".join(f"line {i}" for i in range(60)) + "\n"
    said = [RunResult(17, "", ""), RunResult(0, "ps ok", ""), RunResult(0, logs, "")]
    run = FakeRun([NO_CONTAINERS, *said])
    with pytest.raises(SetupError) as exc:
        stack.compose_up(run, tmp_path)
    ev = exc.value.evidence
    assert ev.command == "docker compose up -d --build" and ev.exit_code == 17
    assert ev.output_tail.splitlines()[-1] == "line 59"
    assert len(ev.output_tail.splitlines()) == 40


def test_compose_evidence_is_redacted(tmp_path):
    (tmp_path / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARY-pw\n")
    leaky = RunResult(0, "arango --server.password CANARY-pw\n", "")
    run = FakeRun([NO_CONTAINERS, RunResult(1, "", ""), RunResult(0, "ps", ""), leaky])
    with pytest.raises(SetupError) as exc:
        stack.compose_up(run, tmp_path)
    assert "CANARY-pw" not in exc.value.evidence.output_tail


def test_errors_json_lists_recent_cards(tmp_path, capsys):
    record(tmp_path, _err(evidence=Evidence("c", 1, "t")), flow="install")
    assert command.main(["errors", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema"] == 1 and doc["kind"] == "errors"
    assert doc["errors"][0]["code"] == "EMB-31"
    assert doc["errors"][0]["evidence"]["output_tail"] == "t"


def test_errors_human_output_is_one_line_per_card_newest_first(tmp_path, capsys):
    record(tmp_path, _err(), flow="a", at="2026-12-05T01:00:00+00:00")
    newer = SetupError("EMB-34", "Nothing here.", "x")
    record(tmp_path, newer, flow="b", at="2026-12-05T02:00:00+00:00")
    assert command.main(["errors"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("EMB-34")
    assert "2026-12-05T02:00:00" in lines[0] and "Nothing here." in lines[0]
    assert lines[1].startswith("EMB-31")


def test_record_writes_a_private_journal_atomically(tmp_path):
    record(tmp_path, _err(), flow="install")
    journal = tmp_path / "errors.jsonl"
    assert journal.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["errors.jsonl"]  # no temp file left


def test_errors_human_line_without_a_time_says_unknown_time(tmp_path, capsys):
    entry = {"flow": "install", "card": card(_err())}  # an entry that lost its "at"
    (tmp_path / "errors.jsonl").write_text(json.dumps(entry) + "\n")
    assert command.main(["errors"]) == 0
    line = capsys.readouterr().out.strip()
    assert "unknown time" in line and "None" not in line
