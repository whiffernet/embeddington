"""smoke_test_server: the real MCP handshake, run through the injected runner."""

import json
import subprocess
from pathlib import Path

from installer import claude_step, mcp_env
from installer.runner import RunResult
from tests.installer.conftest import FakeRun

ALL = list(claude_step.EXPECTED_TOOLS)


def _out(names):
    return RunResult(0, json.dumps({"tools": sorted(names)}), "")


def test_expected_tools_are_the_documented_eight():
    assert claude_step.EXPECTED_TOOLS == (
        "enrich",
        "vector_search",
        "kg_find_entities",
        "kg_get_entity",
        "kg_neighbors",
        "kg_path",
        "kg_schema",
        "embeddington_status",
    )


def test_smoke_runs_mcp_env_python_with_limited_env(tmp_path):
    run = FakeRun([_out(ALL)])
    claude_step.smoke_test_server(run, tmp_path)
    call = run.calls[0]
    assert call["cmd"] == [
        str(mcp_env.mcp_python(tmp_path)),
        str(tmp_path / "installer" / "mcp_smoke.py"),
        str(tmp_path / "mcp" / "server.py"),
    ]
    assert call["env"]["EMBEDDINGTON_LIMITED_MODE"] == "1"
    assert call["cwd"] == tmp_path


def test_smoke_ok_when_all_expected_tools_listed(tmp_path):
    assert claude_step.smoke_test_server(FakeRun([_out(ALL)]), tmp_path) == ("ok", "")


def test_smoke_names_missing_tools(tmp_path):
    names = [n for n in ALL if n != "embeddington_status"]
    assert claude_step.smoke_test_server(FakeRun([_out(names)]), tmp_path) == (
        "missing-tools",
        "embeddington_status",
    )


def test_smoke_failure_carries_stderr_tail(tmp_path):
    err = "one\ntwo\nthree\nfour\n"
    status, detail = claude_step.smoke_test_server(FakeRun([RunResult(1, "", err)]), tmp_path)
    assert status == "failed"
    assert detail == "two\nthree\nfour"


def test_smoke_unparseable_output_is_failed(tmp_path):
    status, _ = claude_step.smoke_test_server(FakeRun([RunResult(0, "not json", "")]), tmp_path)
    assert status == "failed"


def test_smoke_timeout_is_a_result_not_a_crash(tmp_path):
    def hung(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 5)

    status, detail = claude_step.smoke_test_server(hung, tmp_path, timeout=5)
    assert status == "timeout" and "5s" in detail


def test_registered_command_parses_real_claude_output():
    text = (Path(__file__).parent / "fixtures" / "claude_mcp_get.txt").read_text()
    got = claude_step.registered_command(FakeRun([RunResult(0, text, "")]))
    assert got == [
        "/home/user/embeddington/.mcp-venv/bin/python",
        "/home/user/embeddington/mcp/server.py",
    ]


def test_registered_command_keeps_a_path_with_spaces_whole():
    text = "x:\n  Command: /a b/python\n  Args: /my clone/mcp/server.py\n"
    assert claude_step.registered_command(FakeRun([RunResult(0, text, "")])) == [
        "/a b/python",
        "/my clone/mcp/server.py",
    ]


def test_registered_command_none_when_absent_or_no_claude():
    assert claude_step.registered_command(FakeRun([RunResult(1, "", "no")])) is None
    assert claude_step.registered_command(FakeRun([RunResult(127, "", "nf")])) is None
    assert claude_step.registered_command(FakeRun([RunResult(0, "Type: stdio\n", "")])) is None


def test_the_smoke_script_imports_only_stdlib_and_fastmcp():
    """It runs under .mcp-venv, where the installer package does not exist."""
    src = (Path(claude_step.__file__).parent / "mcp_smoke.py").read_text()
    assert "import installer" not in src and "from installer" not in src
