"""runner.run contract: a missing executable is a result, not an exception."""

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from installer import runner
from installer.release_choice import INDEX_URL
from installer.runner import http_post  # the real one; conftest puts a stand-in in its place


@pytest.fixture
def answering():
    """`answering(status, body, nap=0)`: a web server for one request; its url, what it was sent."""
    servers = []

    def start(status, body, nap=0):
        got = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):  # noqa: N802 -- http.server's name
                sent = self.rfile.read(int(self.headers["Content-Length"]))
                got.append((self.headers["Content-Type"], json.loads(sent)))
                time.sleep(nap)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), Handler)
        serving = threading.Thread(target=server.handle_request, daemon=True)
        servers.append((server, serving))
        serving.start()
        return f"http://127.0.0.1:{server.server_port}/embed", got

    yield start
    for server, serving in servers:
        serving.join(timeout=5)
        server.server_close()


def test_missing_executable_returns_rc_127_not_raise():
    result = runner.run(["definitely-not-a-real-binary-xyz"])
    assert result.rc == 127
    assert "command not found" in result.err


@pytest.mark.parametrize("own_session", [False, True])
def test_line_ends_as_the_program_wrote_them_when_asked_for(own_session):
    program = [sys.executable, "-c", "import os; os.write(1, b'a\\r\\nb\\rc\\n\\xe9')"]
    how = {"errors": "surrogateescape", "own_session": own_session}
    assert runner.run(program, **how).out == "a\nb\nc\n\udce9"
    assert runner.run(program, exact=True, **how).out == "a\r\nb\rc\n\udce9"


def test_missing_executable_streamed_also_returns_rc_127():
    result = runner.run(["definitely-not-a-real-binary-xyz"], stream=True)
    assert result.rc == 127


def test_stdin_devnull_gives_the_child_eof_instead_of_our_terminal():
    """A stdio server probe must not inherit the wizard's stdin — it would block on a
    request that never comes. With /dev/null the child reads EOF immediately."""
    result = runner.run(
        ["python3", "-c", "import sys; sys.exit(0 if sys.stdin.read() == '' else 1)"],
        stdin_devnull=True,
        timeout=15,
    )
    assert result.rc == 0


@pytest.mark.parametrize("own_session", [False, True])
def test_a_session_of_its_own_only_when_asked_for(own_session):
    """Without a terminal to its session, a program can't ask anything on /dev/tty."""
    program = "import os; print(os.getsid(0) == os.getpid())"
    result = runner.run([sys.executable, "-c", program], own_session=own_session, timeout=15)
    assert (result.rc, result.out.strip()) == (0, str(own_session))


@pytest.fixture
def helper(tmp_path):
    """A program that starts a stubborn helper and waits for it, and how to get the helper's pid."""
    note = tmp_path / "pid"
    inner = f"trap '' TERM; echo $$ > {note}.new; mv {note}.new {note}; exec sleep 60"

    def pid():
        deadline = time.monotonic() + 10
        while not note.exists():
            assert time.monotonic() < deadline, "the helper never started"
            time.sleep(0.01)
        return int(note.read_text())

    outer = f"trap 'echo > {note}.asked; exit' TERM; " + 'sh -c "$1" & wait'
    yield ["sh", "-c", outer, "sh", inner], pid
    if note.exists():
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(note.read_text()), signal.SIGKILL)


def gone(pid, within=5.0):
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


@pytest.mark.parametrize("left_by", [runner.TimeoutExpired, KeyboardInterrupt])
def test_what_the_program_started_ends_with_it(monkeypatch, tmp_path, helper, left_by):
    program, pid = helper
    waiting = subprocess.Popen.communicate

    def communicate(self, *args, timeout=None, **kwargs):
        pid()  # the helper runs by now
        if left_by is KeyboardInterrupt:
            raise KeyboardInterrupt
        return waiting(self, *args, timeout=timeout, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "communicate", communicate)
    with pytest.raises(left_by):
        runner.run(program, own_session=True, timeout=0.1)
    assert gone(pid())
    assert (tmp_path / "pid.asked").exists()  # the program itself could clean up first


