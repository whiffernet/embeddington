"""The `embeddington` command: subcommand routing, JSON hygiene, update/start flows."""

import io
import json
import os
import select
import signal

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


class _FakeApp:
    """Stands in for EmbeddingtonApp: records how it was built and that it ran."""

    built = []

    def __init__(self, bridge, flows, *, start):
        self.bridge, self.flows, self.start = bridge, flows, start
        self.ran = False
        self.return_code = None
        _FakeApp.built.append(self)

    def run(self):
        self.ran = True


class _FakeBridge:
    def __init__(self, ctx, *, installed=False):
        self.ctx, self._installed = ctx, installed

    def installed(self):
        return self._installed


def _patch_front_end(monkeypatch, choice, *, installed=False, plain_seen=None):
    """Patch the chooser, the app, the bridge, the runner and the production context.

    Nothing real is built: no production context (it would read the real state dir), no
    app, no child process.
    """
    from installer import tui
    from installer.engine.context import EngineContext
    from installer.tui import app as app_module
    from installer.tui import bridge as bridge_module
    from installer.tui import flows as flows_module

    def chooser(**kw):
        if plain_seen is not None:
            plain_seen.append(kw["plain_flag"])
        return choice

    _FakeApp.built = []
    monkeypatch.setattr(tui, "choose_front_end", chooser)
    monkeypatch.setattr(app_module, "EmbeddingtonApp", _FakeApp)
    monkeypatch.setattr(
        bridge_module, "Bridge", lambda ctx, **kw: _FakeBridge(ctx, installed=installed)
    )
    monkeypatch.setattr(flows_module, "FlowRunner", lambda *a, **kw: "runner")
    monkeypatch.setattr(EngineContext, "production", classmethod(lambda cls, *a, **kw: "ctx"))


@pytest.mark.parametrize(
    "choice, installed, wizard, status, start",
    [
        ("tui", False, False, False, "install"),
        ("tui", True, False, False, "control"),
        ("plain", True, True, False, None),
        ("status", True, False, True, None),
    ],
)
def test_bare_command_routes_by_front_end(monkeypatch, choice, installed, wizard, status, start):
    """tui opens the app (control center once installed), plain the wizard, status the report."""
    _patch_front_end(monkeypatch, choice, installed=installed)
    calls = {"wizard": [], "status": 0}
    monkeypatch.setattr(cli, "main", lambda argv, **kw: calls["wizard"].append(argv) or 0)
    monkeypatch.setattr(
        command.status,
        "render_status",
        lambda *a, **k: calls.__setitem__("status", calls["status"] + 1),
    )
    out = console()
    assert command.main([], console=out, deps=make_deps(Recorder(state=ALL_GOOD))) == 0
    assert bool(calls["wizard"]) is wizard
    assert (calls["status"] == 1) is status
    if wizard:
        assert calls["wizard"] == [[]]
    if start is None:
        assert _FakeApp.built == []
    else:
        (app,) = _FakeApp.built
        assert app.ran and app.start == start and app.flows == "runner"
        assert app.bridge.ctx == "ctx"


def test_install_without_flags_opens_install_flow(monkeypatch):
    """`install` with no plan or answers flags opens the app on the install flow, even when
    the clone is already installed."""
    _patch_front_end(monkeypatch, "tui", installed=True)
    monkeypatch.setattr(cli, "main", lambda *a, **k: pytest.fail("the wizard must not open"))
    assert run(["install"], Recorder(state=ALL_GOOD)) == 0
    (app,) = _FakeApp.built
    assert app.ran and app.start == "install"


def _app_that_ends(monkeypatch, result, code):
    """The app ends at once with ``result``; returns what `cli.main` is then asked, in order."""
    _patch_front_end(monkeypatch, "tui", installed=True)

    def ends(self):
        self.return_code = code
        return result

    asked = []
    monkeypatch.setattr(_FakeApp, "run", ends)
    monkeypatch.setattr(cli, "main", lambda argv, **how: asked.append((argv, how)) or 7)
    return asked


