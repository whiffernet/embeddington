"""Tests for consumer.qdrant_key: which Qdrant is given which key."""

import http.server
import json
import subprocess
import threading

import httpx
import pytest

from consumer import lexical_index, qdrant_key, restore_ops, writers

OURS = "http://127.0.0.1:6333"
FILE_KEY = "CANARY-from-the-file"
ENV_KEY = "CANARY-from-the-environment"


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text(f"ARANGO_ROOT_PASSWORD=pw\n{qdrant_key.KEY}={FILE_KEY}\n")
    monkeypatch.setattr(qdrant_key, "ENV_FILE", path)
    return path


@pytest.mark.parametrize(
    "url",
    [OURS, f"{OURS}/", f"{OURS}/collections", "http://localhost:6333", "http://[::1]:6333"],
)
def test_this_installs_qdrant_gets_the_key_in_the_file(env_file, monkeypatch, url):
    # An export meant for another Qdrant (a cloud one, say) must not win here.
    monkeypatch.setenv("QDRANT_API_KEY", ENV_KEY)
    assert qdrant_key.for_url(url) == FILE_KEY
    assert qdrant_key.headers(url) == {"api-key": FILE_KEY}


@pytest.mark.parametrize(
    "url",
    [
        "https://cloud.example:6333",
        "http://192.168.1.20:6333",
        "http://127.0.0.1.example:6333",
        "http://127.0.0.1@cloud.example:6333",
        "http://127.0.0.1:7333",
        "http://127.0.0.1:8529/_api/version",
        "http://127.0.0.1",
        "http://127.0.0.1:notaport",
        "not a url",
    ],
)
def test_the_files_key_never_goes_anywhere_else(env_file, monkeypatch, url):
    assert qdrant_key.for_url(url) is None and qdrant_key.headers(url) == {}


def test_another_qdrant_gets_the_key_you_exported(env_file, monkeypatch):
    monkeypatch.setenv("QDRANT_API_KEY", f" {ENV_KEY}\n")
    assert qdrant_key.for_url("https://cloud.example:6333") == ENV_KEY
    # ... but only a Qdrant: the other stores' addresses are not asked about a key.
    monkeypatch.setenv("QDRANT_API_KEY", "  ")
    assert qdrant_key.for_url("https://cloud.example:6333") is None


@pytest.mark.parametrize("text", [None, "", f"{qdrant_key.KEY}=\n", f"{qdrant_key.KEY}=  \n"])
def test_without_a_key_nothing_is_sent(tmp_path, monkeypatch, text):
    path = tmp_path / "none.env"
    if text is not None:
        path.write_text(text)
    monkeypatch.setattr(qdrant_key, "ENV_FILE", path)
    monkeypatch.delenv("QDRANT_API_KEY", raising=False)
    assert qdrant_key.headers(OURS) == {}


# ---- everything here that talks to Qdrant sends it ---------------------------------------


def test_the_library_client_gets_the_key_without_a_warning(env_file, monkeypatch, recwarn):
    writer = writers.QdrantConsumerWriter.connect(OURS, "technology")
    assert writer._client._client._api_key == FILE_KEY
    assert [str(w.message) for w in recwarn if "insecure" in str(w.message)] == []


def test_a_keyless_library_client_stays_keyless(tmp_path, monkeypatch):
    monkeypatch.setattr(qdrant_key, "ENV_FILE", tmp_path / "absent")
    monkeypatch.delenv("QDRANT_API_KEY", raising=False)
    writer = writers.QdrantConsumerWriter.connect(OURS, "technology")
    assert writer._client._client._api_key is None


@pytest.mark.parametrize("module", [lexical_index, restore_ops])
def test_every_request_carries_it_and_only_to_our_own(env_file, monkeypatch, module):
    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers.get("api-key")))
        return httpx.Response(200, json={"result": {}})

    real = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    make = getattr(module, "_client", None) or module._http_client
    with make(5) as client:
        client.get(f"{OURS}/collections")
        client.get("https://cloud.example:6333/collections")
    assert seen == [("127.0.0.1", FILE_KEY), ("cloud.example", None)]


def test_the_snapshot_upload_keeps_the_key_out_of_the_process_list(env_file, monkeypatch):
    seen = {}
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: seen.update(cmd=cmd, **kw))
    restore_ops.restore_qdrant_snapshot(OURS, "technology", "/tmp/s.snapshot")
    assert FILE_KEY not in json.dumps(seen["cmd"])
    assert seen["cmd"][seen["cmd"].index("--config") + 1] == "-"
    assert seen["input"] == f'header = "api-key: {FILE_KEY}"\n'.encode()


def test_a_key_with_quotes_reaches_curl_whole(env_file, monkeypatch):
    """You may have chosen your own. A real curl reads the line, so this asks a real one."""
    key = 'CANARY-"quoted"\\back'
    env_file.write_text(f"{qdrant_key.KEY}={key}\n")
    seen = {}
    with monkeypatch.context() as only_here:
        only_here.setattr(subprocess, "run", lambda cmd, **kw: seen.update(kw))
        restore_ops.restore_qdrant_snapshot(OURS, "technology", "/tmp/s.snapshot")
    got = []

    class Answer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            got.append(self.headers.get("api-key"))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Answer) as server:
        threading.Thread(target=server.handle_request, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/"
        subprocess.run(["curl", "-fsS", "--config", "-", url], input=seen["input"], check=True)
    assert got == [key]


def test_a_keyless_snapshot_upload_reads_no_config(tmp_path, monkeypatch):
    monkeypatch.setattr(qdrant_key, "ENV_FILE", tmp_path / "absent")
    monkeypatch.delenv("QDRANT_API_KEY", raising=False)
    seen = {}
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: seen.update(cmd=cmd, **kw))
    restore_ops.restore_qdrant_snapshot(OURS, "technology", "/tmp/s.snapshot")
    assert "--config" not in seen["cmd"] and seen.get("input") is None