@pytest.fixture
def signals(monkeypatch):
    """Every signal to a group, and whether the program's end had been taken note of by then."""
    sent, leaders, real = [], {}, os.killpg
    begin = runner._Leader.__init__

    def init(self, *args, **how):
        begin(self, *args, **how)
        leaders[self.pid] = self

    def killpg(group, signum):
        if signum:
            sent.append((signal.Signals(signum).name, leaders[group].returncode))
        real(group, signum)

    monkeypatch.setattr(runner._Leader, "__init__", init)
    monkeypatch.setattr(os, "killpg", killpg)
    return sent


def reading_in_a_thread(program, readings):
    """Start ``program`` as one of ``readings``; returns the thread and what it ended with."""
    ended = []

    def read():
        try:
            ended.append(runner.run(program, own_session=True, among=readings, timeout=60))
        except BaseException as exc:  # noqa: BLE001 - the test looks at it
            ended.append(exc)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    return thread, ended


@pytest.mark.parametrize("now", [False, True])
def test_readings_end_with_all_they_started_and_no_other_starts(tmp_path, helper, signals, now):
    program, pid = helper
    readings, others = runner.Readings(), runner.Readings()
    thread, ended = reading_in_a_thread(program, readings)
    pid()  # the helper runs, and it doesn't listen
    readings.end(now=now)
    readings.end(now=now)
    thread.join(15)
    assert not thread.is_alive() and [type(end) for end in ended] == [runner.Left]
    assert gone(pid())
    assert (tmp_path / "pid.asked").exists() is not now
    # No number is used once the program's end was taken note of: it may be a stranger's by then.
    assert {noted for _name, noted in signals} == {None}
    assert [name for name, _noted in signals][0] == ("SIGKILL" if now else "SIGTERM")
    sent = len(signals)
    with pytest.raises(runner.Left):
        runner.run(["touch", str(tmp_path / "late")], own_session=True, among=readings)
    assert not (tmp_path / "late").exists()
    for how in ({"among": others}, {}):
        assert runner.run(["echo", "on"], own_session=True, **how).out == "on\n"
    assert len(signals) == sent


def test_readings_that_end_while_one_is_starting_end_that_one_too(monkeypatch, helper):
    program, pid = helper
    readings, begin = runner.Readings(), runner._Leader.__init__

    def init(self, *args, **how):
        begin(self, *args, **how)
        pid()
        readings.end()  # it runs, and isn't among them yet

    monkeypatch.setattr(runner._Leader, "__init__", init)
    with pytest.raises(runner.Left):
        runner.run(program, own_session=True, among=readings, timeout=5)
    assert gone(pid())


def test_what_ignores_the_request_to_end_is_killed_within_two_seconds():
    """The app promises to be gone within three; the tests with a real terminal allow far more."""
    assert 0 < runner._GRACE <= 2


def test_a_helper_that_holds_no_pipe_ends_too(helper):
    """Nothing keeps the reading waiting once the program is gone, but its helper lives on."""
    (*start, outer, name, inner), pid = helper
    program = [*start, outer.replace("& wait", ">/dev/null 2>&1 & wait"), name, inner]
    readings = runner.Readings()
    thread, ended = reading_in_a_thread(program, readings)
    pid()
    readings.end()
    thread.join(15)
    assert [type(end) for end in ended] == [runner.Left]
    assert gone(pid())


def test_a_program_that_is_over_is_never_signalled(signals):
    readings = runner.Readings()
    assert runner.run(["true"], own_session=True, among=readings).rc == 0
    readings.end()
    with runner._Leader(["true"], start_new_session=True) as proc:
        proc.wait()
        assert proc.has_ended() and not proc.ask_to_end()
        proc.kill_group()
    assert signals == []


@pytest.mark.parametrize("left_by", ["timeout", "ctrl-c"])
def test_the_last_signal_goes_out_before_the_programs_end_is_taken_note_of(
    monkeypatch, helper, signals, left_by
):
    program, pid = helper
    reading = subprocess.Popen._communicate

    def interrupted(self, *args):
        pid()
        if left_by == "ctrl-c":
            raise KeyboardInterrupt
        return reading(self, *args)

    monkeypatch.setattr(subprocess.Popen, "_communicate", interrupted)
    with pytest.raises((runner.TimeoutExpired, KeyboardInterrupt)):
        runner.run(program, own_session=True, timeout=0.1)
    assert signals == [("SIGTERM", None), ("SIGKILL", None)] and gone(pid())


