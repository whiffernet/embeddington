"""The `embeddington` command: subcommand routing, JSON hygiene, update/start flows."""

import io
import json

import pytest
from rich.console import Console

from installer import cli, command, errors
from installer.state import InstallState
from tests.installer.test_cli import ALL_GOOD, FRESH, Recorder, make_deps


@pytest.fixture(autouse=True)
def hermetic_env(tmp_path, monkeypatch):
    """status reads the state dir and PATH; point both at tmp_path, never the real ones."""
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))


def console():
    return Console(file=io.StringIO(), force_terminal=False, width=100)


def run(argv, rec, **kw):
    return command.main(argv, console=console(), deps=make_deps(rec), input_fn=lambda: "", **kw)


def test_bare_command_opens_wizard_on_a_tty(monkeypatch):
    calls = []
    monkeypatch.setattr(command, "_interactive", lambda: True)
    monkeypatch.setattr(cli, "main", lambda argv, **kw: calls.append(argv) or 0)
    assert run([], Recorder(state=ALL_GOOD)) == 0
    assert calls == [[]]


def test_bare_command_prints_status_without_a_tty(monkeypatch, capsys):
    monkeypatch.setattr(command, "_interactive", lambda: False)
    monkeypatch.setattr(cli, "main", lambda *a, **k: pytest.fail("wizard must not open"))
    out = console()
    rec = Recorder(state=ALL_GOOD)
    assert command.main([], console=out, deps=make_deps(rec)) == 0
    assert "Stack" in out.file.getvalue()
    assert capsys.readouterr().out == ""


def test_status_json_has_schema_1_and_all_keys(capsys):
    assert run(["status", "--json"], Recorder(state=ALL_GOOD)) == 0
    doc = json.loads(capsys.readouterr().out)  # the whole of stdout is one document
    assert doc["schema"] == 1
    assert set(doc) == {"schema", "install_path", "version", "stack", "updates", "claude", "fix"}
    desktop = doc["claude"]["desktop"]  # this machine's real answer: unsupported off macOS
    documented = ("unsupported", "not installed", "not wired", "wired, never connected")
    assert desktop in documented or desktop.startswith("connected ")


def test_check_json_mirrors_doctor_rows(capsys):
    rec = Recorder(state=InstallState(True, True, False, True, True, True))
    deps = make_deps(rec)
    _, rows, healthy = cli._doctor_rows(deps)
    code = command.main(["check", "--json"], console=console(), deps=deps)
    out = capsys.readouterr().out
    doc = json.loads(out)  # nothing but JSON: no banner, no markup
    assert code == 1 and healthy is False and doc["healthy"] is False
    assert [(r["name"], r["ok"]) for r in doc["rows"]] == [(n, bool(ok)) for n, ok, _ in rows]


def test_check_json_healthy_exits_0(capsys):
    assert run(["check", "--json"], Recorder(state=ALL_GOOD)) == 0
    assert json.loads(capsys.readouterr().out)["healthy"] is True


def test_check_without_json_is_the_human_doctor():
    out = console()
    assert command.main(["check"], console=out, deps=make_deps(Recorder(state=ALL_GOOD))) == 0
    assert "Doctor" in out.file.getvalue()


def _never_asked():
    pytest.fail("the flow read input it must not ask for")


MENU_PROMPT = "What'll it be?"


def test_update_on_installed_machine_runs_update_flow_without_menu(monkeypatch):
    """Interactive, so nothing forces --yes: the menu would read input, and this fails."""
    monkeypatch.setattr(command, "_stdin_is_terminal", lambda: True)
    rec = Recorder(state=ALL_GOOD)
    out = console()
    assert command.main(["update"], console=out, deps=make_deps(rec), input_fn=_never_asked) == 0
    assert MENU_PROMPT not in out.file.getvalue()
    assert "git_pull" in rec.order and "import" in rec.order and "record_update" in rec.order
    assert "write" in rec.shim_calls  # the update flow lays the shim down


def test_update_on_bare_machine_raises_emb34(monkeypatch):
    out = console()
    rec = Recorder(state=FRESH)
    assert command.main(["update"], console=out, deps=make_deps(rec)) == 1
    assert "EMB-34" in out.file.getvalue()
    assert rec.order == ["state"]  # nothing ran


def test_start_on_bare_machine_raises_emb34():
    out = console()
    assert command.main(["start"], console=out, deps=make_deps(Recorder(state=FRESH))) == 1
    assert "EMB-34" in out.file.getvalue()


