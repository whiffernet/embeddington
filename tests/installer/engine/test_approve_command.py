"""The command to approve a change is one the person can run.

On a new install `embeddington` isn't on the PATH yet, and the line that puts it there may be
one of the changes that wait. Then every text names the command by its full path.
"""

import dataclasses
import io
import json
import re
import shlex
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import Mock

import pytest
from rich.console import Console

from installer import cli, docker_ladder, errors, path_shim
from installer.engine import pending, plan, verbs
from installer.engine.levels import Route
from installer.runner import RunResult
from tests.installer.test_cli import Recorder, make_deps

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def clone(tmp_path, monkeypatch):
    """A clone in a folder with a space, whose `embeddington` prints what it is run with."""
    root = tmp_path / "my code" / "embeddington"
    script = root / ".venv" / "bin" / "embeddington"
    script.parent.mkdir(parents=True)
    script.write_text('#!/bin/sh\necho "ran: $*"\n')
    script.chmod(0o700)
    monkeypatch.setattr(sys, "executable", str(script.with_name("python")))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    return root


def link(root, home):
    """Link the clone's command as an install does; return the PATH that finds it."""
    assert path_shim.write_shim(root, home) == "written"
    return f"{path_shim.shim_dir(home)}:/usr/bin:/bin"


def full(root):
    return shlex.quote(str(root / ".venv" / "bin" / "embeddington"))


# --- which name ---------------------------------------------------------------------------


def test_the_short_name_when_the_shell_finds_this_installs_command(clone, tmp_path):
    env = {"PATH": link(clone, tmp_path)}
    assert path_shim.approve_command("x-1", env) == "embeddington approve x-1"


def test_the_full_path_when_the_shell_finds_no_command(clone):
    said = path_shim.approve_command("x-1", {"PATH": "/usr/bin:/bin"})
    assert said == f"{full(clone)} approve x-1"
    assert path_shim.approve_command("x-1", {}) == said


def test_the_full_path_when_the_name_is_somebody_elses(clone, tmp_path):
    for name, text in (("another-program", "#!/bin/sh\n"), ("binary", "\x80\x81")):
        there = tmp_path / name / "embeddington"
        there.parent.mkdir()
        there.write_text(text, encoding="latin-1")
        there.chmod(0o700)
        said = path_shim.approve_command("x-1", {"PATH": str(there.parent)})
        assert said == f"{full(clone)} approve x-1", name
    other_clone = link(tmp_path / "other clone", tmp_path / "other home")
    assert path_shim.approve_command("x-1", {"PATH": other_clone}).startswith(full(clone))


def test_the_short_name_in_a_shell_with_the_clones_environment_active(clone):
    env = {"PATH": f"{clone / '.venv' / 'bin'}:/usr/bin"}
    assert path_shim.approve_command("x-1", env) == "embeddington approve x-1"


@pytest.mark.parametrize("linked", [True, False])
def test_the_command_runs_as_it_is_given(clone, tmp_path, linked):
    env = {"PATH": link(clone, tmp_path) if linked else "/usr/bin:/bin"}
    line = path_shim.approve_command("x-1", env)
    out = subprocess.run(["/bin/sh", "-c", line], env=env, capture_output=True, text=True)
    assert (out.returncode, out.stdout) == (0, "ran: approve x-1\n"), out.stderr


# --- every text that hands it over ----------------------------------------------------------


def _waiting_section(ctx, pid):
    cli._waiting_section(ctx.console, {"waiting": lambda: [("A change", pid)]})
    return ctx.console.file.getvalue()


def _no_runtime_card(ctx, pid):
    def run(*_a, **_k):
        return RunResult(1, "", "no")

    with pytest.raises(errors.SetupError) as exc:
        docker_ladder.ensure_docker(
            ctx.console,
            run,
            platform="macos",
            assume_yes=True,
            input_fn=lambda *_: "",
            sleep=lambda _s: None,
            which=lambda n: "/opt/homebrew/bin/brew" if n == "brew" else None,
            exists=lambda _p: False,
            env={"PATH": "/usr/bin"},
            home=str(ctx.home),
            propose=lambda *_a: pid,
        )
    assert exc.value.fix_command in exc.value.fix
    return exc.value.fix_command


def _certificate_card(ctx, pid):
    with pytest.raises(errors.SetupError) as exc:
        cli.trust_certificate(
            ctx.console, ctx, assume_yes=True, input_fn=None, propose=lambda *_a: pid
        )
    assert exc.value.code == "EMB-36" and exc.value.fix_command in exc.value.fix
    return exc.value.fix_command


def _refusal(ctx, pid):
    with pytest.raises(pending.NeedsPerson) as exc:
        pending.approve(ctx, pid)
    return str(exc.value)


def _changed_card(ctx, pid):
    ctx = dataclasses.replace(ctx, interactive=True)
    prepared = dataclasses.replace(pending.prepare_approval(ctx, pid), fingerprint="older")
    with pytest.raises(errors.SetupError) as exc:
        pending.apply_prepared(ctx, prepared)
    assert exc.value.code == "EMB-72" and exc.value.fix_command in exc.value.fix
    return exc.value.fix_command