@pytest.mark.parametrize("argv", [[], ["install"]])
def test_an_uninstall_chosen_in_the_app_is_the_commands_own(monkeypatch, argv):
    asked = _app_that_ends(monkeypatch, "uninstall", 0)
    out, deps, answer = console(), make_deps(Recorder(state=ALL_GOOD)), lambda: "mine"
    assert command.main(argv, console=out, deps=deps, input_fn=answer) == 7
    assert asked[0][1].pop("input_fn")() == "mine"
    # No --yes and no --really-delete-data: a consent given in the app counts for nothing.
    assert asked == [(["--uninstall"], {"console": out, "deps": deps})]
    asked.clear()
    assert command.main(["uninstall"], console=out, deps=deps, input_fn=answer) == 7
    assert asked == [(["--uninstall"], {"console": out, "deps": deps, "input_fn": answer})]


@pytest.mark.parametrize(
    "result, code, exits",
    [(None, 0, 0), (None, None, 0), (None, 143, 143), ("uninstall", 129, 129), ("other", 0, 0)],
    ids=["quit", "no code", "killed", "the terminal was closed", "another answer"],
)
def test_any_other_end_of_the_app_uninstalls_nothing(monkeypatch, result, code, exits):
    asked = _app_that_ends(monkeypatch, result, code)
    assert run([], Recorder(state=ALL_GOOD)) == exits
    assert asked == []


def test_the_questions_dont_inherit_the_apps_answer_to_ctrl_z(monkeypatch):
    """Textual leaves its handlers in place; a resumed question would start the screen again."""
    _patch_front_end(monkeypatch, "tui", installed=True)
    stops = (signal.SIGTSTP, signal.SIGCONT)
    before = [signal.getsignal(s) for s in stops]
    seen = []

    def ends(self):
        for s in stops:
            signal.signal(s, lambda *_: None)
        return "uninstall"

    monkeypatch.setattr(_FakeApp, "run", ends)
    monkeypatch.setattr(
        cli, "main", lambda *_a, **_k: seen.extend(signal.getsignal(s) for s in stops) or 0
    )
    try:
        assert run([], Recorder(state=ALL_GOOD)) == 0
        assert seen == before
    finally:
        for s, handler in zip(stops, before, strict=True):
            signal.signal(s, handler)


@pytest.mark.parametrize("argv, left", [([], ""), (["uninstall"], "y\n")], ids=["app", "typed"])
def test_only_the_apps_uninstall_drops_what_came_before_its_first_question(monkeypatch, argv, left):
    _app_that_ends(monkeypatch, "uninstall", 0)
    ours, theirs = os.openpty()
    seen = []

    def type_ahead(text):
        os.write(ours, text)
        assert select.select([theirs], [], [], 5)[0]

    def answer():
        waiting = select.select([theirs], [], [], 0)[0]
        seen.append(os.read(theirs, 100).decode() if waiting else "")
        if len(seen) == 1:
            type_ahead(b"quick\n")
        return ""

    def main(_argv, input_fn, **_how):
        type_ahead(b"y\n")  # while it lists what there is
        input_fn()
        input_fn()
        return 0

    monkeypatch.setattr(cli, "main", main)
    try:
        with open(theirs, closefd=False) as terminal:
            monkeypatch.setattr("sys.stdin", terminal)
            deps = make_deps(Recorder(state=ALL_GOOD))
            assert command.main(argv, console=console(), deps=deps, input_fn=answer) == 0
    finally:
        os.close(ours)
        os.close(theirs)
    assert seen == [left, "quick\n"]


