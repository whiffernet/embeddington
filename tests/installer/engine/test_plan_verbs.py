"""`python -m installer.engine plan --json` and the `embeddington install` verb."""

import json

import pytest

from installer import cli, command
from installer.engine import __main__ as engine_main
from installer.engine import plan, verbs
from installer.engine.context import EngineContext
from installer.errors import SetupError


@pytest.fixture
def no_runtimes(monkeypatch):
    """Plan mode with no container runtime found, whatever this machine has."""
    real = plan.build_install_plan
    monkeypatch.setattr(plan, "find_runtimes", lambda _ctx: [])
    return real


def test_engine_main_prints_exactly_one_plan_document(ctx_factory, capsys, no_runtimes):
    code = engine_main.main(["plan", "--json", "--launcher"], ctx=ctx_factory())
    assert code == 0
    out, err = capsys.readouterr()
    doc = json.loads(out)
    assert doc["kind"] == "install-plan" and doc["schema"] == 1
    assert any(x["id"] == "install_dir" for x in doc["questions"])
    assert err == ""


def test_engine_main_install_dir_flag_sets_the_candidate(
    ctx_factory, capsys, no_runtimes, tmp_path
):
    target = tmp_path / "chosen"
    engine_main.main(
        ["plan", "--json", "--launcher", "--install-dir", str(target)], ctx=ctx_factory()
    )
    doc = json.loads(capsys.readouterr().out)
    question = next(x for x in doc["questions"] if x["id"] == "install_dir")
    assert question["options"][0]["value"] == str(target)


def test_engine_main_requires_the_plan_verb(capsys):
    with pytest.raises(SystemExit) as exc:
        engine_main.main([])
    assert exc.value.code == 2


def test_install_plan_json_routes_to_the_plan(ctx_factory, capsys, monkeypatch, no_runtimes):
    ctx = ctx_factory()
    monkeypatch.setattr(EngineContext, "production", classmethod(lambda cls, *a, **k: ctx))
    monkeypatch.setattr(cli, "main", lambda *a, **k: pytest.fail("the wizard must not run"))
    assert command.main(["install", "--plan", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["kind"] == "install-plan"


def test_install_plan_human_text_stays_off_stdout_json_free(
    ctx_factory, capsys, monkeypatch, no_runtimes
):
    ctx = ctx_factory()
    assert verbs.install_verb(_args(plan=True, json=False), ctx) == 0
    assert "runtime" in ctx.console.file.getvalue()
    assert capsys.readouterr().out == ""


def _args(**kw):
    import argparse

    return argparse.Namespace(**{"plan": False, "json": False, "yes": False, **kw})


def test_install_with_no_flags_opens_the_wizard(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "main", lambda argv, **kw: calls.append(argv) or 0)
    assert command.main(["install"]) == 0
    assert calls == [[]]


def test_install_yes_runs_the_unattended_installer(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "main", lambda argv, **kw: calls.append(argv) or 0)
    assert command.main(["install", "--yes"]) == 0
    assert calls == [["--yes"]]


def test_install_json_without_plan_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as exc:
        command.main(["install", "--json"])
    assert exc.value.code == 2


def test_engine_main_install_dir_without_launcher_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as exc:
        engine_main.main(["plan", "--json", "--install-dir", "/tmp/x"])
    assert exc.value.code == 2


def test_engine_main_setup_error_is_one_json_error_document(
    ctx_factory, capsys, monkeypatch, tmp_path
):
    from installer.errors import SetupError

    def boom(*_a, **_k):
        raise SetupError("EMB-72", "Plan failed on purpose.", "Try again.")

    monkeypatch.setattr(plan, "build_install_plan", boom)
    ctx = ctx_factory()
    assert engine_main.main(["plan", "--json"], ctx=ctx) == 1
    out, _err = capsys.readouterr()
    doc = json.loads(out)
    assert doc["kind"] == "install-plan" and doc["error"]["code"] == "EMB-72"
    assert not ctx.state_dir().exists()  # plan mode writes nothing, an error included (M-1)


def test_engine_main_leaves_a_typed_tilde_to_the_engine(
    ctx_factory, capsys, no_runtimes, monkeypatch, tmp_path
):
    # The engine expands a leading ~ against its own home, never the process's.
    monkeypatch.setenv("HOME", str(tmp_path / "not-the-engines-home"))
    engine_main.main(
        ["plan", "--json", "--launcher", "--install-dir", "~/chosen"], ctx=ctx_factory()
    )
    doc = json.loads(capsys.readouterr().out)
    question = next(x for x in doc["questions"] if x["id"] == "install_dir")
    assert question["options"][0]["value"] == "~/chosen"
    assert "not-the-engines-home" not in json.dumps(question)


# --- plan mode writes nothing, failures included (M-1) ------------------------------------


def _planning_fails(monkeypatch, exc):
    def boom(*_a, **_k):
        raise exc

    monkeypatch.setattr(plan, "build_install_plan", boom)


FAILURES = [
    pytest.param(
        lambda: SetupError("EMB-72", "Plan failed on purpose.", "Try again."),
        "EMB-72",
        id="setup-error",
    ),
    pytest.param(lambda: RuntimeError("kaboom"), "EMB-99", id="unexpected"),
]


@pytest.mark.parametrize("make_exc, code", FAILURES)
def test_the_launcher_plan_records_no_error_journal(
    ctx_factory, capfd, monkeypatch, make_exc, code
):
    _planning_fails(monkeypatch, make_exc())
    ctx = ctx_factory()
    assert engine_main.main(["plan", "--json", "--launcher"], ctx=ctx) == 1
    doc = json.loads(capfd.readouterr().out)
    assert (doc["kind"], doc["error"]["code"]) == ("install-plan", code)  # the card stays
    assert not (ctx.state_dir() / "errors.jsonl").exists()
    assert not ctx.state_dir().exists()


@pytest.mark.parametrize("json_flag", [["--json"], []], ids=["json", "text"])
def test_install_plan_with_a_setup_error_records_no_error_journal(
    ctx_factory, capfd, monkeypatch, json_flag
):
    _planning_fails(monkeypatch, SetupError("EMB-72", "Plan failed on purpose.", "Try again."))
    ctx = ctx_factory()
    monkeypatch.setattr(EngineContext, "production", classmethod(lambda cls, *a, **k: ctx))
    assert command.main(["install", "--plan", *json_flag]) == 1
    out = capfd.readouterr().out
    if json_flag:
        assert json.loads(out)["error"]["code"] == "EMB-72"
    else:
        assert "EMB-72" in ctx.console.file.getvalue()
    assert not ctx.state_dir().exists()


def test_install_plan_json_with_an_unexpected_error_records_no_error_journal(
    ctx_factory, capfd, monkeypatch
):
    _planning_fails(monkeypatch, RuntimeError("kaboom"))
    ctx = ctx_factory()
    monkeypatch.setattr(EngineContext, "production", classmethod(lambda cls, *a, **k: ctx))
    assert command.main(["install", "--plan", "--json"]) == 1
    assert json.loads(capfd.readouterr().out)["error"]["code"] == "EMB-99"
    assert not ctx.state_dir().exists()


def test_other_verbs_still_record_their_error_cards(ctx_factory, monkeypatch):
    """Only plan mode is read-only: a failing verb that changes things keeps its card."""
    from installer.engine import cards

    ctx = ctx_factory()
    err = SetupError("EMB-72", "nope", "fix")
    assert verbs._fail(ctx, _args(json=False), err, "propose") == 1
    assert cards.recent_cards(ctx.state_dir())[0]["code"] == "EMB-72"
