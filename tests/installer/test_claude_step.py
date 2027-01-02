"""Claude wiring: optional, never fatal."""

import io
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from rich.console import Console

from installer import claude_step, ui
from installer.engine import context
from installer.runner import RunResult
from tests.installer.conftest import FakeRun


def console():
    return Console(file=io.StringIO(), force_terminal=False, width=100)


def test_no_claude_on_path_skips_quietly(tmp_path):
    got = claude_step.offer_claude_wiring(
        console(), FakeRun(), tmp_path, assume_yes=False, which=lambda n: None, platform="linux"
    )
    assert got.deps == "no-claude"


def test_declined_offer_is_skipped(tmp_path):
    got = claude_step.offer_claude_wiring(
        console(),
        FakeRun(),
        tmp_path,
        assume_yes=False,
        which=lambda n: "/usr/local/bin/claude",
        input_fn=lambda: "n",
        platform="linux",
    )
    assert got.deps == "skipped"


def test_consented_offer_pip_installs_mcp_requirements(tmp_path):
    run = FakeRun()
    got = claude_step.offer_claude_wiring(
        console(),
        run,
        tmp_path,
        assume_yes=False,
        which=lambda n: "/usr/local/bin/claude",
        input_fn=lambda: "y",
        platform="linux",
    )
    assert got.deps == "installed"
    cmds = [c["cmd"] for c in run.calls]
    assert cmds[0][:4] == [str(tmp_path / ".venv/bin/python"), "-P", "-m", "venv"]
    assert cmds[1][0] == str(tmp_path / ".mcp-venv/bin/python")
    assert cmds[1][-2:] == ["-r", str(tmp_path / "mcp" / "requirements.txt")]
    assert "pip" in " ".join(cmds[1])


def test_pip_failure_is_failed_not_fatal(tmp_path):
    run = FakeRun([RunResult(0, "", ""), RunResult(1, "", "resolver exploded")])
    got = claude_step.offer_claude_wiring(
        console(),
        run,
        tmp_path,
        assume_yes=False,
        which=lambda n: "/usr/local/bin/claude",
        input_fn=lambda: "y",
        platform="linux",
    )
    assert got.deps == "failed"  # EMB-51 is shown, not raised


def test_assume_yes_installs_by_default(tmp_path):
    run = FakeRun()
    got = claude_step.offer_claude_wiring(
        console(),
        run,
        tmp_path,
        assume_yes=True,
        which=lambda n: "/usr/local/bin/claude",
        platform="linux",
    )
    assert got.deps == "installed"


# --- the search model is awake before the server asks it (issue #259) --------


def _wizard(con, run, root, **asks):
    found = {"which": lambda n: "/usr/bin/claude", "platform": "linux"}
    return claude_step.offer_claude_wiring(con, run, root, assume_yes=True, **found, **asks)


FLOWS = {"wizard": _wizard, "update": claude_step.ensure_claude_wiring}


class Model:
    """A search model that answers after `naps` tries that got nothing, and `run`'s witness."""

    def __init__(self, naps=0, error=None):
        self.naps, self.error, self.asked, self.order = naps, error, [], []

    def post(self, url, document, timeout=5):
        self.asked.append((url, document, timeout))
        self.order.append("question")
        if self.error:
            raise self.error
        if len(self.asked) <= self.naps:
            raise TimeoutError("timed out")
        return 200, "{}"

    def run(self, cmd, **_kwargs):
        if cmd[-1] == "mcp/server.py":
            self.order.append("server")
        return RunResult(0, "", "")


@pytest.mark.parametrize("flow", FLOWS.values(), ids=FLOWS)
def test_the_search_model_has_answered_before_the_server_is_started(tmp_path, flow):
    model, con = Model(), console()
    assert flow(con, model.run, tmp_path, http_post=model.post).verify == "verified"
    assert model.order == ["question", "server"]
    [(url, document, patience)] = model.asked
    assert url == "http://127.0.0.1:8100/embed" and document["texts"] and patience <= 5
    assert "search model" not in con.file.getvalue()  # a quick one is nobody's concern


@pytest.mark.parametrize("flow", FLOWS.values(), ids=FLOWS)
def test_a_slow_search_model_gets_five_minutes_and_a_word(tmp_path, flow):
    """After an install, GitHub's Intel Mac took 39 seconds once, and over two minutes once."""
    model, con = Model(naps=1), console()
    flow(con, model.run, tmp_path, http_post=model.post)
    assert model.order == ["question", "question", "server"]
    assert model.asked[1][2] == 300
    said = " ".join(con.file.getvalue().split())
    assert "The search model is slow to answer" in said and "up to 5 minutes" in said


@pytest.mark.parametrize("flow", FLOWS.values(), ids=FLOWS)
def test_a_search_model_that_never_answers_does_not_stop_the_step(tmp_path, flow):
    model = Model(naps=9)
    flow(console(), model.run, tmp_path, http_post=model.post)
    assert model.order == ["question", "question", "server"]


@pytest.mark.parametrize("flow", FLOWS.values(), ids=FLOWS)
def test_nothing_is_waited_for_when_no_search_model_listens(tmp_path, flow):
    """The server says it better, and at once."""
    model, con = Model(error=ConnectionRefusedError("refused")), console()
    flow(con, model.run, tmp_path, http_post=model.post)
    assert model.order == ["question", "server"]
    assert "search model" not in con.file.getvalue()


