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

from consumer.releases import index as index_mod
from consumer.releases import state as state_mod
from embeddington.errors import ManifestError
from installer import cli, docker_ladder, errors, path_shim
from installer.engine import cards, pending, plan, release_cards, verbs
from installer.engine.changes import Preview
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
    err = errors.SetupError("EMB-72", "a [x]\x1b[2K", "b", fix_command="embeddington [y] :bug:")
    assert verbs._fail(ctx, Namespace(json=False), err, "approve") == 1
    said = ctx.console.file.getvalue()
    assert "embeddington [y] :bug:" in said.splitlines()
    assert "a [x][2K" in said and "\x1b" not in said


# --- values in a command to copy ------------------------------------------------------------
# Whoever proposes a change chooses its values, and the person pastes the command into their
# own shell. `shlex.split` reads the line as that shell would, and runs nothing.

_SPACE = "/srv/our certs/root.pem"
_HOSTILE = "/srv/$(touch X)'`touch Y`\"; touch Z #.pem"
_BREAK = "/srv/a\ntouch X"
_SAID = "The command, to copy:"


def _did_not_take(ctx_factory, fake, monkeypatch, path, *, linked_path):
    """Approve a change that reports success and isn't in place; the ctx and its EMB-82."""
    monkeypatch.setattr(fake, "apply", lambda _ctx, _params: "did it")
    monkeypatch.setattr(fake, "preview", lambda *_a: Preview("Fake", [], [], [], None, ""))
    ctx = ctx_factory(interactive=True, input_fn=lambda *_: "y", env={"PATH": linked_path})
    ctx = dataclasses.replace(ctx, console=type(ctx.console)(file=ctx.console.file, width=60))
    pid = pending.propose(ctx, "fake-thing", {"file": path}, why="").id
    with pytest.raises(errors.SetupError) as exc:
        pending.approve(ctx, pid)
    assert exc.value.code == "EMB-82"
    return ctx, exc.value


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "not-linked"])
@pytest.mark.parametrize("path", [_SPACE, _HOSTILE, _BREAK], ids=["space", "hostile", "break"])
def test_the_command_to_propose_again_is_the_words_that_were_proposed(
    ctx_factory, fake, clone, tmp_path, monkeypatch, path, linked
):
    where = link(clone, tmp_path) if linked else "/usr/bin:/bin"
    ctx, err = _did_not_take(ctx_factory, fake, monkeypatch, path, linked_path=where)
    program = "embeddington" if linked else str(clone / ".venv" / "bin" / "embeddington")
    words = [program, "propose", "fake-thing", f"file={path}"]
    assert shlex.split(err.fix_command) == words
    assert shlex.split(cards.card(err)["fix_command"]) == words
    ctx.console.file.truncate(0)
    verbs._fail(ctx, Namespace(json=False), err, "approve")
    lines = ctx.console.file.getvalue().splitlines()
    if path == _BREAK:  # no line shows it as it is, so none is offered, in the text neither
        assert _SAID not in lines and "touch" not in "".join(lines)
        assert err.fix == "Fix what stopped it, then propose the change again."
    else:
        assert shlex.split(lines[lines.index(_SAID) + 1]) == words
        assert err.fix.endswith(f": {err.fix_command}")


def test_the_refusal_quotes_an_id_that_is_none(ctx_factory, clone):
    """An assistant chooses this one too, and the refusal asks the person to run it."""
    with pytest.raises(pending.NeedsPerson) as exc:
        pending.approve(ctx_factory(env={"PATH": ""}), "x-1; touch X")
    assert f"{full(clone)} approve 'x-1; touch X'" in str(exc.value)


@pytest.mark.parametrize("releases", ["brazil, zurich", "a;touch X", "$(touch X)"])
def test_the_command_to_go_on_with_a_migrate_keeps_its_releases_one_word(releases):
    words = ["embeddington", "releases", "migrate", "--releases", releases]
    assert shlex.split(release_cards.migrate_command(releases)) == words


@pytest.mark.parametrize(
    ("kind", "params"),
    [
        ("runtime-install", {"runtime": "orbstack; touch X"}),
        ("memory-cap", {"value": "4G; touch X"}),
        ("network-access", {"value": "on; touch X"}),
    ],
)
def test_the_other_values_in_a_command_never_come_from_outside(ctx_factory, kind, params):
    """They are held to a list or a pattern first, so their commands need no quoting."""
    ctx = ctx_factory(platform="darwin")
    with pytest.raises(errors.SetupError) as exc:
        pending.propose(ctx, kind, params, why="")
    assert exc.value.code == "EMB-72"
    assert "touch" not in exc.value.fix_command + exc.value.fix


@pytest.mark.parametrize("name", ["brazil; touch X", "$(touch X)", "our brazil"])
def test_a_release_named_in_a_command_has_a_plain_name(tmp_path, name):
    """Such a name is from the feed's index, the install's state or an unfinished add."""
    with pytest.raises(ManifestError, match="must match"):
        index_mod.parse_index({"schema_version": "1.0", "releases": [{"name": name}]})
    state = state_mod.state_path(tmp_path)
    state.parent.mkdir(parents=True)
    held = {name: {"name": name, "mode": "tracking"}}
    state.write_text(json.dumps({"schema": 1, "default_release": name, "held": held}))
    with pytest.raises(ManifestError, match="is not a valid release name"):
        state_mod.load(tmp_path)
    for marker in (name, "brazil"):
        (tmp_path / "releases" / f"{marker}.restoring").write_text("{}")
    assert state_mod.partial_releases_not_held(tmp_path, None) == ["brazil"]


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
