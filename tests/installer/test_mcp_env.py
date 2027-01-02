"""The MCP server's own environment, .mcp-venv (issue #122)."""

import subprocess
import sys

import pytest

from installer import mcp_env, runner
from installer.runner import RunResult
from tests.installer.conftest import FakeRun


def _cmds(run):
    return [c["cmd"] for c in run.calls]


def test_ensure_creates_env_from_the_clone_venv_then_installs_requirements(tmp_path):
    run = FakeRun()
    assert mcp_env.ensure_mcp_env(run, tmp_path) == "created"
    assert _cmds(run) == [
        [str(tmp_path / ".venv/bin/python"), "-P", "-m", "venv", str(tmp_path / ".mcp-venv")],
        [
            str(tmp_path / ".mcp-venv/bin/python"),
            "-P",
            "-m",
            "pip",
            "install",
            "-r",
            str(tmp_path / "mcp/requirements.txt"),
        ],
    ]


def test_ensure_adopts_existing_env_without_upgrading(tmp_path):
    py = tmp_path / ".mcp-venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("")
    run = FakeRun()
    assert mcp_env.ensure_mcp_env(run, tmp_path) == "synced"
    cmds = _cmds(run)
    assert len(cmds) == 1 and "venv" not in cmds[0]
    assert cmds[0][0] == str(py)
    assert "-U" not in cmds[0] and "--upgrade" not in cmds[0]


def test_ensure_reports_failed_on_pip_error(tmp_path):
    run = FakeRun([RunResult(0, "", ""), RunResult(1, "", "resolver exploded")])
    assert mcp_env.ensure_mcp_env(run, tmp_path) == "failed"


def test_ensure_reports_failed_when_venv_creation_fails(tmp_path):
    run = FakeRun([RunResult(1, "", "no venv module")])
    assert mcp_env.ensure_mcp_env(run, tmp_path) == "failed"
    assert len(run.calls) == 1, "no pip attempt without an environment"


def test_deps_checks_name_their_own_interpreter(tmp_path):
    run = FakeRun([RunResult(0, "", ""), RunResult(1, "", "")])
    assert mcp_env.mcp_deps_installed(run, tmp_path) is True
    assert mcp_env.legacy_mcp_deps(run, tmp_path) is False
    assert _cmds(run) == [
        [str(tmp_path / ".mcp-venv/bin/python"), "-P", "-c", "import fastmcp"],
        [str(tmp_path / ".venv/bin/python"), "-P", "-c", "import fastmcp"],
    ]


def _clone_wanting(tmp_path, requirement):
    (tmp_path / "mcp").mkdir()
    lines = f"# fastmcp makes the schemas\n{requirement}\nhttpx>=0.28.1\n"
    (tmp_path / "mcp" / "requirements.txt").write_text(lines)
    return tmp_path


@pytest.mark.parametrize(
    ("installed", "fits"),
    [
        ("4.2.10", False),
        ("3.4.4", False),
        ("4.2.11", True),
        ("4.2.12", True),
        ("4.10.0", True),  # a number, not text: 10 is more than 2
        ("4.3", True),
        ("4.3.0a1", True),
        ("5.0.0", False),
        ("5", False),
        ("10.0.0", False),
    ],
)
def test_the_installed_fastmcp_is_held_against_what_the_server_needs(tmp_path, installed, fits):
    root = _clone_wanting(tmp_path, "fastmcp>=4.2.11,<5")
    run = FakeRun([RunResult(0, f"{installed}\n", "")])
    assert mcp_env.fastmcp_version(run, root) == (installed, ">=4.2.11,<5", fits)
    assert _cmds(run)[0][:3] == [str(root / ".mcp-venv/bin/python"), "-P", "-c"]


@pytest.mark.parametrize("answer", [RunResult(1, "", "PackageNotFoundError"), RunResult(0, "", "")])
def test_a_fastmcp_without_a_version_is_unknown_not_wrong(tmp_path, answer):
    root = _clone_wanting(tmp_path, "fastmcp>=4.2.11,<5")
    assert mcp_env.fastmcp_version(FakeRun([answer]), root) == (None, ">=4.2.11,<5", None)


