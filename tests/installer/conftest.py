"""Shared fakes for installer tests. No real subprocess/network/docker anywhere."""

import os
import plistlib
import shutil
import subprocess
from pathlib import Path

import pytest

from installer import cli, launchd, port_owner, runner
from installer.runner import RunResult


@pytest.fixture(autouse=True)
def _state_dir_in_tmp(tmp_path, monkeypatch):
    """Point the state dir at tmp_path for every installer test.

    Production code resolves it from the process environment (EMBEDDINGTON_HOME, else
    XDG_DATA_HOME, else ~/.local/share/embeddington). A test that forgets to inject one
    would otherwise read, or write, the real state dir. A test that needs a different
    resolution sets or deletes the variables itself.
    """
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path))


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    """The ownership check's waits between tries, recorded instead of slept."""
    slept = []
    monkeypatch.setattr(port_owner, "_pause", slept.append)
    return slept


@pytest.fixture(autouse=True)
def posts(monkeypatch):
    """What was posted, as (url, document, timeout). Nothing listens, so no test reaches a port."""
    sent = []

    def refuse(url, document, timeout=5):
        sent.append((url, document, timeout))
        raise ConnectionRefusedError(f"connection refused: {url}")

    monkeypatch.setattr(runner, "http_post", refuse, raising=False)
    return sent


@pytest.fixture
def nothing_real(tmp_path, monkeypatch):
    """For a test that goes through an uninstall: whatever it gets wrong, nothing real happens.

    No program starts, no folder is deleted, no file outside tmp_path is removed or replaced,
    this process isn't replaced, the real steps can't be built, and the clone is one in tmp_path.
    The stores' ports are closed by the guard for all tests.
    """
    reached = []
    inside = tmp_path.resolve()

    def refuse(name):
        def refused(*args, **_kwargs):
            reached.append(f"{name}{args}")
            raise AssertionError(f"a test reached the real {name}")

        return refused

    def only_inside(name, real):
        def guarded(*paths, **how):
            # A path relative to an open folder can't be judged, so it isn't allowed either.
            if how or not all(Path(p).resolve().is_relative_to(inside) for p in paths):
                refuse(name)(*paths, *how.items())
            return real(*paths)

        return guarded

    no_program = refuse("subprocess.Popen")
    monkeypatch.setattr(subprocess.Popen, "__init__", lambda _self, *args, **_: no_program(*args))
    monkeypatch.setattr(shutil, "rmtree", refuse("shutil.rmtree"))
    for name in ("execv", "execve", "execvp", "execvpe", "system", "posix_spawn", "posix_spawnp"):
        monkeypatch.setattr(os, name, refuse(f"os.{name}"))
    for name in ("remove", "unlink", "rmdir", "rename", "replace"):
        monkeypatch.setattr(os, name, only_inside(f"os.{name}", getattr(os, name)))
    monkeypatch.setattr(runner, "run", refuse("runner.run"))
    monkeypatch.setattr(cli, "_production_deps", refuse("cli._production_deps"))
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path / "repo")
    yield reached
    assert reached == []


class FakeRun:
    """Records commands; replies from a queue of RunResults (default rc=0)."""

    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [])

    def __call__(self, cmd, *, cwd=None, env=None, timeout=None, stream=False, stdin_devnull=False):
        self.calls.append(
            {
                "cmd": list(cmd),
                "cwd": cwd,
                "env": env,
                "stream": stream,
                "stdin_devnull": stdin_devnull,
            }
        )
        if self.results:
            return self.results.pop(0)
        return RunResult(0, "", "")


def write_agent(home, **keys):
    """Put an agent of ours under ``home``; ``keys`` add to or replace its keys."""
    path = launchd.agent_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    job = {"Label": launchd.LABEL, "StartCalendarInterval": {"Hour": 6, "Minute": 0}, **keys}
    path.write_bytes(plistlib.dumps(job))


class FakeHttp:
    """Maps url-substring -> (status, body); nothing listens at anything unmapped."""

    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.urls = []

    def __call__(self, url, timeout=5):
        self.urls.append(url)
        for fragment, reply in self.responses.items():
            if fragment in url:
                if isinstance(reply, Exception):
                    raise reply
                return reply
        raise ConnectionRefusedError(f"connection refused: {url}")


@pytest.fixture
def fake_run():
    return FakeRun()


@pytest.fixture
def fake_http():
    return FakeHttp()


def arango_error(status_code):
    """A real python-arango server error with this HTTP status, as the driver raises it."""
    from arango.exceptions import CollectionListError
    from arango.request import Request
    from arango.response import Response

    resp = Response(
        method="get",
        url="http://fake/_api/collection",
        headers={},
        status_code=status_code,
        status_text="Error",
        raw_body="",
    )
    resp.error_code = 11 if status_code == 401 else 1
    resp.error_message = "not authorized to execute this request"
    return CollectionListError(resp, Request(method="get", endpoint="/_api/collection"))


def refusing_entity_count():
    """The real writer's entity_count() against a server that answers HTTP 401.

    The doctor counts entities with ``ArangoConsumerWriter.entity_count``; a wrong password
    makes its first request (``has_collection``) fail, and the count lets that propagate.
    """
    from consumer.writers import ArangoConsumerWriter

    class RefusingDb:
        def collection(self, _name):
            return object()

        def has_collection(self, _name):
            raise arango_error(401)

    return ArangoConsumerWriter(RefusingDb()).entity_count