def test_start_runs_docker_ladder_then_compose_then_waits():
    rec = Recorder(state=ALL_GOOD)
    assert run(["start"], rec) == 0
    assert rec.order == ["state", "docker", "compose", "wait", "state"]


def test_start_unattended_never_installs_a_runtime():
    rec = Recorder(state=ALL_GOOD)
    seen = []
    deps = make_deps(rec)
    deps["ensure_docker"] = lambda console, assume_yes, input_fn: seen.append(assume_yes)
    assert command.main(["start", "--yes"], console=console(), deps=deps) == 0
    # The ladder auto-declines every install offer when assume_yes is True
    # (docker_ladder: _consented -> declined; no binary -> EMB-20).
    assert seen == [True]


def test_start_exits_1_when_the_stack_is_not_up_afterwards():
    rec = Recorder(state=InstallState(True, True, False, True, True, True))
    out = console()
    assert command.main(["start"], console=out, deps=make_deps(rec)) == 1
    assert "didn't come up" in out.file.getvalue()


def test_start_surfaces_a_compose_failure_as_its_code():
    rec = Recorder(state=ALL_GOOD, fail_at="compose")
    out = console()
    assert command.main(["start"], console=out, deps=make_deps(rec)) == 1
    assert "EMB-31" in out.file.getvalue()


def test_emb34_is_registered():
    assert "EMB-34" in errors.CODES


# --- no terminal: update and start run unattended (#164 F10) --------------------------


@pytest.mark.parametrize("verb", ["update", "start"])
def test_without_a_terminal_update_and_start_run_as_yes(monkeypatch, verb):
    """Claude runs `embeddington start` with no TTY; a prompt there ends in EOFError."""
    seen = []
    monkeypatch.setattr(command, "_stdin_is_terminal", lambda: False)
    monkeypatch.setattr(cli, "main", lambda argv, **kw: seen.append(argv) or 0)
    out = console()
    assert command.main([verb], console=out, deps=make_deps(Recorder(state=ALL_GOOD))) == 0
    assert seen == [[f"--{verb}", "--yes"]]
    assert "unattended" in out.file.getvalue()


@pytest.mark.parametrize("verb", ["update", "start"])
def test_with_a_terminal_update_and_start_stay_interactive(monkeypatch, verb):
    seen = []
    monkeypatch.setattr(command, "_stdin_is_terminal", lambda: True)
    monkeypatch.setattr(cli, "main", lambda argv, **kw: seen.append(argv) or 0)
    out = console()
    assert command.main([verb], console=out, deps=make_deps(Recorder(state=ALL_GOOD))) == 0
    assert seen == [[f"--{verb}"]]
    assert "unattended" not in out.file.getvalue()


def test_start_without_a_terminal_reads_nothing_and_never_installs_a_runtime(monkeypatch):
    monkeypatch.setattr(command, "_stdin_is_terminal", lambda: False)
    rec = Recorder(state=ALL_GOOD)
    seen = []
    deps = make_deps(rec)
    deps["ensure_docker"] = lambda console, assume_yes, input_fn: seen.append(assume_yes)
    assert command.main(["start"], console=console(), deps=deps, input_fn=_never_asked) == 0
    assert seen == [True]


def test_update_without_a_terminal_reads_nothing_and_edits_no_profile(monkeypatch):
    monkeypatch.setattr(command, "_stdin_is_terminal", lambda: False)
    rec = Recorder(state=ALL_GOOD)
    assert (
        command.main(["update"], console=console(), deps=make_deps(rec), input_fn=_never_asked) == 0
    )
    assert ("offer", True) in rec.shim_calls  # the PATH offer ran unattended: no edit


# --- uninstall, and what the production deps are built with (#176) ----------------------


@pytest.mark.parametrize(
    ("argv", "forwarded"),
    [
        (["uninstall"], ["--uninstall"]),
        (["uninstall", "--yes"], ["--uninstall", "--yes"]),
        (
            ["uninstall", "--yes", "--really-delete-data"],
            ["--uninstall", "--yes", "--really-delete-data"],
        ),
        (["uninstall", "--really-delete-data"], ["--uninstall", "--really-delete-data"]),
    ],
)
def test_uninstall_forwards_flags(monkeypatch, argv, forwarded):
    seen = []
    monkeypatch.setattr(cli, "main", lambda args, **kw: seen.append(args) or 0)
    assert command.main(argv, console=console(), deps=make_deps(Recorder(state=ALL_GOOD))) == 0
    assert seen == [forwarded]


def test_uninstall_has_no_json_twin():
    with pytest.raises(SystemExit) as exc:
        command.main(["uninstall", "--json"], console=console())
    assert exc.value.code == 2