@pytest.mark.parametrize("flow", FLOWS.values(), ids=FLOWS)
def test_the_question_really_goes_out_when_nobody_hands_in_a_stand_in(tmp_path, posts, flow):
    flow(console(), FakeRun(), tmp_path)
    assert [url for url, _document, _timeout in posts] == [claude_step.EMBED_URL]


# --- startup verification (issue #85, Part D) -------------------------------
# Measured exit semantics of the real server, with stdin closed:
#   healthy                 -> rc 0 (transport reads EOF and shuts down cleanly)
#   interpreter has no deps -> rc 1, "ModuleNotFoundError: No module named ..."
#   no password anywhere    -> rc 1, "Missing required env var: ARANGO_PASSWORD ..."
# The client reports every one of these identically as "Connection closed", which is
# why the wizard has to run the spawn itself and quote what came back.


def test_verified_when_the_server_exits_cleanly(tmp_path):
    run = FakeRun([RunResult(0, "", "")])
    status, _ = claude_step.verify_mcp_server(run, tmp_path)
    assert status == "verified"


def test_verify_uses_the_clone_venv_and_closes_stdin(tmp_path):
    """Bare `python3` is the bug under test; and an inherited TTY stdin would make the
    server sit there waiting for a request that never comes, hanging the installer."""
    run = FakeRun([RunResult(0, "", "")])
    claude_step.verify_mcp_server(run, tmp_path)
    call = run.calls[0]
    assert call["cmd"][0] == str(tmp_path / ".mcp-venv" / "bin" / "python")
    assert call["cmd"][1:] == ["mcp/server.py"]
    assert call["cwd"] == tmp_path
    assert call["stdin_devnull"] is True


def test_missing_deps_are_named(tmp_path):
    run = FakeRun([RunResult(1, "", "ModuleNotFoundError: No module named 'dotenv'")])
    status, detail = claude_step.verify_mcp_server(run, tmp_path)
    assert status == "deps"
    assert "dotenv" in detail


def test_missing_password_is_named(tmp_path):
    err = "Missing required env var: ARANGO_PASSWORD must be set (via .env)."
    run = FakeRun([RunResult(1, "", err)])
    status, _ = claude_step.verify_mcp_server(run, tmp_path)
    assert status == "password"


def test_unreachable_stack_is_not_reported_as_a_wiring_fault(tmp_path):
    """The server refuses to start when Qdrant is unreachable. That is the stack being
    down, not the wiring being wrong, and saying otherwise sends the user to fix a file
    that is already correct."""
    run = FakeRun([RunResult(1, "", "Refusing to start:\n  Qdrant collection ...")])
    status, _ = claude_step.verify_mcp_server(run, tmp_path)
    assert status == "stack"


def test_absent_interpreter_is_named(tmp_path):
    run = FakeRun([RunResult(127, "", "command not found: .venv/bin/python")])
    status, _ = claude_step.verify_mcp_server(run, tmp_path)
    assert status == "no-interpreter"


def test_unknown_failure_surfaces_the_servers_own_stderr(tmp_path):
    run = FakeRun([RunResult(1, "", "AttributeError: something we have never seen")])
    status, detail = claude_step.verify_mcp_server(run, tmp_path)
    assert status == "unknown"
    assert "never seen" in detail


def test_a_hung_server_is_a_timeout_not_a_crash(tmp_path):
    def hang(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd="python", timeout=1)

    status, _ = claude_step.verify_mcp_server(hang, tmp_path)
    assert status == "timeout"


def test_every_failure_status_maps_to_a_registered_error(tmp_path):
    statuses = ("deps", "password", "stack", "no-interpreter", "timeout", "unknown")
    for status in (*statuses, "handshake-timeout", "missing-tools", "failed"):
        err = claude_step.mcp_verification_error(status, "detail here", repo_root=tmp_path)
        assert err.code == "EMB-52"
        assert err.fix  # every one tells the user what to do next
    assert claude_step.mcp_verification_error("verified", "", repo_root=tmp_path) is None


@pytest.mark.parametrize("status", ["deps", "timeout", "handshake-timeout", "failed", "unknown"])
def test_the_commands_in_a_server_card_run_from_any_folder(tmp_path, status):
    root = tmp_path / "my clone"
    fix = claude_step.mcp_verification_error(status, "", repo_root=root).fix
    assert f"'{root}/.mcp-venv/bin/python'" in fix
    assert " .mcp-venv" not in fix and " mcp/" not in fix and " installer/" not in fix


def _update_and_its_card(c, root):
    ui.show_error(c, claude_step.ensure_claude_wiring(c, FakeRun(), root).error)


# The three places that install the server's packages, so that can say it failed.
_INSTALLS = {
    "wizard": lambda c, root: claude_step.offer_claude_wiring(
        c, FakeRun(), root, assume_yes=True, which=lambda _n: "/bin/claude", home=root.parent
    ),
    "desktop": lambda c, root: claude_step.offer_desktop_only(
        c, FakeRun(), root, input_fn=lambda: "y", platform="darwin", home=root.parent
    ),
    "update": _update_and_its_card,
}