def test_an_older_mac_can_tell_that_a_group_is_over(monkeypatch):
    """Python has no `os.waitid` there, and a group in which nothing runs refuses signals."""
    monkeypatch.delattr(os, "waitid")
    with runner._Leader(["sleep", "60"], start_new_session=True) as proc:
        real = os.killpg

        def killpg(group, signum):
            if signum == 0 and stopped:
                raise PermissionError
            real(group, signum)

        stopped = []
        monkeypatch.setattr(os, "killpg", killpg)
        try:
            assert not proc.has_ended()
            assert proc.ask_to_end()
            stopped.append(True)
            assert proc.has_ended()
        finally:
            proc.kill_group()
        assert proc.wait(10) < 0


def test_a_program_that_is_gone_already_is_no_error(monkeypatch):
    def communicate(self, *_args, **_kwargs):
        self.wait()
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", communicate)
    with pytest.raises(KeyboardInterrupt):
        runner.run(["true"], own_session=True)


def test_a_missing_executable_in_a_session_of_its_own_returns_rc_127():
    assert runner.run(["definitely-not-a-real-binary-xyz"], own_session=True).rc == 127


@pytest.mark.parametrize("own_session", [False, True])
def test_bytes_that_are_not_utf_8_when_asked_for(own_session):
    result = runner.run(
        ["printf", r"a\377b"], env={**os.environ, "LC_ALL": "C.UTF-8"},
        own_session=own_session, errors="replace",
    )  # fmt: skip
    assert result.out == "a\ufffdb"


def test_a_server_that_doesnt_speak_http_counts_as_no_answer():
    """An SSH server on one of our ports crashed the port check instead of failing it."""
    with socket.create_server(("127.0.0.1", 0)) as server:

        def greet():
            conn, _ = server.accept()
            with conn:
                conn.recv(1024)
                conn.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")

        threading.Thread(target=greet, daemon=True).start()
        with pytest.raises(OSError):
            runner.http_get(f"http://127.0.0.1:{server.getsockname()[1]}/collections")


def test_http_get_asks_our_qdrant_with_its_key_and_nobody_else(tmp_path, monkeypatch):
    """It fetches everything, the public list of releases too, so a QDRANT_API_KEY exported for
    some other Qdrant must not go along. Nor may a redirect carry our own key elsewhere."""
    (tmp_path / ".env").write_text("QDRANT__SERVICE__API_KEY=CANARY-ours\n")
    monkeypatch.setattr(runner.qdrant_key, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setenv("QDRANT_API_KEY", "CANARY-exported")
    sent = []

    class Answer:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self):
            return b"{}"

    monkeypatch.setattr(
        runner.urllib.request, "urlopen", lambda req, timeout: sent.append(req) or Answer()
    )
    runner.http_get("http://127.0.0.1:6333/telemetry")
    assert sent[0].unredirected_hdrs == {"Api-key": "CANARY-ours"} and sent[0].headers == {}
    for url in ("http://127.0.0.1:8529/_api/version", "http://127.0.0.1:8100/", INDEX_URL):
        runner.http_get(url)
        assert sent[-1].header_items() == [], url
    (tmp_path / ".env").write_text("")  # ours has no key yet: still not the exported one
    runner.http_get("http://127.0.0.1:6333/telemetry")
    assert sent[-1].header_items() == []


def test_http_post_sends_json_and_returns_any_status(answering):
    url, got = answering(503, b"not yet")
    assert http_post(url, {"texts": ["a"]}) == (503, "not yet")
    assert got == [("application/json", {"texts": ["a"]})]


def test_http_post_gives_up_with_a_timeout_error(answering):
    """Not just any OSError: a caller can tell slow from not there."""
    url, _got = answering(200, b"{}", nap=1)
    with pytest.raises(TimeoutError):
        http_post(url, {}, timeout=0.1)
