"""smoke_test_server: the real MCP handshake, run through the injected runner."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from installer import claude_step, mcp_clients, mcp_env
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
    assert status == "handshake-timeout" and "5s" in detail


def test_a_handshake_timeout_has_its_own_words():
    """Not verify's "never exited when its input closed": the handshake never answered."""
    err = claude_step.mcp_verification_error(
        "handshake-timeout", "no answer after 60s", repo_root=Path("/opt/emb")
    )
    assert err.code == "EMB-52"
    assert "handshake" in err.friendly
    assert "input closed" not in err.fix and "mcp_smoke.py" in err.fix


def test_registration_parses_real_claude_output():
    text = (Path(__file__).parent / "fixtures" / "claude_mcp_get.txt").read_text()
    got = claude_step.registration(FakeRun([RunResult(0, text, "")]))
    assert got[:2] == (
        "/home/user/embeddington/.mcp-venv/bin/python",
        "/home/user/embeddington/mcp/server.py",
    )


def test_registration_reads_the_environment_it_was_made_with():
    text = (Path(__file__).parent / "fixtures" / "claude_mcp_get_env.txt").read_text()
    got = claude_step.registration(FakeRun([RunResult(0, text, "")]))
    assert got.env == {
        "EMBEDDINGTON_LIMITED_MODE": "1",
        "EMBEDDINGTON_HOME": "/home/user/a state = dir",
    }
    assert got.args == "/home/user/embeddington/mcp/server.py"


def test_registration_keeps_a_path_with_spaces_whole():
    text = "x:\n  Command: /a b/python\n  Args: /my clone/mcp/server.py\n"
    assert claude_step.registration(FakeRun([RunResult(0, text, "")]))[:2] == (
        "/a b/python",
        "/my clone/mcp/server.py",
    )


def test_registration_none_when_absent_or_no_claude():
    assert claude_step.registration(FakeRun([RunResult(1, "", "no")])) is None
    assert claude_step.registration(FakeRun([RunResult(127, "", "nf")])) is None
    assert claude_step.registration(FakeRun([RunResult(0, "Type: stdio\n", "")])) is None


@pytest.mark.parametrize(
    "says, connected",
    [
        ("✔ Connected", True),
        ("✓ Connected", True),
        ("✘ Failed to connect", False),
        ("✗ Failed to connect", False),
        # Claude Code only tries a server from a folder the person has trusted.
        ("- Not checked (folder not trusted; run `claude` here)", None),
        ("⏸ Pending approval", None),
        (None, None),
    ],
)
def test_registration_says_connected_only_when_claude_code_does(says, connected):
    text = "embeddington-local:\n" + (f"  Status: {says}\n" if says else "") + "  Command: /py\n"
    assert claude_step.registration(FakeRun([RunResult(0, text, "")])).connected is connected


def test_the_smoke_script_imports_only_stdlib_and_fastmcp():
    """It runs under .mcp-venv, where the installer package does not exist."""
    src = (Path(claude_step.__file__).parent / "mcp_smoke.py").read_text()
    assert "import installer" not in src and "from installer" not in src


def test_the_smoke_client_name_matches_what_the_recorder_ignores():
    src = (Path(claude_step.__file__).parent / "mcp_smoke.py").read_text()
    assert f'CLIENT_NAME = "{mcp_clients.SMOKE_CLIENT_NAME}"' in src


STUB = """
import os
from pathlib import Path
from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware

class Rec(Middleware):
    async def on_initialize(self, context, call_next):
        result = await call_next(context)
        p = context.message.params
        info = getattr(p, "client_info", None) or getattr(p, "clientInfo", None)
        Path(os.environ["STUB_OUT"]).write_text(info.name)
        return result

mcp = FastMCP("stub")
mcp.add_middleware(Rec())

@mcp.tool
def ping() -> str:
    return "pong"

mcp.tool(name="limited_" + os.environ.get("EMBEDDINGTON_LIMITED_MODE", "unset"))(lambda: "x")

if __name__ == "__main__":
    mcp.run()
"""


def _run_real_smoke(tmp_path):
    pytest.importorskip("fastmcp")
    server = tmp_path / "mcp" / "server.py"
    server.parent.mkdir()
    server.write_text(STUB)
    out = tmp_path / "client_name.txt"
    script = Path(claude_step.__file__).parent / "mcp_smoke.py"
    env = {**os.environ, **mcp_env.LIMITED_ENV, "STUB_OUT": str(out)}
    res = subprocess.run(
        [sys.executable, str(script), str(server)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return res, out


def test_the_real_script_lists_tools_and_the_env_reaches_the_server(tmp_path):
    res, _ = _run_real_smoke(tmp_path)
    assert res.returncode == 0, res.stderr
    tools = json.loads(res.stdout.strip().splitlines()[-1])["tools"]
    assert tools == sorted(["ping", "limited_1"])


def test_the_real_script_identifies_itself_as_the_smoke_client(tmp_path):
    res, out = _run_real_smoke(tmp_path)
    assert res.returncode == 0, res.stderr
    assert out.read_text() == mcp_clients.SMOKE_CLIENT_NAME