@pytest.mark.parametrize("place", sorted(_INSTALLS))
def test_the_emb51_commands_run_from_any_folder(tmp_path, monkeypatch, place):
    root = tmp_path / "my clone"
    (root / "mcp").mkdir(parents=True)
    monkeypatch.setattr(claude_step.mcp_env, "ensure_mcp_env", lambda run, root: "failed")
    monkeypatch.setattr(claude_step.mcp_env, "mcp_deps_installed", lambda run, root: False)
    monkeypatch.setattr(claude_step.mcp_env, "legacy_mcp_deps", lambda run, root: True)
    monkeypatch.setattr(
        claude_step.desktop,
        "detect_desktop",
        lambda **kw: claude_step.desktop.DesktopInfo(True, True, tmp_path / "c.json"),
    )
    out = Console(file=io.StringIO(), width=1000)
    _INSTALLS[place](out, root)
    text = " ".join(out.file.getvalue().split())
    assert "EMB-51" in text
    assert f"'{root}/.mcp-venv/bin/python' -m pip install -r '{root}/mcp/requirements.txt'" in text
    assert f"'{root}/.venv/bin/python' -m venv '{root}/.mcp-venv'" in text


# --- reach beyond the clone (issue #85, Part C) -----------------------------


def test_no_claude_cli_writes_no_configuration_at_all(tmp_path):
    """A Desktop user is served by server.py reading consumer/.env itself — there is
    nothing for the installer to write, and no second copy of the credential."""
    got = claude_step.offer_claude_wiring(
        console(), FakeRun(), tmp_path, assume_yes=False, which=lambda n: None, platform="linux"
    )
    assert got.deps == "no-claude"
    assert not (tmp_path / "mcp" / ".env").exists()


def test_registration_is_not_offered_when_the_server_does_not_start(tmp_path):
    """Registering a server that cannot start just spreads the failure to every
    directory instead of one."""
    run = FakeRun(
        [RunResult(0, "", ""), RunResult(0, "", ""), RunResult(1, "", "No module named 'fastmcp'")]
    )  # venv, pip, then the probe
    got = claude_step.offer_claude_wiring(
        console(),
        run,
        tmp_path,
        assume_yes=True,
        which=lambda n: "/usr/local/bin/claude",
        platform="linux",
    )
    assert got.deps == "installed"
    assert got.verify == "deps"
    assert got.registration == "not-offered"


def test_registration_uses_absolute_paths(tmp_path):
    run = FakeRun([RunResult(1, "", "")])  # get -> absent, then remove/add/get default 0
    got = claude_step.offer_user_scope(
        console(), run, tmp_path, assume_yes=False, input_fn=lambda: "y"
    )
    assert got == "registered"
    add = [c for c in run.calls if c["cmd"][2:3] == ["add"]][0]["cmd"]
    assert add[-2] == str(tmp_path / ".mcp-venv" / "bin" / "python")
    assert add[-1] == str(tmp_path / "mcp" / "server.py")
    assert "--scope" in add and "user" in add
    assert add.index("-e") < add.index("--"), "-e must precede the -- separator"
    assert add[add.index("-e") + 1] == "EMBEDDINGTON_LIMITED_MODE=1"
    assert all(not part.startswith(".venv") for part in add), "relative never spawns"


def test_existing_registration_is_refreshed_not_re_offered(tmp_path):
    """Never re-nag: same contract the cron step follows."""
    asked = []
    got = claude_step.offer_user_scope(
        console(),
        FakeRun(),
        tmp_path,
        assume_yes=False,
        input_fn=lambda: asked.append(1) or "n",
    )
    assert got == "refreshed"
    assert not asked


def test_unattended_never_registers(tmp_path):
    run = FakeRun()
    assert (
        claude_step.offer_user_scope(
            console(), run, tmp_path, assume_yes=True, input_fn=lambda: "y"
        )
        == "skipped-unattended"
    )
    assert not run.calls


def test_update_path_refreshes_but_never_creates_a_registration(tmp_path):
    """Adding one is a consent-bearing act; an unattended nightly update is the wrong
    place to perform it."""
    run = FakeRun([RunResult(1, "", "")])  # get -> absent
    assert claude_step.refresh_user_scope(run, tmp_path) == "absent"
    assert not [c for c in run.calls if c["cmd"][2:3] == ["add"]]


def test_update_path_does_not_probe_when_deps_were_never_installed(tmp_path):
    """A user who declined Claude wiring should not be warned about it every night."""
    run = FakeRun([RunResult(1, "", "No module named 'fastmcp'")] * 2)  # both envs
    got = claude_step.ensure_claude_wiring(console(), run, tmp_path)
    assert got.deps == "absent"
    assert got.verify == "not-run"
    assert not [c for c in run.calls if c["cmd"][-1] == "mcp/server.py"]


def test_update_path_writes_no_configuration(tmp_path):
    """The repair now arrives with the code (.mcp.json's interpreter, server.py's
    password fallback), so this step never has to author a file — let alone one holding
    a credential."""
    claude_step.ensure_claude_wiring(console(), FakeRun(), tmp_path)
    assert not (tmp_path / "mcp" / ".env").exists()


def test_uninstall_removes_the_registration(tmp_path):
    run = FakeRun([RunResult(0, "", ""), RunResult(1, "", "")])  # remove ok, then absent
    assert claude_step.remove_user_scope(run) is True
    assert run.calls[0]["cmd"][:4] == ["claude", "mcp", "remove", claude_step.USER_SCOPE_NAME]


# --- the server's own environment, .mcp-venv (issue #122) --------------------


def test_registration_uses_mcp_env_python_and_limited_env(tmp_path):
    argv = claude_step._mcp_add_argv(tmp_path)
    assert str(tmp_path / ".mcp-venv/bin/python") in argv
    assert "EMBEDDINGTON_LIMITED_MODE=1" in argv
    assert argv[:5] == ["claude", "mcp", "add", "embeddington-local", "--scope"]


