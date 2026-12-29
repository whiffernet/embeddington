"""Whether the stores on localhost are this install's own, asked before anything is written.

A tunnel to another server, or another project's container, answers on localhost exactly as
ours does. A Qdrant without a login ignores our key, so nothing else would stop an update
writing to it.
"""

import http.server
import json
import os
import subprocess
import threading
import urllib.error

import pytest

from installer import port_owner
from installer.errors import SetupError
from installer.runner import RunResult

OURS = "277dd552-e413-4fdf-97e6-31af38f21655"
THEIRS = "97eb2c4b-e44e-4b2c-b456-c7b20b3cec38"


def telemetry(ident):
    return json.dumps({"usage": None, "result": {"id": ident, "app": {}}, "status": "ok"})


def inside(ident):
    """What the container prints: the reply's headers, then its body."""
    return RunResult(0, f"HTTP/1.0 200 OK\r\ncontent-length: 425\r\n\r\n{telemetry(ident)}", "")


class Docker:
    """Answers `docker compose exec` from ``execs`` (the last one stays) and `ps`."""

    def __init__(self, *execs, services="qdrant\narango\nembed\n", ps_rc=0):
        self.execs, self.services, self.ps_rc, self.calls = list(execs), services, ps_rc, []

    def __call__(self, cmd, *, cwd=None, timeout=None, stdin_devnull=False, **_kw):
        self.calls.append((list(cmd), cwd, timeout, stdin_devnull))
        if cmd[:3] == ["docker", "compose", "ps"]:
            return RunResult(self.ps_rc, self.services, "")
        assert cmd[:3] == ["docker", "compose", "exec"], cmd
        reply = self.execs.pop(0) if len(self.execs) > 1 else self.execs[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


class Http:
    """``qdrant`` answers /telemetry and ``arango`` /_api/version; an exception is raised."""

    def __init__(self, qdrant=(200, telemetry(OURS)), arango=(401, "")):
        self.replies = {"/telemetry": qdrant, "/_api/version": arango}

    def __call__(self, url, timeout=5):
        reply = next(r for path, r in self.replies.items() if url.endswith(path))
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


NOT_RUNNING = RunResult(1, "", 'service "qdrant" is not running')
STARTING = RunResult(7, "", "connect: Connection refused")
NO_DOCKER = RunResult(127, "", "command not found: docker")


def test_this_installs_own_stores_pass(tmp_path):
    docker = Docker(inside(OURS))
    port_owner.require_ours(docker, Http(), tmp_path)
    ((cmd, cwd, timeout, no_stdin),) = docker.calls
    assert cmd[:5] == ["docker", "compose", "exec", "-T", "qdrant"]
    assert cwd == tmp_path / "consumer" and timeout and no_stdin


def test_another_qdrant_in_front_of_ours_is_refused(tmp_path):
    """On a Mac a tunnel on localhost can sit in front of our container's published port."""
    with pytest.raises(SetupError) as exc:
        port_owner.require_ours(Docker(inside(OURS)), Http((200, telemetry(THEIRS))), tmp_path)
    err = exc.value
    assert err.code == "EMB-24" and "6333" in err.friendly and "tunnel" in err.fix
    assert "force-baseline" not in err.friendly + err.fix


@pytest.mark.parametrize("reply", [(401, "Unauthorized"), (403, ""), (200, "<html>"), (404, "{}")])
def test_a_qdrant_that_answers_without_an_id_isnt_ours(tmp_path, reply):
    with pytest.raises(SetupError) as exc:
        port_owner.require_ours(Docker(inside(OURS)), Http(reply), tmp_path)
    assert exc.value.code == "EMB-24"


def test_a_qdrant_that_answers_while_ours_isnt_running_is_refused(tmp_path):
    docker = Docker(NOT_RUNNING, services="arango\n")
    with pytest.raises(SetupError) as exc:
        port_owner.require_ours(docker, Http(), tmp_path)
    assert exc.value.code == "EMB-24"


def test_a_server_that_answers_while_ours_is_still_starting_is_refused(tmp_path):
    """Compose calls our container running before its Qdrant listens. What answers on
    localhost in that moment is somebody else's: an update would have written into it."""
    with pytest.raises(SetupError) as exc:
        port_owner.require_ours(Docker(STARTING), Http(), tmp_path)
    assert exc.value.code == "EMB-24" and "isn't this install's" in exc.value.friendly


def test_ours_coming_up_between_the_two_reads_is_waited_for(tmp_path, pauses):
    port_owner.require_ours(Docker(STARTING, inside(OURS)), Http(), tmp_path)
    assert pauses and sum(pauses) < 10


def test_a_restart_between_the_two_reads_is_not_a_stranger(tmp_path):
    http = Http([(200, telemetry(THEIRS)), (200, telemetry(OURS))])
    port_owner.require_ours(Docker(inside(OURS)), http, tmp_path)


@pytest.mark.parametrize(
    "docker",
    [
        Docker(NO_DOCKER, ps_rc=127),
        Docker(subprocess.TimeoutExpired("docker", 15)),
        Docker(RunResult(1, "", "error while creating the exec")),
    ],
    ids=["no-docker", "hangs", "exec-fails"],
)
def test_when_it_cant_be_checked_nothing_is_written(tmp_path, docker):
    """A failed update can run again; a write into somebody else's data can't be taken back.
    It says it couldn't check, not that it found a stranger."""
    with pytest.raises(SetupError) as exc:
        port_owner.require_ours(docker, Http(), tmp_path)
    err = exc.value
    assert err.code == "EMB-24" and "couldn't check" in err.friendly
    assert "isn't this install's" not in err.friendly and "container runtime" in err.fix


@pytest.mark.parametrize("rc", [126, 127])
def test_a_running_container_without_bash_passes(tmp_path, rc):
    """Somebody's own Qdrant image: ours is running, and it can never answer the question."""
    port_owner.require_ours(Docker(RunResult(rc, "", "bash: not found")), Http(), tmp_path)


def test_a_qdrant_that_gives_no_id_on_either_side_passes(tmp_path):
    """One the user gave an API key, say: both sides refuse to answer alike."""
    docker = Docker(RunResult(0, "HTTP/1.0 401 Unauthorized\r\n\r\nno key", ""))
    port_owner.require_ours(docker, Http((401, "no key")), tmp_path)


@pytest.mark.parametrize(
    "refused", [ConnectionRefusedError(), urllib.error.URLError(ConnectionRefusedError())]
)
def test_a_store_that_isnt_there_is_left_to_the_steps_that_report_it(tmp_path, refused):
    docker = Docker(NOT_RUNNING, services="")
    port_owner.require_ours(docker, Http(refused, refused), tmp_path)
    assert docker.calls == []


NO_ANSWER = [
    TimeoutError("timed out"),
    urllib.error.URLError(TimeoutError("timed out")),
    ConnectionResetError(),
    OSError("no HTTP answer: BadStatusLine"),
]


@pytest.mark.parametrize("silence", NO_ANSWER, ids=["read", "connect", "reset", "not-http"])
@pytest.mark.parametrize("port", ["6333", "8529"])
def test_a_server_too_slow_to_say_who_it_is_isnt_taken_for_nobody(tmp_path, silence, port):
    """A tunnel over a slow line times out here, and takes the writes that follow all the same."""
    http = Http(qdrant=silence) if port == "6333" else Http(arango=silence)
    with pytest.raises(SetupError) as exc:
        port_owner.require_ours(Docker(inside(OURS)), http, tmp_path)
    err = exc.value
    assert err.code == "EMB-24" and port in err.friendly and "couldn't check" in err.friendly


@pytest.mark.parametrize("port", ["6333", "8529"])
def test_a_store_still_recovering_is_waited_for(tmp_path, pauses, port):
    """An update that recreates ArangoDB finds it dropping connections for a few seconds. The
    import's own retry waits 5 seconds for that, so this must wait longer, not refuse."""
    last = (200, telemetry(OURS)) if port == "6333" else (401, "")
    slow = [ConnectionResetError()] * 4 + [last]
    http = Http(qdrant=slow) if port == "6333" else Http(arango=slow)
    port_owner.require_ours(Docker(inside(OURS)), http, tmp_path)
    assert 5 < sum(pauses) < 15


def test_a_stranger_that_goes_quiet_is_still_a_stranger(tmp_path):
    http = Http([(200, telemetry(THEIRS)), ConnectionRefusedError()])
    with pytest.raises(SetupError) as exc:
        port_owner.require_ours(Docker(inside(OURS)), http, tmp_path)
    assert "isn't this install's" in exc.value.friendly


def test_an_arango_that_needs_no_login_isnt_ours(tmp_path):
    """Ours always asks for one, so our password proves nothing to a server without any."""
    with pytest.raises(SetupError) as exc:
        port_owner.require_ours(Docker(inside(OURS)), Http(arango=(200, "{}")), tmp_path)
    assert exc.value.code == "EMB-24" and "8529" in exc.value.friendly


@pytest.mark.parametrize("status", [404, 403, 503])
def test_an_arango_port_that_answers_otherwise_isnt_taken_for_ours(tmp_path, status):
    """Ours asks for a login (401). A web server there would be sent our password next."""
    with pytest.raises(SetupError) as exc:
        port_owner.require_ours(Docker(inside(OURS)), Http(arango=(status, "")), tmp_path)
    assert "8529" in exc.value.friendly and "couldn't check" in exc.value.friendly


# --- where it is asked: right before anything writes to the stores ----------------------


def test_every_install_and_update_asks_before_it_writes(monkeypatch, tmp_path):
    """`run_import` is where the installer, the repair and the nightly update write."""
    from types import SimpleNamespace

    from installer import cli

    imported = []
    monkeypatch.setattr(cli.import_step, "run_import", lambda *a, **k: imported.append((a, k)))
    monkeypatch.setattr(cli.runner, "http_get", Http((200, telemetry(THEIRS))))
    deps = cli._production_deps(tmp_path, SimpleNamespace(), Docker(inside(OURS)))
    with pytest.raises(SetupError) as exc:
        deps["run_import"]("console", tmp_path, "pw", repo="r")
    assert exc.value.code == "EMB-24" and imported == []

    monkeypatch.setattr(cli.runner, "http_get", Http())
    deps["run_import"]("console", tmp_path, "pw", repo="r")
    assert imported == [(("console", tmp_path, "pw"), {"repo": "r"})]


def test_the_question_says_when_our_qdrant_isnt_listening(tmp_path):
    """The real question, asked by a real bash of a port nothing listens on."""
    question = port_owner._ASK_INSIDE.replace("/6333", "/1")
    assert subprocess.run(["bash", "-c", question], capture_output=True).returncode == 7


@pytest.mark.parametrize("key", ["CANARY-key", None])
def test_the_question_inside_the_container_carries_its_own_key(key):
    """The real question, asked by a real bash. The key comes from the container, not from us."""
    asked = []

    class Telemetry(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append((self.path, self.headers.get("api-key")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(telemetry(OURS).encode())

        def log_message(self, *_args):
            pass

    env = {"PATH": os.environ["PATH"], **({"QDRANT__SERVICE__API_KEY": key} if key else {})}
    with http.server.HTTPServer(("127.0.0.1", 0), Telemetry) as server:
        threading.Thread(target=server.handle_request, daemon=True).start()
        question = port_owner._ASK_INSIDE.replace("/6333", f"/{server.server_port}")
        assert question != port_owner._ASK_INSIDE and "CANARY" not in question
        said = subprocess.run(["bash", "-c", question], capture_output=True, text=True, env=env)
    assert asked == [("/telemetry", key or "")]
    assert port_owner._telemetry_id(said.stdout.replace("\r\n", "\n").partition("\n\n")[2]) == OURS


def test_every_release_change_asks_before_it_connects(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from installer.engine import release_changes

    connected = []
    monkeypatch.setattr(release_changes, "connect", lambda ctx: connected.append(ctx) or "wiring")

    def ctx(host_id):
        http = Http((200, telemetry(host_id)))
        return SimpleNamespace(run=Docker(inside(OURS)), http_get=http, repo_root=tmp_path)

    with pytest.raises(SetupError) as exc:
        release_changes.wired(ctx(THEIRS))
    assert exc.value.code == "EMB-24" and connected == []
    assert release_changes.wired(ctx(OURS)) == "wiring"


def test_a_compose_that_never_answers_reads_as_couldnt_say(tmp_path):
    from installer import state

    seen = {}

    def hangs(cmd, *, timeout=None, **_kw):
        seen["timeout"] = timeout
        raise subprocess.TimeoutExpired(cmd, timeout)

    assert state.running_services(hangs, tmp_path) is None and seen["timeout"]
