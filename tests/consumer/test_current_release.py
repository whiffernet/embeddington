"""The updater saves the producer-declared current release for the MCP (issue #154)."""

import httpx

from consumer import lexical_index
from consumer.updater import _save_current_release


def test_saves_declared_release(tmp_path):
    p = tmp_path / "current_release"
    _save_current_release({"current_release": " brazil "}, p)
    assert p.read_text() == "brazil\n"


def test_missing_field_clears_a_stale_value(tmp_path):
    p = tmp_path / "current_release"
    p.write_text("australia\n")
    _save_current_release({"schema_version": "4.0.0"}, p)
    assert not p.exists()


def test_missing_field_and_no_file_is_a_noop(tmp_path):
    _save_current_release({}, tmp_path / "current_release")
    assert not (tmp_path / "current_release").exists()


def test_blank_or_non_string_is_undeclared(tmp_path):
    p = tmp_path / "current_release"
    for bad in ("", "  ", None, 3):
        p.write_text("x\n")
        _save_current_release({"current_release": bad}, p)
        assert not p.exists()


def test_ensure_release_index_puts_a_keyword_index(monkeypatch):
    seen = {}

    def handler(req):
        seen["method"], seen["path"], seen["body"] = req.method, req.url.path, req.content
        return httpx.Response(200, json={"result": {}})

    monkeypatch.setattr(
        lexical_index, "_client", lambda t: httpx.Client(transport=httpx.MockTransport(handler))
    )
    lexical_index.ensure_release_index("http://q:6333", "technology")
    assert seen["method"] == "PUT" and seen["path"] == "/collections/technology/index"
    assert b'"release"' in seen["body"] and b'"keyword"' in seen["body"]