def _default_state_dir(monkeypatch, home):
    monkeypatch.delenv("EMBEDDINGTON_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HOME", str(home))


def _env_args(argv):
    return [argv[i + 1] for i, arg in enumerate(argv) if arg == "-e"]


def test_registration_env_is_exactly_limited_mode_for_the_default_state_dir(tmp_path, monkeypatch):
    _default_state_dir(monkeypatch, tmp_path)
    assert _env_args(claude_step._mcp_add_argv(tmp_path)) == ["EMBEDDINGTON_LIMITED_MODE=1"]


def test_registration_names_a_non_default_state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    assert _env_args(claude_step._mcp_add_argv(tmp_path)) == [
        "EMBEDDINGTON_LIMITED_MODE=1",
        f"EMBEDDINGTON_HOME={tmp_path / 'state'}",
    ]


def test_verify_and_smoke_keep_the_state_dir(tmp_path, monkeypatch):
    """The probes run in the installer's own environment, state dir included."""
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    run = FakeRun()
    claude_step.verify_mcp_server(run, tmp_path)
    claude_step.smoke_test_server(run, tmp_path)
    for call in run.calls:
        assert call["env"]["EMBEDDINGTON_HOME"] == str(tmp_path / "state")


def test_verify_runs_strict_without_limited_env(tmp_path, monkeypatch):
    """The install-time probe must fail loudly: limited mode would hide a down stack."""
    monkeypatch.setenv("EMBEDDINGTON_LIMITED_MODE", "1")
    monkeypatch.setenv("KEEP_ME", "yes")
    run = FakeRun()
    claude_step.verify_mcp_server(run, tmp_path)
    call = run.calls[0]
    assert call["cmd"][0] == str(claude_step.mcp_env.mcp_python(tmp_path))
    assert "EMBEDDINGTON_LIMITED_MODE" not in call["env"]
    assert call["env"]["KEEP_ME"] == "yes"


def _only(run, needle):
    return [c["cmd"] for c in run.calls if needle in " ".join(c["cmd"])]


def test_update_migrates_a_legacy_install(tmp_path):
    # mcp env probe fails (absent), legacy probe passes; then venv, pip, verify, claude calls
    run = FakeRun([RunResult(1, "", "no env"), RunResult(0, "", "")])
    got = claude_step.ensure_claude_wiring(console(), run, tmp_path)
    cmds = [c["cmd"] for c in run.calls]
    venv_at = next(i for i, c in enumerate(cmds) if c[1:4] == ["-P", "-m", "venv"])
    verify_at = next(i for i, c in enumerate(cmds) if c[-1] == "mcp/server.py")
    refresh_at = next(i for i, c in enumerate(cmds) if c[:3] == ["claude", "mcp", "get"])
    assert venv_at < verify_at < refresh_at
    assert got.deps == "present"


def _claude_cmds(run):
    return [c["cmd"] for c in run.calls if c["cmd"][0] == "claude"]


def _assert_only_local(cmds):
    assert cmds, "expected at least one claude command"
    for cmd in cmds:
        assert cmd[:2] == ["claude", "mcp"]
        assert "embeddington-local" in cmd
        assert "embeddington-prod" not in cmd and "embeddington" not in cmd


def test_refresh_touches_only_embeddington_local_when_registered(tmp_path):
    run = FakeRun()  # everything succeeds: registration present, deps present
    claude_step.ensure_claude_wiring(console(), run, tmp_path)
    _assert_only_local(_claude_cmds(run))


def test_refresh_touches_only_embeddington_local_when_absent(tmp_path):
    # mcp probe, then verify pass; `claude mcp get` -> absent
    run = FakeRun([RunResult(0, "", ""), RunResult(0, "", ""), RunResult(1, "", "")])
    claude_step.ensure_claude_wiring(console(), run, tmp_path)
    _assert_only_local(_claude_cmds(run))


def test_declined_user_is_not_migrated(tmp_path):
    run = FakeRun([RunResult(1, "", "no fastmcp"), RunResult(1, "", "no fastmcp")])
    got = claude_step.ensure_claude_wiring(console(), run, tmp_path)
    assert got.deps == "absent"
    assert len(run.calls) == 2, "only the two import probes ran"
    assert all(c["cmd"][1:] == ["-P", "-c", "import fastmcp"] for c in run.calls)


# --- Claude Desktop on macOS (issue #164) -------------------------------------------


def _desktop_wiring(
    tmp_path, monkeypatch, *, run, answers, which=lambda n: None, yes=False, servers=("clone",)
):
    """Run offer_claude_wiring on a fake Mac where Claude Desktop is installed.

    Desktop then connects; `servers` names the clones under tmp_path that answered it.
    """
    from tests.installer import test_desktop as td

    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    con = console()
    term = td.Terminal(answers)
    got = claude_step.offer_claude_wiring(
        con,
        run,
        td.clone(tmp_path),
        assume_yes=yes,
        which=which,
        input_fn=term.input,
        platform="darwin",
        home=td.mac_home(tmp_path),
        read_clients=lambda: td.seen(
            td.desktop_name(), td.T0 + td.timedelta(seconds=9), *map(tmp_path.joinpath, servers)
        ),
        sleep=term.sleep,
        now=lambda: td.T0,
    )
    return got, con.file.getvalue()


def _smoke_runs(run):
    return [c for c in run.calls if any(str(p).endswith("mcp_smoke.py") for p in c["cmd"])]


