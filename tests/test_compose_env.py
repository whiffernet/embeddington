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


def _arango_service(consumer, extra_env):
    """The arango service as `docker compose config` resolves it, parsed and never printed."""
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
    return json.loads(result.stdout)["services"]["arango"]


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
