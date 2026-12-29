"""The Arango container gets its root password from consumer/.env, never from the shell.

Issue 193: the compose file used to set the password by interpolation,
``ARANGO_ROOT_PASSWORD=${ARANGO_ROOT_PASSWORD:?...}``. Compose interpolation prefers the
calling process's environment over ``.env``, so a shell that exported a different value
initialized the store with it, while everything else read consumer/.env and got HTTP 401.
An ``env_file`` value is never overridden by the shell, so that is where the password
comes from now.

These tests ask the real compose CLI (``docker compose config``, which needs no daemon)
how it resolves the arango service, in a temporary copy of the consumer layout. Every
value is a fake CANARY string, the subprocess gets an explicit environment (so this host's
own exported password never reaches it), and the resolved config, which holds the values,
is only ever parsed, never printed.
"""

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

_CONSUMER = Path(__file__).resolve().parents[1] / "consumer"
_FILE_VALUE = "CANARY-file-value"
_SHELL_VALUE = "CANARY-shell-value"


def _base_env():
    """The bare minimum the docker CLI needs to find its compose plugin; nothing secret."""
    return {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}


def _compose_cli_present():
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "compose", "version"],
            env=_base_env(),
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


pytestmark = pytest.mark.skipif(
    not _compose_cli_present(), reason="the docker compose CLI isn't installed here"
)


@pytest.fixture
def layout(tmp_path):
    """A copy of consumer/'s compose layout whose .env holds only fake values."""
    consumer = tmp_path / "consumer"
    consumer.mkdir()
    shutil.copy(_CONSUMER / "docker-compose.yml", consumer / "docker-compose.yml")
    shutil.copytree(_CONSUMER / "embed", consumer / "embed")
    (consumer / ".env").write_text(f"ARANGO_ROOT_PASSWORD={_FILE_VALUE}\nARANGO_MEMORY_CAP=2G\n")
    return consumer