def test_desktop_only_machine_is_offered_wiring(tmp_path, monkeypatch):
    from installer import desktop
    from tests.installer.test_desktop import Mac, clone

    run = Mac()
    got, _ = _desktop_wiring(tmp_path, monkeypatch, run=run, answers=["y", "y"])

    root = clone(tmp_path)
    cmds = [c["cmd"] for c in run.calls]
    assert cmds[0][1:] == ["-P", "-m", "venv", str(root / ".mcp-venv")]
    assert cmds[1][0] == str(root / ".mcp-venv" / "bin" / "python") and "pip" in cmds[1]
    assert not [c for c in cmds if c[0] == "claude"], "no Claude Code, so no `claude mcp`"
    assert len(_smoke_runs(run)) == 1, "the handshake check runs once per wiring flow"
    assert run.ran("open"), "Claude Desktop was offered"
    assert got.deps == "installed" and got.verify == "verified"
    assert got.registration == "no-cli"
    assert got.desktop == desktop.DesktopResult("extension", True)


def test_desktop_not_offered_before_smoke_test_passes(tmp_path, monkeypatch):
    from installer import desktop
    from tests.installer.test_desktop import Mac

    run = Mac(smoke=RunResult(1, "", "Traceback: the server fell over"))
    got, out = _desktop_wiring(tmp_path, monkeypatch, run=run, answers=["y"])

    assert got.desktop == desktop.DesktopResult("skipped", False)
    assert not run.ran("open") and not run.ran("osascript")
    assert "EMB-52" in out


def test_unattended_wiring_never_offers_desktop(tmp_path, monkeypatch):
    from tests.installer.test_desktop import Mac

    run = Mac()
    got, _ = _desktop_wiring(tmp_path, monkeypatch, run=run, answers=[], yes=True)

    assert got.deps == "skipped", "nothing an unattended run could wire on a Desktop-only Mac"
    assert run.calls == [], "no deps, no handshake check, no open/osascript"


def test_unattended_wiring_with_claude_code_skips_only_desktop(tmp_path, monkeypatch):
    from installer import desktop
    from tests.installer.test_desktop import Mac

    run = Mac()
    got, _ = _desktop_wiring(
        tmp_path, monkeypatch, run=run, answers=[], yes=True, which=lambda n: "/bin/claude"
    )

    assert got.deps == "installed" and got.registration == "skipped-unattended"
    assert got.desktop == desktop.DesktopResult("skipped", False)
    assert not run.ran("open") and not run.ran("osascript")
    assert not _smoke_runs(run), "no handshake check for an offer that won't be made"


def test_both_clients_are_wired_in_one_pass(tmp_path, monkeypatch):
    from installer import desktop
    from tests.installer.test_desktop import Mac

    gets = []

    def refuse(cmd):  # no registration yet; there is one after `claude mcp add`
        if cmd[:3] == ["claude", "mcp", "get"]:
            gets.append(cmd)
            return len(gets) == 1
        return False

    run = Mac(refuse=refuse)
    got, _ = _desktop_wiring(
        tmp_path,
        monkeypatch,
        run=run,
        answers=["y", "y", "y"],  # wiring, every-directory registration, Desktop
        which=lambda n: "/usr/local/bin/claude",
    )

    assert got.registration == "registered"
    assert got.desktop == desktop.DesktopResult("extension", True)
    assert len(_smoke_runs(run)) == 1


# --- `embeddington-setup --desktop`: just the Desktop offer (#164 F6) ----------------


def _desktop_only(
    tmp_path, monkeypatch, *, run, answers, platform="darwin", home=None, servers=("clone",)
):
    from tests.installer import test_desktop as td

    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    con = console()
    term = td.Terminal(answers)
    got = claude_step.offer_desktop_only(
        con,
        run,
        td.clone(tmp_path),
        input_fn=term.input,
        platform=platform,
        home=td.mac_home(tmp_path) if home is None else home,
        read_clients=lambda: td.seen(
            td.desktop_name(), td.T0 + td.timedelta(seconds=9), *map(tmp_path.joinpath, servers)
        ),
        sleep=term.sleep,
        now=lambda: td.T0,
    )
    return got, con.file.getvalue()


def test_desktop_only_off_macos_says_so_and_runs_nothing(tmp_path, monkeypatch):
    from tests.installer import test_desktop as td

    run = td.Mac()
    got, out = _desktop_only(tmp_path, monkeypatch, run=run, answers=[], platform="linux")
    assert got.route == "unsupported" and "macOS" in out and run.calls == []


def test_desktop_only_without_desktop_says_so(tmp_path, monkeypatch):
    from tests.installer import test_desktop as td

    run = td.Mac()
    got, out = _desktop_only(
        tmp_path, monkeypatch, run=run, answers=[], home=tmp_path / "no-desktop"
    )
    if got.route == "not-installed":  # a Mac running this has /Applications/Claude.app
        assert "isn't installed" in out and run.calls == []


def test_desktop_only_smoke_tests_then_offers(tmp_path, monkeypatch):
    from tests.installer import test_desktop as td

    run = td.Mac()
    got, out = _desktop_only(tmp_path, monkeypatch, run=run, answers=["y"])
    assert got == td.desktop.DesktopResult("extension", True)
    assert len(_smoke_runs(run)) == 1
    assert run.ran("open"), "the extension route ran"


