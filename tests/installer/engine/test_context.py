"""Tests for EngineContext."""

import http.server
import threading
from urllib.parse import urlsplit

import pytest

from installer import preflight
from installer.engine.context import EngineContext


def test_state_dir_follows_the_env(ctx_factory, tmp_path):
    assert ctx_factory().state_dir() == tmp_path / "state"


def test_production_console_goes_to_stderr_only_in_json_mode(tmp_path):
    assert EngineContext.production(tmp_path, json_mode=True).console.stderr is True
    assert EngineContext.production(tmp_path).console.stderr is False


def test_production_reads_assume_yes_from_the_env(tmp_path, monkeypatch):
    monkeypatch.setenv("EMBEDDINGTON_YES", "1")
    assert EngineContext.production(tmp_path).assume_yes is True
    monkeypatch.delenv("EMBEDDINGTON_YES")
    assert EngineContext.production(tmp_path).assume_yes is False
    assert EngineContext.production(tmp_path, assume_yes=True).assume_yes is True


@pytest.mark.parametrize("status, service, port", [(401, "arango", 8529), (404, "embed", 8100)])
def test_a_refusal_is_an_answer_so_our_own_ports_arent_called_foreign(
    tmp_path, status, service, port
):
    """Arango answers 401 and the embedder 404. Read as failures, both looked like strangers."""

    class Refuses(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.end_headers()

        def log_message(self, *_args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Refuses) as server:
        server.timeout = 10
        answers = threading.Thread(target=server.handle_request, daemon=True)
        answers.start()
        http_get = EngineContext.production(tmp_path).http_get
        here = f"http://127.0.0.1:{server.server_port}"

        def at_our_server(url, timeout=5):
            asked = urlsplit(url)
            assert asked.port == port
            return http_get(f"{here}{asked.path}", timeout=timeout)

        assert preflight._answers_like(port, service, at_our_server) is True
        answers.join(10)


def test_now_is_timezone_aware(tmp_path):
    assert EngineContext.production(tmp_path).now().tzinfo is not None
