"""Who can connect to the stores: the setting in consumer/.env, and what the containers do."""

import ast
import json
import re
import subprocess
from pathlib import Path

import pytest

from installer import network_access as net
from installer.runner import RunResult
from tests.installer.conftest import FakeRun


def _env(tmp_path, body=""):
    path = tmp_path / ".env"
    path.write_text("ARANGO_ROOT_PASSWORD=CANARYPASS\n" + body)
    return path


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("", None),
        ("EMBEDDINGTON_BIND_ADDRESS=\n", None),
        ("EMBEDDINGTON_BIND_ADDRESS=127.0.0.1\n", "off"),
        ("EMBEDDINGTON_BIND_ADDRESS=127.0.0.2\n", "off"),
        ("EMBEDDINGTON_BIND_ADDRESS=0.0.0.0\n", "on"),
        ("EMBEDDINGTON_BIND_ADDRESS=192.168.1.20\n", "on"),
        ("EMBEDDINGTON_BIND_ADDRESS=nonsense\n", "on"),
    ],
)
def test_setting_reads_the_env_file(tmp_path, body, expected):
    """Anything that isn't plainly this computer's own address counts as open."""
    assert net.setting(_env(tmp_path, body)) == expected


def test_setting_without_an_env_file_is_unset(tmp_path):
    assert net.setting(tmp_path / ".env") is None


_K = "EMBEDDINGTON_BIND_ADDRESS"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("", "127.0.0.1"),
        (f"{_K}=\n", "127.0.0.1"),
        (f"{_K}=0.0.0.0\n", "0.0.0.0"),
        (f"{_K}=192.168.1.20\n", "192.168.1.20"),
        # Compose would open the ports on each of these, where `setting` says closed.
        (f"export {_K}=0.0.0.0\n", "127.0.0.1"),
        (f"{_K} = 0.0.0.0\n", "127.0.0.1"),
        (f"  {_K}=0.0.0.0\n", "127.0.0.1"),
        (f"{_K}: 0.0.0.0\n", "127.0.0.1"),
        (f"{_K}=127.0.0.1\n{_K}=0.0.0.0\n", "127.0.0.1"),
        # ... and close them on this one, where it says open.
        (f"{_K}=0.0.0.0\n{_K}=127.0.0.1\n", "0.0.0.0"),
        # Not a plain address: `setting` says open, and the file's own line decides.
        (f'{_K}="0.0.0.0"\n', None),
        (f"{_K}=0.0.0.0 # open\n", None),
    ],
)
def test_compose_is_handed_the_address_the_setting_was_read_from(tmp_path, body, expected):
    """One reader: what embeddington says about the ports is what compose publishes."""
    env = net.compose_env({_K: "10.0.0.1", "PATH": "/bin"}, _env(tmp_path, body))
    assert env.get(_K) == expected and env["PATH"] == "/bin"
    if expected != "127.0.0.1":
        assert net.setting(_env(tmp_path, body)) == "on"


def _container(service, *addresses, port=6333):
    published = [
        {"URL": a, "TargetPort": port, "PublishedPort": port, "Protocol": "tcp"} for a in addresses
    ]
    # A port the image exposes but nothing publishes: compose lists it with no address.
    unpublished = {"URL": "", "TargetPort": 6334, "PublishedPort": 0, "Protocol": "tcp"}
    return {"Service": service, "State": "running", "Publishers": [*published, unpublished]}


def _answers(*containers, array=False):
    rows = json.dumps(list(containers)) if array else "\n".join(map(json.dumps, containers))
    return FakeRun([RunResult(0, rows + "\n", "")])


@pytest.mark.parametrize("array", [False, True])  # older compose prints one JSON array
@pytest.mark.parametrize(
    ("addresses", "expected"),
    [
        (["127.0.0.1"], False),
        (["127.0.0.1", "::1"], False),
        (["0.0.0.0", "::"], True),
        (["127.0.0.1", "0.0.0.0"], True),
        (["192.168.1.20"], True),
        ([""], True),
    ],
)
def test_open_to_network_reads_what_the_containers_publish(tmp_path, addresses, expected, array):
    run = _answers(_container("qdrant", *addresses), array=array)
    assert net.open_to_network(run, tmp_path) is expected
    assert run.calls[0]["cmd"] == ["docker", "compose", "ps", "--format", "json"]
    assert run.calls[0]["cwd"] == tmp_path