@pytest.mark.parametrize("flow", [_desktop_wiring, _desktop_only])
def test_both_flows_tell_this_install_from_a_server_with_no_name(tmp_path, monkeypatch, flow):
    from tests.installer import test_desktop as td

    answers = ["y", "y"] if flow is _desktop_wiring else ["y"]
    got, out = flow(tmp_path, monkeypatch, run=td.Mac(), answers=answers, servers=())
    result = got.desktop if flow is _desktop_wiring else got
    assert result == td.desktop.DesktopResult("extension", False, unsure=True)
    assert td.UNSURE in " ".join(out.split()) and td.BARE not in out


def test_desktop_only_sets_up_missing_server_deps_first(tmp_path, monkeypatch):
    from tests.installer import test_desktop as td

    class NoDeps(td.Mac):
        def __call__(self, cmd, **kwargs):
            if [str(c) for c in cmd][1:] == ["-P", "-c", "import fastmcp"]:
                super().__call__(cmd, **kwargs)
                return RunResult(1, "", "No module named 'fastmcp'")
            return super().__call__(cmd, **kwargs)

    run = NoDeps()
    got, _ = _desktop_only(tmp_path, monkeypatch, run=run, answers=["y"])
    cmds = [[str(c) for c in call["cmd"]] for call in run.calls]
    pip_at = next(i for i, c in enumerate(cmds) if c[1:5] == ["-P", "-m", "pip", "install"])
    smoke_at = next(i for i, c in enumerate(cmds) if any(p.endswith("mcp_smoke.py") for p in c))
    assert pip_at < smoke_at
    assert got.route == "extension"


def test_desktop_only_stops_at_emb51_when_deps_fail(tmp_path, monkeypatch):
    from tests.installer import test_desktop as td

    run = td.Mac(refuse=lambda cmd: cmd[2:4] in (["-c", "import fastmcp"], ["-m", "venv"]))
    got, out = _desktop_only(tmp_path, monkeypatch, run=run, answers=[])
    assert "EMB-51" in out
    assert got.route == "failed" and not _smoke_runs(run) and not run.ran("open")


# --- a failed verify leaves the registration alone (#164 F9) --------------------------


class _Verify(FakeRun):
    """Deps present in .mcp-venv; the strict probe answers `probe`; claude calls succeed."""

    def __init__(self, probe):
        super().__init__()
        self.probe = probe

    def __call__(self, cmd, **kwargs):
        super().__call__(cmd, **kwargs)
        if [str(c) for c in cmd][-1] == "mcp/server.py":
            return self.probe
        return RunResult(0, "", "")


@pytest.mark.parametrize(
    "probe",
    [
        RunResult(1, "", "ModuleNotFoundError: No module named 'fastmcp'"),
        RunResult(1, "", "Missing required env var ARANGO_PASSWORD"),
        RunResult(127, "", "command not found"),
        RunResult(1, "", "something new"),
    ],
)
def test_a_failed_verify_leaves_the_registration_untouched(tmp_path, probe):
    run = _Verify(probe)
    con = console()
    got = claude_step.ensure_claude_wiring(con, run, tmp_path)
    assert "EMB-52" in con.file.getvalue()
    assert _claude_cmds(run) == [], "no claude mcp get/remove/add"
    assert got.registration == "not-offered" and got.verify != "verified"


@pytest.mark.parametrize("probe", [RunResult(0, "", ""), RunResult(1, "", "Refusing to start")])
def test_a_verified_or_stack_down_probe_still_refreshes(tmp_path, probe):
    run = _Verify(probe)
    got = claude_step.ensure_claude_wiring(console(), run, tmp_path)
    assert got.verify in ("verified", "stack")
    assert ["claude", "mcp", "get", claude_step.USER_SCOPE_NAME] in _claude_cmds(run)


def test_a_hung_verify_leaves_the_registration_untouched(tmp_path):
    def run(cmd, **kwargs):
        calls.append(list(cmd))
        if [str(c) for c in cmd][-1] == "mcp/server.py":
            raise subprocess.TimeoutExpired(cmd, 1)
        return RunResult(0, "", "")

    calls = []
    got = claude_step.ensure_claude_wiring(console(), run, tmp_path)
    assert got.verify == "timeout" and not [c for c in calls if c[0] == "claude"]


# --- a failed legacy migration (#164 F12-L81) -----------------------------------------


def test_a_failed_legacy_migration_gives_emb51_and_never_touches_the_registration(tmp_path):
    # .mcp-venv can't import fastmcp, the old .venv can (a pre-.mcp-venv install), and
    # creating .mcp-venv fails.
    run = FakeRun(
        [RunResult(1, "", "no fastmcp"), RunResult(0, "", ""), RunResult(1, "", "venv broke")]
    )
    con = console()
    got = claude_step.ensure_claude_wiring(con, run, tmp_path)
    assert got.error.code == "EMB-51" and con.file.getvalue() == ""  # its caller shows it
    assert (got.deps, got.verify, got.registration) == ("failed", "not-run", "not-offered")
    assert _claude_cmds(run) == [], "no claude mcp remove or add"
    assert [c["cmd"][1:4] for c in run.calls] == [
        ["-P", "-c", "import fastmcp"],
        ["-P", "-c", "import fastmcp"],
        ["-P", "-m", "venv"],
    ]


# --- a registration that is right already is left alone (#248) -------------------------


