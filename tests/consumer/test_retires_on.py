"""The single-release updater saves the manifest's ``retires_on`` beside its cursor (issue 179).

The wizard reads it back to tell a single-release install when its feed stops updating.
"""

import ast
from pathlib import Path

from consumer import cursor_store, updater, writers
from consumer.updater import LEGACY_FEED_RETIRES_ON, _save_retires_on
from tests.consumer.test_updater import _setup


def test_saves_the_declared_date(tmp_path):
    p = tmp_path / "legacy_retires_on"
    _save_retires_on({"retires_on": " 2027-03-01 "}, p)
    assert p.read_text() == "2027-03-01\n"


def test_a_manifest_without_the_field_removes_a_stale_date(tmp_path):
    p = tmp_path / "legacy_retires_on"
    p.write_text("2027-03-01\n")
    _save_retires_on({"schema_version": "4.0.0"}, p)
    assert not p.exists()


def test_a_value_that_is_not_a_date_is_not_saved(tmp_path):
    p = tmp_path / "legacy_retires_on"
    for bad in ("", "soon", "2027-13-40", None, 20270301, "2027-03-01T00:00:00Z"):
        p.write_text("2027-03-01\n")
        _save_retires_on({"retires_on": bad}, p)
        assert not p.exists(), bad


def test_an_update_saves_it_beside_the_cursor_and_clears_it_when_dropped(
    tmp_path, fake_qdrant_client, fake_arango_db
):
    rc, _manifest = _setup(tmp_path)

    class _Retiring:
        def __init__(self, inner, value):
            self._inner, self._value = inner, value

        def fetch_manifest(self):
            m = dict(self._inner.fetch_manifest())
            if self._value is not None:
                m["retires_on"] = self._value
            return m

        def __getattr__(self, name):
            return getattr(self._inner, name)

    cursor_path = tmp_path / "state" / ".cursor"
    cursor_store.write_cursor(cursor_path, "a7b8")  # at head: up to date

    def run(value):
        return updater.update(
            _Retiring(rc, value),
            writers.QdrantConsumerWriter(fake_qdrant_client, "technology"),
            writers.ArangoConsumerWriter(fake_arango_db),
            cursor_path,
            work_dir=tmp_path / "w",
            baseline_importer=lambda b: None,
        )

    assert run("2027-03-01")["mode"] == "up_to_date"
    saved = tmp_path / "state" / "legacy_retires_on"
    assert saved.read_text() == "2027-03-01\n"
    run(None)
    assert not saved.exists()


def test_the_mcp_server_reports_the_same_built_in_date():
    """Issue 208: mcp/config.py keeps its own copy, because the packages share no runtime.

    Read as source: importing it here would shadow the ``mcp`` SDK, and the server's own
    comparison with the consumer skips wherever the consumer isn't installed (CI included).
    """
    source = (Path(__file__).resolve().parents[2] / "mcp" / "config.py").read_text()
    values = [
        ast.literal_eval(node.value)
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign)
        and [getattr(t, "id", None) for t in node.targets] == ["LEGACY_FEED_RETIRES_ON"]
    ]
    assert values == [LEGACY_FEED_RETIRES_ON]