def test_one_open_container_is_enough(tmp_path):
    run = _answers(_container("qdrant", "127.0.0.1"), _container("arango", "0.0.0.0", port=8529))
    assert net.open_to_network(run, tmp_path) is True


@pytest.mark.parametrize(
    "result",
    [
        RunResult(1, "", "Cannot connect to the Docker daemon"),
        RunResult(0, "", ""),  # nothing runs
        RunResult(0, "[]\n", ""),
        RunResult(0, "not json\n", ""),
        RunResult(0, "[1, null]\n", ""),
        RunResult(0, json.dumps({"Service": "qdrant", "Publishers": None}) + "\n", ""),
        RunResult(0, json.dumps({"Service": "qdrant", "Publishers": [7]}) + "\n", ""),
    ],
)
def test_open_to_network_says_none_when_it_cannot_tell(tmp_path, result):
    assert net.open_to_network(FakeRun([result]), tmp_path) is None


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("docker", 20), OSError("gone")])
def test_open_to_network_never_raises(tmp_path, error):
    def run(cmd, **_kw):
        raise error

    assert net.open_to_network(run, tmp_path) is None


# ---- the notice -------------------------------------------------------------------------


def test_an_older_install_is_told_that_the_ports_closed(tmp_path):
    said = net.notice(_env(tmp_path), chosen=None, is_open=False)
    assert "Only this computer can connect" in said
    assert "embeddington settings set stack.network_access on" in said
    assert "embeddington settings set stack.network_access off" in said


def test_the_notice_waits_for_nobody_to_have_chosen(tmp_path):
    """A choice, either way, ends it; so does an install made after the change."""
    assert net.notice(_env(tmp_path), chosen="off", is_open=False) is None
    assert net.notice(_env(tmp_path), chosen="on", is_open=False) is None
    new = _env(tmp_path, "EMBEDDINGTON_BIND_ADDRESS=127.0.0.1\n")
    assert net.notice(new, chosen=None, is_open=False) is None


def test_no_install_no_notice(tmp_path):
    assert net.notice(tmp_path / ".env", chosen=None, is_open=None) is None


def test_the_notice_is_not_given_while_the_ports_are_still_open(tmp_path):
    """It would be false: the containers haven't been recreated yet."""
    assert net.notice(_env(tmp_path), chosen=None, is_open=True) is None


def test_the_notice_waits_until_the_containers_show_they_are_closed(tmp_path):
    """Down, they may still come back with the open ports they were made with."""
    assert net.notice(_env(tmp_path), chosen=None, is_open=None) is None


@pytest.mark.parametrize("body", ["", "EMBEDDINGTON_BIND_ADDRESS=127.0.0.1\n"])
def test_containers_that_are_still_open_are_named_with_the_fix(tmp_path, body):
    said = net.still_open(_env(tmp_path, body), is_open=True)
    assert "can still connect" in said and "embeddington start" in said


def test_still_open_says_nothing_when_that_is_the_setting_or_unknown(tmp_path):
    chosen = _env(tmp_path, "EMBEDDINGTON_BIND_ADDRESS=0.0.0.0\n")
    assert net.still_open(chosen, is_open=True) is None
    assert net.still_open(_env(tmp_path), is_open=False) is None
    assert net.still_open(_env(tmp_path), is_open=None) is None


# ---- our own tools ask the address the containers listen on -------------------------------


def test_our_own_tools_never_ask_localhost():
    """localhost can also mean ::1, where a tunnel to another server may answer instead."""
    root = Path(net.__file__).resolve().parents[1]
    asks = re.compile(r"http://localhost\b")
    code = [*root.glob("installer/**/*.py"), *root.glob("consumer/**/*.py"), root / "mcp/config.py"]
    found = [
        f"{path.relative_to(root)}: {node.value}"
        for path in code
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and asks.match(node.value)
    ]
    assert len(code) > 50 and found == []