class Claude:
    """A `claude` that keeps one user-scope registration, as the real one prints it."""

    def __init__(self, command=None, args="", env=None, scope="User config"):
        self.has = command and (str(command), str(args), dict(env or {}))
        self.scope, self.changes = scope, []

    def __call__(self, argv, **_kwargs):
        what = argv[2]
        if what == "get":
            if not self.has:
                return RunResult(1, "", "No MCP server found")
            command, args, env = self.has
            lines = [f"  Scope: {self.scope} (available in all your projects)", "  Type: stdio"]
            lines += [f"  Command: {command}", f"  Args: {args}"]
            lines += ["  Environment:", *(f"    {k}={v}" for k, v in env.items())] if env else []
            return RunResult(0, "\n".join(["embeddington-local:", *lines, ""]), "")
        self.changes.append(what)
        if what == "remove":
            self.has = None
        else:
            cut = argv.index("--")
            env = dict(argv[i + 1].split("=", 1) for i in range(cut) if argv[i] == "-e")
            self.has = (argv[cut + 1], " ".join(argv[cut + 2 :]), env)
        return RunResult(0, "", "")


LIMITED = {"EMBEDDINGTON_LIMITED_MODE": "1"}


def _refreshed(run, root, how):
    if how == "update":
        return claude_step.refresh_user_scope(run, root)
    return claude_step.offer_user_scope(console(), run, root, assume_yes=False, input_fn=None)


@pytest.mark.parametrize("how", ["update", "wizard"])
def test_a_registration_that_is_right_is_left_alone(tmp_path, monkeypatch, how):
    monkeypatch.setattr(claude_step.mcp_env, "server_env", lambda: dict(LIMITED))
    root = tmp_path / "my clone"
    python, server = root / ".mcp-venv/bin/python", root / "mcp/server.py"
    claude = Claude(python, server, {**LIMITED, "SOMETHING_OF_THEIRS": "kept"})
    assert _refreshed(claude, root, how) == "current"
    assert claude.changes == [] and "SOMETHING_OF_THEIRS" in claude.has[2]


@pytest.mark.parametrize("how", ["update", "wizard"])
@pytest.mark.parametrize(
    "wrong",
    [
        {"command": "/elsewhere/.mcp-venv/bin/python"},
        {"command": ".venv/bin/python"},  # how it was registered before .mcp-venv
        {"args": "/elsewhere/mcp/server.py"},
        {"env": {}},
        {"env": {"EMBEDDINGTON_LIMITED_MODE": "0"}},
        {"env": {**LIMITED, "EMBEDDINGTON_HOME": "/where/the/data/was"}},
        {"scope": "Local config"},
    ],
    ids=["clone", "old-command", "server", "no-env", "full-mode", "old-state", "scope"],
)
def test_one_that_is_wrong_in_any_part_is_repointed(tmp_path, monkeypatch, how, wrong):
    monkeypatch.setattr(claude_step.mcp_env, "server_env", lambda: dict(LIMITED))
    python, server = tmp_path / ".mcp-venv/bin/python", tmp_path / "mcp/server.py"
    claude = Claude(**{"command": python, "args": server, "env": LIMITED, **wrong})
    assert _refreshed(claude, tmp_path, how) == "refreshed"
    assert claude.changes == ["remove", "add"]
    assert claude.has == (str(python), str(server), LIMITED)


def test_one_with_another_state_folder_is_right_only_when_it_is_this_installs(
    tmp_path, monkeypatch
):
    here = {**LIMITED, "EMBEDDINGTON_HOME": "/my data"}
    monkeypatch.setattr(claude_step.mcp_env, "server_env", lambda: dict(here))
    python, server = tmp_path / ".mcp-venv/bin/python", tmp_path / "mcp/server.py"
    assert claude_step.refresh_user_scope(Claude(python, server, here), tmp_path) == "current"
    without = Claude(python, server, LIMITED)
    assert claude_step.refresh_user_scope(without, tmp_path) == "refreshed"
    assert without.has[2] == here


def test_the_wizard_says_where_to_find_one_that_was_right_already(tmp_path, monkeypatch):
    """To the person nothing is different: it is registered, and this is where to see it."""
    monkeypatch.setattr(claude_step, "offer_user_scope", lambda *_a, **_k: "current")
    con = console()
    got = claude_step.offer_claude_wiring(
        con,
        FakeRun(),
        tmp_path,
        assume_yes=False,
        which=lambda n: "/usr/local/bin/claude" if n == "claude" else None,
        input_fn=lambda: "y",
        platform="linux",
    )
    assert got.registration == "current"
    assert "Registered as embeddington-local" in con.file.getvalue()


# --- a claude of Windows isn't one inside WSL2 (#215) ------------------------------------

WINDOWS_CLAUDE = "/mnt/c/Users/me/AppData/Roaming/npm/claude"


def test_windows_claude_is_not_taken_for_one_inside():
    def found(path, platform="wsl2"):
        return claude_step.linux_claude(lambda _name: path, platform=platform)

    assert found(WINDOWS_CLAUDE) is None and found(None) is None
    inside = "/home/me/.local/bin/claude"
    assert found(inside) == inside


DISK_CLAUDE = "/mnt/d/npm/bin/claude"  # a second disk of a PC without Windows


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
def test_only_wsl2_has_windows_under_mnt(monkeypatch, platform):
    """A PC without Windows can have its npm folder on a second disk."""
    monkeypatch.setattr(context, "this_platform", lambda: platform)
    monkeypatch.setattr(claude_step.shutil, "which", lambda *_a, **_k: DISK_CLAUDE)
    run = FakeRun()
    claude_step.user_scope_present(run)
    there = platform == "linux"
    assert bool(run.calls) is there
    assert claude_step.linux_claude(lambda _name: DISK_CLAUDE) == (DISK_CLAUDE if there else None)


