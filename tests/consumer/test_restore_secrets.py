"""The ArangoDB password stays off every command line, and out of every error.

A command line shows in the process list for as long as the tool runs, so `arangorestore`
and `arangodump` read the password from their input instead (issue #192). And an error's
text ends up in a log: `subprocess.run(check=True)` names the whole argv in its exception,
which the nightly job writes to ~/embeddington-update.log.
"""

import subprocess

import pytest

from consumer import restore_ops

PASSWORD = "correct-horse@battery-staple"


def _restore(tmp_path, password=PASSWORD):
    restore_ops.restore_arango_dump(
        "http://127.0.0.1:8529", "technology_kg", "root", password, tmp_path
    )


def _dump(tmp_path, password=PASSWORD):
    restore_ops.dump_arango_database(
        "http://127.0.0.1:8529", "technology_kg", "root", password, tmp_path / "out"
    )


BOTH = pytest.mark.parametrize("tool", [_restore, _dump])


@pytest.fixture
def docker(monkeypatch):
    """What was run, as (argv, the other arguments); `docker.answer` is what comes back."""

    class Docker(list):
        answer = (0, b"", b"")

    calls = Docker()

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, *calls.answer)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


@BOTH
def test_the_password_is_on_no_command_line_and_in_no_environment(docker, tmp_path, tool):
    tool(tmp_path)
    ((cmd, kwargs),) = docker
    assert not any("correct-horse" in part for part in cmd)
    assert "--server.password" not in cmd
    assert "-e" not in cmd and "--env-file" not in cmd  # `docker inspect` shows those
    assert "env" not in kwargs


@BOTH
def test_the_tool_reads_the_password_from_its_input(docker, tmp_path, tool):
    tool(tmp_path)
    ((cmd, kwargs),) = docker
    assert "-i" in cmd[: cmd.index(restore_ops.ARANGO_IMAGE)]  # docker passes the input on
    assert cmd[cmd.index("--configuration") + 1] == "/dev/stdin"
    lines = kwargs["input"].decode().splitlines()
    # A single @ would start the name of an environment variable.
    assert lines[lines.index("[server]") + 1] == "password = correct-horse@@battery-staple"


@BOTH
def test_the_tools_own_reason_reaches_the_error(docker, tmp_path, tool):
    """Without its default configuration the tool logs nowhere, and that one logs to stdout,
    which nobody read: a failed restore said "exited 1" and no more."""
    docker.answer = (1, b"", b"ERROR [775bd] Could not connect to endpoint")
    with pytest.raises(RuntimeError, match="exited 1") as exc:
        tool(tmp_path)
    assert "Could not connect to endpoint" in str(exc.value)
    config = docker[0][1]["input"].decode()
    assert "[log]\noutput = +\nlevel = warning\n" in config  # `+` is stderr


@BOTH
@pytest.mark.parametrize("echoed", [PASSWORD, PASSWORD.replace("@", "@@")])
def test_a_tool_that_echoes_the_password_is_scrubbed(docker, tmp_path, tool, echoed):
    docker.answer = (1, b"", f"bad password: {echoed}, sorry".encode())
    with pytest.raises(RuntimeError) as exc:
        tool(tmp_path)
    rendered = f"{exc.value}{exc.value!r}{exc.value.__cause__!r}"
    assert "correct-horse" not in rendered and "battery-staple" not in rendered
    assert f"bad password: {restore_ops.REDACTED}, sorry" in rendered


@BOTH
@pytest.mark.parametrize("password", [" abc", "abc ", "a\nlog.output = /x", "a\rb", "a\0b"])
def test_a_password_the_tool_would_misread_is_refused_before_anything_runs(
    docker, tmp_path, tool, password
):
    with pytest.raises(RuntimeError) as exc:
        tool(tmp_path, password)
    assert docker == []
    assert password not in str(exc.value) and "line break" in str(exc.value)


@BOTH
def test_no_password_at_all_is_passed_on_as_none(docker, tmp_path, tool):
    """A stack that asks for no login has an empty one."""
    tool(tmp_path, "")
    assert "[server]\npassword = \n" in docker[0][1]["input"].decode()


@pytest.mark.parametrize("structure_only", [False, True])
def test_a_restore_replaces_what_is_there(docker, tmp_path, structure_only):
    """It is a complete copy, so the old documents must not stay beside the new ones. That is
    the tool's default as well, but nothing here would notice if it changed (issue #118)."""
    restore_ops.restore_arango_dump(
        "http://127.0.0.1:8529", "db", "root", PASSWORD, tmp_path, import_data=not structure_only
    )
    cmd = docker[0][0]
    assert cmd[cmd.index("--overwrite") + 1] == "true"
