"""The MCP server's own environment, .mcp-venv (issue #122)."""

from installer import mcp_env
from installer.runner import RunResult
from tests.installer.conftest import FakeRun


def _cmds(run):
    return [c["cmd"] for c in run.calls]


def test_ensure_creates_env_from_the_clone_venv_then_installs_requirements(tmp_path):
    run = FakeRun()
    assert mcp_env.ensure_mcp_env(run, tmp_path) == "created"
    assert _cmds(run) == [
        [str(tmp_path / ".venv/bin/python"), "-m", "venv", str(tmp_path / ".mcp-venv")],
        [
            str(tmp_path / ".mcp-venv/bin/python"),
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
        [str(tmp_path / ".mcp-venv/bin/python"), "-c", "import fastmcp"],
        [str(tmp_path / ".venv/bin/python"), "-c", "import fastmcp"],
    ]


def test_contract_constants(tmp_path):
    assert mcp_env.MCP_ENV_DIR == ".mcp-venv"
    assert mcp_env.LIMITED_ENV == {"EMBEDDINGTON_LIMITED_MODE": "1"}
    assert mcp_env.mcp_python(tmp_path) == tmp_path / ".mcp-venv" / "bin" / "python"