def test_the_wizard_connects_nothing_inside_when_only_windows_has_claude(tmp_path):
    run = FakeRun()
    got = claude_step.offer_claude_wiring(
        console(), run, tmp_path, assume_yes=True, which=lambda _n: WINDOWS_CLAUDE, platform="wsl2"
    )
    assert got.deps == "no-claude"
    assert not [call for call in run.calls if "claude" in str(call["cmd"][0])]


@pytest.mark.parametrize(
    "call, answer",
    [
        ("registration", None),
        ("user_scope_present", False),
        ("register_user_scope", False),
        ("refresh_user_scope", "absent"),
    ],
)
def test_windows_claude_is_never_run_from_the_path(tmp_path, monkeypatch, call, answer):
    """It would take the folders of this system for Windows' own."""
    monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
    monkeypatch.setattr(claude_step.shutil, "which", lambda _name: WINDOWS_CLAUDE)
    run = FakeRun()
    assert _answers(call, run, tmp_path) == answer and run.calls == []


# --- claude never inherits the installer's stdin (#226) --------------------------------
#
# install.sh starts the installer with `< /dev/tty`. Claude Code's macOS build exits 1 with
# "EINVAL: invalid argument, kqueue" when that is its stdin, so a command that inherits it
# reads a good registration as missing, or fails to make one.


def _answers(call, run, repo_root):
    """Run one of the functions that talk to Claude Code."""
    return {
        "registration": lambda: claude_step.registration(run),
        "user_scope_present": lambda: claude_step.user_scope_present(run),
        "register_user_scope": lambda: claude_step.register_user_scope(run, repo_root),
        "remove_user_scope": lambda: claude_step.remove_user_scope(run),
        "refresh_user_scope": lambda: claude_step.refresh_user_scope(run, repo_root),
    }[call]()


@pytest.mark.parametrize(
    "call",
    [
        "registration",
        "user_scope_present",
        "register_user_scope",
        "remove_user_scope",
        "refresh_user_scope",
    ],
)
def test_every_claude_command_runs_with_stdin_closed(call, tmp_path):
    run = FakeRun()
    _answers(call, run, tmp_path)
    assert run.calls and all(c["cmd"][0] == "claude" for c in run.calls)
    assert [c["cmd"] for c in run.calls if not c["stdin_devnull"]] == []


def test_a_registration_is_read_when_the_installers_stdin_is_a_terminal(tmp_path):
    """The real runner and a `claude` that, like the macOS build, fails on a terminal."""
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(
        "#!/bin/sh\n"
        '[ -t 0 ] && { echo "error: EINVAL: invalid argument, kqueue" >&2; exit 1; }\n'
        "echo '  Command: /clone/.mcp-venv/bin/python'\n"
        "echo '  Args: /clone/mcp/server.py'\n"
    )
    fake.chmod(0o755)
    code = (
        "import sys; from installer import claude_step, runner; "
        "print(sys.stdin.isatty(), *claude_step.registration(runner.run)[:2])"
    )
    master, terminal = os.openpty()
    try:
        got = subprocess.run(
            [sys.executable, "-c", code],
            stdin=terminal,
            capture_output=True,
            text=True,
            timeout=60,
            cwd=Path(claude_step.__file__).parents[1],
            env={"PATH": f"{fake.parent}:/usr/bin:/bin", "HOME": str(tmp_path)},
        )
    finally:
        os.close(master)
        os.close(terminal)
    want = "True /clone/.mcp-venv/bin/python /clone/mcp/server.py"
    assert got.stdout.strip() == want, got.stderr


def test_a_registration_that_fails_is_said_with_the_command_to_run(tmp_path):
    """Before, a failed registration printed only the same hint as a declined one."""

    class ClaudeFails(FakeRun):
        def __call__(self, cmd, **kw):
            super().__call__(cmd, **kw)
            return RunResult(1 if cmd[0] == "claude" else 0, "", "")

    out = io.StringIO()
    got = claude_step.offer_claude_wiring(
        Console(file=out, force_terminal=False, width=400),
        ClaudeFails(),
        tmp_path,
        assume_yes=False,
        which=lambda n: "/usr/local/bin/claude" if n == "claude" else None,
        input_fn=lambda: "y",
        platform="linux",
        home=tmp_path,
    )
    assert got.registration == "failed"
    assert "Claude Code didn't accept the registration" in out.getvalue()
    assert shlex.join(claude_step._mcp_add_argv(tmp_path)) in out.getvalue()


@pytest.mark.parametrize("flow", ["wizard", "update"])
def test_a_failed_install_of_the_servers_packages_is_in_the_result(tmp_path, monkeypatch, flow):
    """An update tells it with its receipt, so there it isn't printed in the middle."""
    monkeypatch.setattr(claude_step.mcp_env, "ensure_mcp_env", lambda run, root: "failed")
    monkeypatch.setattr(claude_step.mcp_env, "mcp_deps_installed", lambda run, root: False)
    monkeypatch.setattr(claude_step.mcp_env, "legacy_mcp_deps", lambda run, root: True)
    out = Console(file=io.StringIO(), width=1000)
    got = {
        "wizard": lambda: claude_step.offer_claude_wiring(
            out, FakeRun(), tmp_path, assume_yes=True, which=lambda _n: "/bin/claude", home=tmp_path
        ),
        "update": lambda: claude_step.ensure_claude_wiring(out, FakeRun(), tmp_path),
    }[flow]()
    assert (got.deps, got.error.code) == ("failed", "EMB-51")
    assert ("EMB-51" in out.file.getvalue()) is (flow == "wizard")