def _services(consumer, extra_env):
    """The services as `docker compose config` resolves them, parsed and never printed."""
    result = subprocess.run(
        ["docker", "compose", "config", "--format", "json"],
        cwd=consumer,
        env={**_base_env(), **extra_env},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        said = result.stderr.replace(_FILE_VALUE, "***").replace(_SHELL_VALUE, "***")
        pytest.fail(f"docker compose config exited {result.returncode}: {said[-500:]}")
    return json.loads(result.stdout)["services"]


def _arango_service(consumer, extra_env):
    """The arango service as `docker compose config` resolves it."""
    return _services(consumer, extra_env)["arango"]


def test_an_exported_password_does_not_reach_the_arango_container(layout):
    arango = _arango_service(layout, {"ARANGO_ROOT_PASSWORD": _SHELL_VALUE})
    value = arango["environment"]["ARANGO_ROOT_PASSWORD"]
    assert value != _SHELL_VALUE, "the shell's export reached the container"
    assert value == _FILE_VALUE


def test_without_an_export_the_password_comes_from_the_file(layout):
    arango = _arango_service(layout, {})
    assert arango["environment"]["ARANGO_ROOT_PASSWORD"] == _FILE_VALUE


def test_the_memory_cap_is_still_read_from_the_file(layout):
    arango = _arango_service(layout, {"ARANGO_ROOT_PASSWORD": _SHELL_VALUE})
    assert arango["environment"]["ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY"] == "2G"
    assert int(arango["mem_limit"]) == 2 * 1024**3


# --- Qdrant's key ------------------------------------------------------------------------

_KEY = "QDRANT__SERVICE__API_KEY"


def test_qdrant_gets_its_key_and_nobody_elses(layout):
    with (layout / ".env").open("a") as env:
        env.write(f"{_KEY}=CANARY-key\n")
    services = _services(layout, {})
    assert services["qdrant"]["environment"] == {_KEY: "CANARY-key"}  # not Arango's password
    assert _KEY not in (services["embed"].get("environment") or {})


def test_without_a_key_qdrant_gets_none_rather_than_a_blank_one(layout):
    """The update that brings the key in is still run by the old code, which makes none. Qdrant
    would take a blank key for one nobody has, and refuse everybody."""
    given = _services(layout, {})["qdrant"].get("environment") or {}
    assert given.get(_KEY) is None


# --- the arango container refuses an empty or missing password (issue 193) ---------------
# env_file has no fail-fast: an empty ARANGO_ROOT_PASSWORD= reaches the container as an
# empty string, and Arango would create a store whose root password is empty. A guard in
# front of the image's entrypoint stops the container first. It reads the value inside the
# container ($$ in the compose file), so a host export can't fill it in.
#
# No container is started: the resolved entrypoint and command run under the host's sh,
# with the image's /entrypoint.sh swapped for a stub that records its arguments, and with
# only the environment compose resolved for the container.


def _run_guard(consumer, tmp_path, env_body, exported=None):
    """Run the arango service's resolved entrypoint + command against a stub entrypoint.

    Returns:
        (completed process, the stub's recorded arguments or None if it never ran,
        the resolved entrypoint).
    """
    (consumer / ".env").write_text(env_body)
    extra = {} if exported is None else {"ARANGO_ROOT_PASSWORD": exported}
    arango = _arango_service(consumer, extra)
    entrypoint, command = arango.get("entrypoint"), arango.get("command")
    assert entrypoint, "the arango service has no entrypoint guard"
    assert command == ["arangod"], "the guard must hand the image its own command, arangod"
    assert any("exec /entrypoint.sh" in part for part in entrypoint), (
        "the guard must exec the image's own /entrypoint.sh"
    )

    marker = tmp_path / "stub-ran-with"
    stub = tmp_path / "stub-entrypoint.sh"
    stub.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {shlex.quote(str(marker))}\n")
    stub.chmod(0o755)
    # `docker compose config` keeps each $$ escape, so its output is still a valid compose
    # file; compose turns $$ into $ when it creates the container. Do the same here.
    runtime = [part.replace("$$", "$") for part in entrypoint]
    argv = [part.replace("/entrypoint.sh", shlex.quote(str(stub))) for part in runtime]

    # The container's environment as compose resolved it; nothing from this process.
    container_env = {k: v for k, v in arango["environment"].items() if v is not None}
    result = subprocess.run(
        [*argv, *command],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **container_env},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    ran_with = marker.read_text().splitlines() if marker.exists() else None
    return result, ran_with, entrypoint


def _assert_refused(result, ran_with):
    assert result.returncode != 0
    assert ran_with is None, "the image's entrypoint ran without a password"
    said = result.stderr.strip().splitlines()
    assert len(said) == 1 and "ARANGO_ROOT_PASSWORD is empty or unset" in said[0]
    assert "CANARY" not in result.stderr + result.stdout


def test_the_guard_stops_the_container_when_the_password_is_empty(layout, tmp_path):
    result, ran_with, _ = _run_guard(
        layout, tmp_path, "ARANGO_ROOT_PASSWORD=\nARANGO_MEMORY_CAP=2G\n"
    )
    _assert_refused(result, ran_with)


def test_the_guard_stops_the_container_when_the_password_is_unset(layout, tmp_path):
    result, ran_with, _ = _run_guard(layout, tmp_path, "ARANGO_MEMORY_CAP=2G\n")
    _assert_refused(result, ran_with)


def test_an_exported_password_does_not_rescue_an_empty_file_value(layout, tmp_path):
    result, ran_with, entrypoint = _run_guard(
        layout, tmp_path, "ARANGO_ROOT_PASSWORD=\nARANGO_MEMORY_CAP=2G\n", exported=_SHELL_VALUE
    )
    _assert_refused(result, ran_with)
    assert _SHELL_VALUE not in json.dumps(entrypoint), "compose filled the guard in from the host"


def test_the_guard_runs_the_images_entrypoint_with_arangod_when_set(layout, tmp_path):
    body = f"ARANGO_ROOT_PASSWORD={_FILE_VALUE}\nARANGO_MEMORY_CAP=2G\n"
    result, ran_with, _ = _run_guard(layout, tmp_path, body, exported=_SHELL_VALUE)
    assert result.returncode == 0
    assert ran_with == ["arangod"]


# --- who can connect ----------------------------------------------------------------------
# Qdrant and the search model have no login, so by default the ports answer this computer
# only. EMBEDDINGTON_BIND_ADDRESS=0.0.0.0 in .env opens them.

_PORTS = {"6333", "6334", "8529", "8100"}


def _listens_on(consumer, line=None):
    """{published port: host address} with ``line`` added to .env."""
    if line is not None:
        with open(consumer / ".env", "a") as handle:
            handle.write(line + "\n")
    ports = [p for svc in _services(consumer, {}).values() for p in svc.get("ports", [])]
    return {p["published"]: p.get("host_ip") for p in ports}


@pytest.mark.parametrize(
    "line", [None, "EMBEDDINGTON_BIND_ADDRESS=", "EMBEDDINGTON_BIND_ADDRESS=127.0.0.1"]
)
def test_only_this_computer_can_connect_by_default(layout, line):
    """A blank value stays closed too: a slip in .env must never open the stores."""
    assert _listens_on(layout, line) == dict.fromkeys(_PORTS, "127.0.0.1")


def test_one_line_in_the_env_file_lets_other_computers_connect(layout):
    assert _listens_on(layout, "EMBEDDINGTON_BIND_ADDRESS=0.0.0.0") == dict.fromkeys(
        _PORTS, "0.0.0.0"
    )