def _left_waiting(ctx, pid):
    ctx = dataclasses.replace(ctx, interactive=True, input_fn=lambda *_: "n")
    pending.approve(ctx, pid)
    return ctx.console.file.getvalue()


def _proposed(ctx, _pid):
    args = Namespace(kind="fake-thing", params=[], why="", json=False)
    assert verbs.propose_verb(args, ctx) == 3
    return ctx.console.file.getvalue()


def _setting(ctx, pid):
    out = Namespace(key="k", value="v", route=Route.QUEUE, proposal_id=pid)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(verbs.settings, "set_value", lambda *_a: out)
        verbs._settings_set(Namespace(key="k", value="v", json=False), ctx)
    return ctx.console.file.getvalue()


def _install_receipt(ctx, _pid):
    job = plan._Job(ctx, {})
    job.propose("fake-thing", {}, "because", answered=("updates",))
    return "\n".join(job.receipt)


TEXTS = [
    _waiting_section,
    _no_runtime_card,
    _certificate_card,
    _refusal,
    _changed_card,
    _left_waiting,
    _proposed,
    _setting,
    _install_receipt,
]


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "not-linked"])
@pytest.mark.parametrize("text", TEXTS, ids=lambda f: f.__name__.strip("_"))
def test_a_text_that_hands_over_the_command_names_one_that_works(
    ctx_factory, fake, clone, tmp_path, monkeypatch, text, linked
):
    path = link(clone, tmp_path) if linked else "/usr/bin:/bin"
    monkeypatch.setenv("PATH", path)
    ctx = ctx_factory(env={"PATH": path})
    ctx = dataclasses.replace(ctx, console=type(ctx.console)(file=ctx.console.file, width=500))
    pid = pending.propose(ctx, "fake-thing", {}, why="").id
    said = text(ctx, pid)
    name = "embeddington" if linked else full(clone)
    [found] = set(re.findall(r"(\S+|'[^']+') approve " + pid, said))
    assert found.strip("`") == name


@pytest.mark.parametrize("card", [_no_runtime_card, _certificate_card])
def test_the_wizards_card_has_the_full_path_on_one_line(
    ctx_factory, fake, clone, monkeypatch, card
):
    """`--yes` ends in these two, in a terminal of the usual width."""
    ctx = ctx_factory(env={"PATH": "/usr/bin:/bin"})
    pid = pending.propose(ctx, "fake-thing", {}, why="").id
    command = card(ctx, pid)
    screen = Console(file=io.StringIO(), force_terminal=False, width=80)
    rec = Recorder()
    deps = make_deps(rec)
    raised = errors.SetupError("EMB-36", "It waits.", f"Run `{command}`.", fix_command=command)
    deps["detect_state"] = Mock(side_effect=raised)
    assert cli.main([], console=screen, deps=deps, input_fn=lambda: "") == 1
    assert f"{full(clone)} approve {pid}" in screen.file.getvalue().splitlines()


def test_a_verbs_card_has_the_command_too_and_nothing_that_moves_the_cursor(ctx_factory):
    ctx = ctx_factory()
    err = errors.SetupError(
        "EMB-72", "a [x]\x1b[2K", "b", fix_command="embeddington [y]\x1b[1A :bug:"
    )
    assert verbs._fail(ctx, Namespace(json=False), err, "approve") == 1
    said = ctx.console.file.getvalue()
    assert "embeddington [y][1A :bug:" in said.splitlines()
    assert "a [x][2K" in said and "\x1b" not in said


def test_no_text_spells_the_command_out_by_itself():
    """A new text must ask `approve_command`, or it is wrong on a new install."""
    spelled = re.compile(r"embeddington approve [{%]")
    for path in sorted((ROOT / "installer").rglob("*.py")):
        assert not spelled.search(path.read_text(encoding="utf-8")), path


# --- pending --json -------------------------------------------------------------------------


@pytest.mark.parametrize("linked", [True, False])
def test_pending_json_gives_each_waiting_change_its_command(
    ctx_factory, fake, clone, tmp_path, capsys, linked
):
    env = {"PATH": link(clone, tmp_path) if linked else "/usr/bin:/bin"}
    ctx = ctx_factory(env=env)
    kept = pending.propose(ctx, "fake-thing", {"n": "1"}, why="").id
    dropped = pending.propose(ctx, "fake-thing", {"n": "2"}, why="").id
    pending.reject(ctx, dropped)
    verbs.pending_verb(Namespace(all=True, json=True), ctx)
    doc = json.loads(capsys.readouterr().out)
    given = {change["id"]: change["approve_with"] for change in doc["pending"]}
    # One that is decided can't be approved any more.
    assert given == {kept: path_shim.approve_command(kept, env), dropped: None}
    assert linked is given[kept].startswith("embeddington ")
