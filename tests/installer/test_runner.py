"""runner.run contract: a missing executable is a result, not an exception."""

import socket
import threading

import pytest

from installer import runner
from installer.release_choice import INDEX_URL


def test_missing_executable_returns_rc_127_not_raise():
    result = runner.run(["definitely-not-a-real-binary-xyz"])
    assert result.rc == 127
    assert "command not found" in result.err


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
