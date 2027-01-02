"""Shared fakes for installer tests. No real subprocess/network/docker anywhere."""

import builtins
import gc
import io
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from installer import cli, launchd, port_owner, runner, windows_side
from installer.engine import context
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
def _no_real_apps(monkeypatch):
    """The folders in /Applications aren't looked through on the computer that runs the tests."""
    monkeypatch.setattr("installer.docker_case._in_a_subfolder", lambda _folder, _app: False)


@pytest.fixture(autouse=True)
def _not_on_wsl2(monkeypatch):
    """The tests go alike on a developer's WSL2, where a schedule would ask the real Windows."""
    monkeypatch.setattr(
        context, "this_platform", lambda: "darwin" if sys.platform == "darwin" else "linux"
    )


@pytest.fixture(autouse=True)
def _windows_may_answer():
    """That Windows didn't answer in one test isn't remembered in the next."""
    windows_side.forget()


def without_windows(run):
    """``run`` on a WSL2 from which no Windows program can be started."""

    def asked(cmd, **how):
        if cmd[0] == "wslpath" or cmd[0].endswith("powershell.exe"):
            return RunResult(127, "", f"command not found: {cmd[0]}")
        return run(cmd, **how)

    return asked


@pytest.fixture(autouse=True)
def ctrl_c():
    """What this process does on Ctrl-C stays as it was: a stopped command changes it."""
    before = signal.getsignal(signal.SIGINT)
    yield
    if signal.getsignal(signal.SIGINT) is not before:
        signal.signal(signal.SIGINT, before)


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

    No program starts, no folder is deleted, nothing outside tmp_path is written, made, changed,
    removed or replaced, this process isn't replaced, the real steps can't be built, and the
    clone is one in tmp_path. The stores' ports are closed by the guard for all tests.
    """
    # A temporary folder that an earlier test let go of is deleted whenever Python gets to it: now,
    # so that it doesn't count as something this test did.
    gc.collect()
    reached = []
    inside = tmp_path.resolve()

    def refuse(name):
        def refused(*args, **_kwargs):
            reached.append(f"{name}{args}")
            raise AssertionError(f"a test reached the real {name}")

        return refused

    def outside(path):
        if isinstance(path, int) or path == os.devnull:  # a number: judged when it was opened
            return False
        place = Path(os.fsdecode(path)).resolve()
        # Python and pytest keep the modules they compile in `__pycache__`, whenever they load one.
        return not place.is_relative_to(inside) and "__pycache__" not in place.parts

    def only_inside(name, changed=slice(1)):
        """Guard ``os.<name>``; ``changed`` says which of its arguments are the paths it changes."""
        real = getattr(os, name)

        def guarded(*args, **how):
            # A path relative to an open folder can't be judged, so it isn't allowed either.
            unclear = set(how) - {"mode", "follow_symlinks"}
            if unclear or any(outside(path) for path in args[changed]):
                refuse(f"os.{name}")(*args, *how.items())
            return real(*args, **how)

        monkeypatch.setattr(os, name, guarded)

    real_open, real_os_open = open, os.open
    writes = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

    def guarded_open(file, mode="r", *args, **how):
        if set(mode) & set("wax+") and outside(file):
            refuse("open")(file, mode)
        return real_open(file, mode, *args, **how)

    def guarded_os_open(path, flags, *args, **how):
        if flags & writes and ("dir_fd" in how or outside(path)):
            refuse("os.open")(path, flags)
        return real_os_open(path, flags, *args, **how)

    no_program = refuse("subprocess.Popen")
    monkeypatch.setattr(subprocess.Popen, "__init__", lambda _self, *args, **_: no_program(*args))
    monkeypatch.setattr(shutil, "rmtree", refuse("shutil.rmtree"))
    for name in ("execv", "execve", "execvp", "execvpe", "system", "posix_spawn", "posix_spawnp"):
        monkeypatch.setattr(os, name, refuse(f"os.{name}"))
    for name in ("remove", "unlink", "rmdir", "mkdir", "chmod", "truncate"):
        only_inside(name)
    for name in ("rename", "replace"):
        only_inside(name, slice(2))
    for name in ("link", "symlink"):
        only_inside(name, slice(1, 2))
    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)  # `pathlib` and `tempfile` use this one
    monkeypatch.setattr(os, "open", guarded_os_open)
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

    def __call__(
        self,
        cmd,
        *,
        cwd=None,
        env=None,
        timeout=None,
        stream=False,
        stdin_devnull=False,
        own_session=False,
        errors=None,
        among=None,
    ):
        self.calls.append(
            {
                "cmd": list(cmd),
                "cwd": cwd,
                "env": env,
                "stream": stream,
                "stdin_devnull": stdin_devnull,
                "timeout": timeout,
                "own_session": own_session,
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


class Hangs:
    """A ``run`` under which some programs never end: with a limit they run out of it at once.

    Attributes:
        hung: What hangs: a program and its subcommands, such as ``"docker stats"``.
        calls: The commands that were started, with their limit and whether each led a
            session of its own.
    """

    def __init__(self, run, *hung):
        self.run = run
        self.hung = hung
        self.calls = []

    def __call__(self, cmd, *, timeout=None, own_session=False, **how):
        self.calls.append((" ".join(map(str, cmd)), timeout, own_session))
        if any(f"{self.calls[-1][0]} ".startswith(f"{name} ") for name in self.hung):
            assert timeout is not None, f"{self.calls[-1][0]} would hang for good"
            raise subprocess.TimeoutExpired(cmd, timeout)
        return self.run(cmd, timeout=timeout, own_session=own_session, **how)


class StoreWire:
    """The stores' real client libraries, with their servers played here. No socket is opened.

    Attributes:
        hung: Which of the two never answers (``"Qdrant"``, ``"ArangoDB"``, or only its
            ``"ArangoDB queries"``); it runs out at once.
        asked: Each request, in order: which store, and how many seconds it may take.
    """

    def __init__(self, monkeypatch, *hung):
        import httpx
        from urllib3.connectionpool import HTTPConnectionPool
        from urllib3.exceptions import ReadTimeoutError
        from urllib3.response import HTTPResponse

        self.hung = set(hung)
        self.asked = []

        def qdrant(_client, request, **_how):
            limit = request.extensions["timeout"]["read"]
            self.asked.append(("Qdrant", limit))
            if "Qdrant" in self.hung:
                raise httpx.ReadTimeout("timed out", request=request)
            found = {"exists": True, "count": 3}
            doc = {"result": found, "status": "ok", "time": 0.0, "version": "1.16.0"}
            return httpx.Response(200, json=doc, request=request)

        def arango(pool, _conn, method, url, **how):
            limit = how["timeout"].read_timeout
            self.asked.append(("ArangoDB", limit))
            if "ArangoDB" in self.hung or (method == "POST" and "ArangoDB queries" in self.hung):
                raise ReadTimeoutError(pool, url, "Read timed out.")
            names = ("entities_v2", "relationships_v2", "entities_v3", "relationships_v3")
            rows = [{"name": n, "status": 3, "type": 2, "isSystem": False} for n in names]
            doc = {"result": rows, "count": 2, "hasMore": False, "error": False, "code": 200}
            if method == "POST":  # a query: its rows are label and count
                doc["result"] = [["tool", 2]]
            body = io.BytesIO(json.dumps(doc).encode())
            return HTTPResponse(body, status=200, preload_content=False)

        monkeypatch.setattr(httpx.Client, "send", qdrant)
        monkeypatch.setattr(HTTPConnectionPool, "_make_request", arango)
        monkeypatch.setattr("time.sleep", lambda _seconds: None)  # between the library's tries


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
