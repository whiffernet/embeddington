"""runner.run contract: a missing executable is a result, not an exception."""

import socket
import threading

import pytest

from installer import runner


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