@pytest.mark.parametrize(("argv", "yes"), [(["status"], False), (["status", "--json"], False)])
def test_production_deps_get_an_args_object_the_queue_can_read(monkeypatch, argv, yes):
    """cli._engine_context reads ``args.yes``; ``None`` would fail on the first proposal."""
    seen = []

    def fake_production_deps(repo_root, args, run=None, note=None, **kw):
        seen.append(args)
        return make_deps(Recorder(state=ALL_GOOD))

    monkeypatch.setattr(cli, "_production_deps", fake_production_deps)
    command.main(argv, console=console())
    [args] = seen
    assert args is not None and args.yes is yes


def test_production_deps_carry_the_runs_unattended_flag(monkeypatch, capfd):
    seen = []

    def fake_production_deps(repo_root, args, run=None, note=None, **kw):
        seen.append(args)
        return make_deps(Recorder(state=ALL_GOOD))

    monkeypatch.setattr(cli, "_production_deps", fake_production_deps)
    monkeypatch.setattr(cli, "main", lambda *a, **k: 0)
    command.main(["update", "--yes", "--json"], console=console())
    assert [a.yes for a in seen] == [True]


def test_history_json_is_one_document(capsys, tmp_path):
    from datetime import datetime, timezone

    from installer.engine import history

    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    state = tmp_path / "state"
    for flow in ("install", "update"):
        history.record(
            state, flow=flow, ok=True, code=None, started=now, finished=now,
            actor="you", points=1, entities=2,
        )  # fmt: skip
    assert run(["history", "--json", "--limit", "1"], Recorder(state=ALL_GOOD)) == 0
    doc = json.loads(capsys.readouterr().out)  # the whole of stdout is one document
    assert doc["schema"] == 1 and doc["kind"] == "history"
    assert [r["flow"] for r in doc["runs"]] == ["update"]


def _metrics_doc(**over):
    doc = {
        "schema": 1, "kind": "metrics", "graph": None, "services": None, "volumes": None,
        "disk_free_bytes": None, "unavailable": {},
    }  # fmt: skip
    return {**doc, **over}


def test_metrics_json_is_one_document_and_exits_zero_when_unavailable(capsys, monkeypatch):
    from installer.engine import metrics

    card = {"code": "EMB-21", "summary": "down", "fix": "start it"}
    monkeypatch.setattr(
        metrics, "collect", lambda ctx: _metrics_doc(unavailable={"services": card})
    )
    assert run(["metrics", "--json"], Recorder(state=ALL_GOOD)) == 0
    doc = json.loads(capsys.readouterr().out)  # the whole of stdout is one document
    assert doc["kind"] == "metrics" and doc["unavailable"]["services"]["code"] == "EMB-21"


def test_metrics_table_names_the_unavailable_part(capsys, monkeypatch):
    from installer.engine import metrics

    monkeypatch.setattr(
        metrics,
        "collect",
        lambda ctx: _metrics_doc(
            services=[
                {
                    "name": "qdrant",
                    "state": "running",
                    "mem_used_bytes": 5_000_000,
                    "mem_limit_bytes": None,
                    "cpu_percent": 1.5,
                }
            ],  # fmt: skip
            volumes=[
                {"name": "consumer_x[bold]", "bytes": 2_000_000_000},
                {"name": "consumer_na", "bytes": None},
            ],  # fmt: skip
            disk_free_bytes=3_000_000_000,
            unavailable={"graph": {"code": "EMB-33", "summary": "no password", "fix": "fix it"}},
        ),
    )
    assert run(["metrics"], Recorder(state=ALL_GOOD)) == 0
    out = capsys.readouterr().out
    assert "qdrant" in out and "running" in out and "2.0 GB" in out and "consumer_x[bold]" in out
    assert "consumer_na" in out and "—" in out
    assert "graph: unavailable" in out and "EMB-33" in out


def test_history_table_says_when_empty_and_lists_runs(capsys):
    from datetime import datetime, timezone

    from installer.engine import history

    assert run(["history"], Recorder(state=ALL_GOOD)) == 0
    assert "No runs recorded." in capsys.readouterr().out
    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    history.record(
        tmp_state(), flow="update", ok=False, code="EMB-30", started=now, finished=now,
        actor="you", points=None, entities=None,
    )  # fmt: skip
    assert run(["history"], Recorder(state=ALL_GOOD)) == 0
    assert "EMB-30" in capsys.readouterr().out


def tmp_state():
    import os
    from pathlib import Path

    return Path(os.environ["EMBEDDINGTON_HOME"])