@pytest.mark.parametrize("kind", ["none", "no file", "a file"])
def test_the_apps_uninstall_asks_without_a_terminal_on_stdin_too(monkeypatch, tmp_path, kind):
    asked = _app_that_ends(monkeypatch, "uninstall", 0)
    (tmp_path / "answers").write_text("n\n")
    with open(tmp_path / "answers") as answers:
        stdin = {"none": None, "no file": io.StringIO("n\n")}.get(kind, answers)
        monkeypatch.setattr("sys.stdin", stdin)
        assert run([], Recorder(state=ALL_GOOD)) == 7
        assert asked[0][1]["input_fn"]() == ""
        assert stdin is None or stdin.read() == "n\n"


def test_install_in_plain_mode_is_todays_wizard(monkeypatch):
    _patch_front_end(monkeypatch, "plain")
    calls = []
    monkeypatch.setattr(cli, "main", lambda argv, **kw: calls.append(argv) or 0)
    assert run(["install"], Recorder(state=ALL_GOOD)) == 0
    assert calls == [[]] and _FakeApp.built == []


def test_install_yes_and_answers_never_open_the_app(monkeypatch):
    _patch_front_end(monkeypatch, "tui")
    calls = []
    monkeypatch.setattr(cli, "main", lambda argv, **kw: calls.append(argv) or 0)
    assert run(["install", "--yes"], Recorder(state=ALL_GOOD)) == 0
    assert calls == [["--yes"]] and _FakeApp.built == []


@pytest.mark.parametrize("argv", [["--plain"], ["install", "--plain"], ["--plain", "install"]])
def test_plain_flag_forces_wizard(monkeypatch, argv):
    """--plain goes to the chooser as its plain flag; the chooser's plain answer is the wizard."""
    seen = []
    _patch_front_end(monkeypatch, "plain", plain_seen=seen)
    calls = []
    monkeypatch.setattr(cli, "main", lambda a, **kw: calls.append(a) or 0)
    assert run(argv, Recorder(state=ALL_GOOD)) == 0
    assert seen == [True] and calls == [[]] and _FakeApp.built == []


@pytest.mark.parametrize("argv", [[], ["install"]])
def test_without_plain_the_chooser_is_told_so(monkeypatch, argv):
    seen = []
    _patch_front_end(monkeypatch, "tui", plain_seen=seen)
    assert run(argv, Recorder(state=ALL_GOOD)) == 0
    assert seen == [False]


def test_the_app_exit_code_is_the_command_exit_code(monkeypatch):
    _patch_front_end(monkeypatch, "tui")
    monkeypatch.setattr(_FakeApp, "run", lambda self: setattr(self, "return_code", 4))
    assert run([], Recorder(state=ALL_GOOD)) == 4


def test_bare_command_prints_status_without_a_tty(monkeypatch, capsys):
    from installer import tui

    monkeypatch.setattr(tui, "choose_front_end", lambda **kw: "status")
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
    assert set(doc) == {
        "schema",
        "install_path",
        "version",
        "stack",
        "updates",
        "claude",
        "fix",
        "notices",
        "run",
    }
    assert doc["run"] is None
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
    history.record(
        tmp_state(), flow="install", ok=False, code=None, started=now, finished=now,
        actor="you", points=None, entities=None, stopped=True,
    )  # fmt: skip
    assert run(["history"], Recorder(state=ALL_GOOD)) == 0
    out = capsys.readouterr().out
    assert "FAILED EMB-30" in out
    [stopped] = [line for line in out.splitlines() if "install" in line]
    assert "stopped" in stopped and "FAILED" not in stopped


def tmp_state():
    import os
    from pathlib import Path

    return Path(os.environ["EMBEDDINGTON_HOME"])


@pytest.mark.parametrize(
    "argv",
    [
        ["install", "--background"],
        ["install", "--background", "--yes"],
        ["install", "--background", "--json"],
        ["install", "--background", "--plan", "--json"],
        ["install", "--background", "--plan", "--answer", "updates=off"],
        ["start", "--background"],
    ],
)
def test_background_where_it_makes_no_sense_is_a_usage_error(argv):
    with pytest.raises(SystemExit) as caught:
        run(argv, Recorder(state=ALL_GOOD))
    assert caught.value.code == 2
