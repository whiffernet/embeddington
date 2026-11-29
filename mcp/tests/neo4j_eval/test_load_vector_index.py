"""Unit tests for the loader's explicit vector-quantization setting (#149 live phase)."""

from __future__ import annotations

import json

import pytest
from tests.neo4j_eval import load_neo4j


class _Res:
    def __init__(self, rows=None):
        self._rows = rows or []

    def consume(self):
        return None

    def single(self):
        return self._rows[0] if self._rows else None


class _Session:
    def __init__(self, log, params=None, meta_nodes=1):
        self.log = log
        self.params = params if params is not None else []
        self.meta_nodes = meta_nodes

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, query, **params):
        self.log.append(query)
        self.params.append(params)
        if "CollectionMeta" in query and "RETURN count" in query:
            return _Res([{"n": self.meta_nodes}])
        return _Res()


class FakeDriver:
    """Records every statement the loader runs (and its parameters)."""

    def __init__(self, meta_nodes=1):
        self.log: list[str] = []
        self.params: list[dict] = []
        self.meta_nodes = meta_nodes
        self.closed = False

    def session(self, **kw):
        return _Session(self.log, self.params, self.meta_nodes)

    def close(self):
        self.closed = True


@pytest.mark.parametrize("flag, literal", [(False, "false"), (True, "true")])
def test_vector_index_ddl_reflects_quantization(flag, literal):
    stmt = load_neo4j.vector_index_statement(flag)
    assert "CREATE VECTOR INDEX chunk_embedding" in stmt
    assert f"`vector.quantization.enabled`: {literal}" in stmt
    assert "`vector.dimensions`: 1024" in stmt and "'cosine'" in stmt


def test_default_index_statements_have_quantization_off():
    (stmt,) = [s for s in load_neo4j.INDEX_STATEMENTS if "VECTOR INDEX" in s]
    assert "`vector.quantization.enabled`: false" in stmt


@pytest.mark.parametrize("flag, literal", [(False, "false"), (True, "true")])
def test_build_indexes_uses_the_flag(flag, literal):
    drv = FakeDriver()
    load_neo4j.build_indexes(drv, vector_quantization=flag)
    vec = [q for q in drv.log if "VECTOR INDEX" in q]
    assert len(vec) == 1 and f"enabled`: {literal}" in vec[0]
    assert "chunk_text_ft" in "\n".join(drv.log)
    assert drv.log[-1].startswith("CALL db.awaitIndexes")


def test_build_indexes_default_is_quantization_off():
    drv = FakeDriver()
    load_neo4j.build_indexes(drv)
    assert any("enabled`: false" in q for q in drv.log if "VECTOR INDEX" in q)


@pytest.mark.parametrize("flag, literal", [(False, "false"), (True, "true")])
def test_rebuild_vector_index_drops_creates_and_waits(flag, literal):
    drv = FakeDriver()
    out = load_neo4j.rebuild_vector_index(drv, flag)
    assert drv.log[0] == "DROP INDEX chunk_embedding IF EXISTS"
    assert "CREATE VECTOR INDEX chunk_embedding" in drv.log[1]
    assert f"enabled`: {literal}" in drv.log[1]
    assert drv.log[2].startswith("CALL db.awaitIndexes")
    assert len(drv.log) == 3  # nothing else is dropped or wiped
    assert out["vector_quantization"] is flag and out["seconds"] >= 0


def test_cli_quantization_flag_parsing():
    assert load_neo4j.parse_args(["--dataset", "P"]).vector_quantization == "off"
    args = load_neo4j.parse_args(
        ["--dataset", "C", "--vector-quantization", "on", "--rebuild-vector-index"]
    )
    assert args.vector_quantization == "on" and args.rebuild_vector_index
    with pytest.raises(SystemExit):
        load_neo4j.parse_args(["--dataset", "P", "--vector-quantization", "maybe"])


def test_cli_rebuild_runs_only_the_rebuild(monkeypatch, tmp_path):
    drv = FakeDriver()
    calls = {}
    monkeypatch.setattr(load_neo4j, "SCRATCH_ROOT", tmp_path)
    monkeypatch.setattr(load_neo4j, "preflight", lambda: calls.setdefault("preflight", True))
    monkeypatch.setattr(load_neo4j, "_open_driver", lambda: drv)
    monkeypatch.setattr(load_neo4j, "load", lambda *a, **k: pytest.fail("full load must not run"))
    (tmp_path / "P").mkdir()
    assert (
        load_neo4j.main(["--dataset", "P", "--rebuild-vector-index", "--vector-quantization", "on"])
        == 0
    )
    assert calls["preflight"] and drv.closed
    assert drv.log[0] == "DROP INDEX chunk_embedding IF EXISTS"
    rec = json.loads((tmp_path / "P" / "vector_index_rebuild.json").read_text())
    assert rec["vector_quantization"] is True


def test_cli_load_passes_the_flag(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(load_neo4j, "SCRATCH_ROOT", tmp_path)
    monkeypatch.setattr(load_neo4j, "preflight", lambda: None)
    monkeypatch.setattr(
        load_neo4j, "load", lambda dataset, **k: seen.update(dataset=dataset, **k) or {}
    )
    assert load_neo4j.main(["--dataset", "C"]) == 0
    assert seen == {"dataset": "C", "vector_quantization": False}


def test_bind_collection_stamps_the_manifest_collection_on_the_meta_node():
    drv = FakeDriver(meta_nodes=1)
    load_neo4j.bind_collection(drv, "technology_c")
    (q,) = drv.log
    assert "MATCH (m:CollectionMeta)" in q and "m.qdrant_collection = $c" in q
    assert drv.params == [{"c": "technology_c"}]


@pytest.mark.parametrize("n", [0, 2])
def test_bind_collection_refuses_unless_exactly_one_meta_node(n):
    with pytest.raises(load_neo4j.LoadError, match="CollectionMeta"):
        load_neo4j.bind_collection(FakeDriver(meta_nodes=n), "technology")