@pytest.mark.parametrize("requirement", ["fastmcp", "fastmcp==4.2.11", "fastmcp-slim>=4,<5"])
def test_a_requirement_of_another_form_is_not_guessed_at(tmp_path, requirement):
    root = _clone_wanting(tmp_path, requirement)
    run = FakeRun([RunResult(0, "4.2.12\n", "")])
    assert mcp_env.fastmcp_version(run, root) == ("4.2.12", None, None)


def test_a_clone_without_the_requirements_file_is_not_guessed_at(tmp_path):
    run = FakeRun([RunResult(0, "4.2.12\n", "")])
    assert mcp_env.fastmcp_version(run, tmp_path) == ("4.2.12", None, None)


def test_contract_constants(tmp_path):
    assert mcp_env.MCP_ENV_DIR == ".mcp-venv"
    assert mcp_env.LIMITED_ENV == {"EMBEDDINGTON_LIMITED_MODE": "1"}
    assert mcp_env.mcp_python(tmp_path) == tmp_path / ".mcp-venv" / "bin" / "python"


# --- the env every installer-written config carries (#164 F2) -------------------------


def test_server_env_is_exactly_limited_mode_for_the_default_state_dir(tmp_path):
    env = {}
    assert mcp_env.server_env(env=env, home=tmp_path) == mcp_env.LIMITED_ENV
    spelled_out = {"EMBEDDINGTON_HOME": str(tmp_path / ".local/share/embeddington")}
    assert mcp_env.server_env(env=spelled_out, home=tmp_path) == mcp_env.LIMITED_ENV
    xdg_default = {"XDG_DATA_HOME": str(tmp_path / ".local/share")}
    assert mcp_env.server_env(env=xdg_default, home=tmp_path) == mcp_env.LIMITED_ENV


def test_server_env_names_a_non_default_state_dir(tmp_path):
    """A server Claude Desktop starts from the Dock has launchd's environment, not the
    shell's; without this it would read and write a different state dir."""
    custom = {"EMBEDDINGTON_HOME": str(tmp_path / "state")}
    assert mcp_env.server_env(env=custom, home=tmp_path) == {
        **mcp_env.LIMITED_ENV,
        "EMBEDDINGTON_HOME": str(tmp_path / "state"),
    }
    xdg = {"XDG_DATA_HOME": str(tmp_path / "xdg")}
    assert mcp_env.server_env(env=xdg, home=tmp_path)["EMBEDDINGTON_HOME"] == str(
        tmp_path / "xdg" / "embeddington"
    )


def test_server_env_makes_a_relative_state_dir_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    got = mcp_env.server_env(env={"EMBEDDINGTON_HOME": "state"}, home=tmp_path / "home")
    assert got["EMBEDDINGTON_HOME"] == str(tmp_path / "state")


def test_server_env_defaults_to_the_process_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "elsewhere"))
    assert mcp_env.server_env()["EMBEDDINGTON_HOME"] == str(tmp_path / "elsewhere")


def test_an_env_whose_setup_was_cut_off_before_pip_arrived_is_finished(tmp_path):
    """Creating an environment puts its python there first and pip last. A real run: the
    cut-off environment, then the same call again, which must be able to repair it."""
    (tmp_path / "mcp").mkdir()
    (tmp_path / "mcp" / "requirements.txt").write_text("")
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").symlink_to(sys.executable)
    env = tmp_path / mcp_env.MCP_ENV_DIR
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env)], check=True)
    kept = env / "keep.txt"
    kept.write_text("someone's own file")

    assert mcp_env.ensure_mcp_env(runner.run, tmp_path) == "synced"

    pip = runner.run([str(mcp_env.mcp_python(tmp_path)), "-P", "-m", "pip", "--version"])
    assert pip.rc == 0 and str(env) in pip.out
    assert kept.read_text() == "someone's own file"


def test_an_install_that_fails_for_another_reason_is_not_tried_twice(tmp_path):
    py = tmp_path / ".mcp-venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("")
    run = FakeRun([RunResult(1, "", "ERROR: No matching distribution found for fastmcp")])
    assert mcp_env.ensure_mcp_env(run, tmp_path) == "failed"
    assert len(run.calls) == 1


def test_only_claude_on_windows_waits_shorter_for_the_databases():
    """On a Mac and inside Linux nothing has to start first, so the server's own time stays."""
    assert mcp_env.LIMITED_ENV == {"EMBEDDINGTON_LIMITED_MODE": "1"}
