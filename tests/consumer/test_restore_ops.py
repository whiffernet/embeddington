"""Tests for consumer.restore_ops — decompress logic + baseline-importer wiring."""

import tarfile
from pathlib import Path

import zstandard

from consumer import restore_ops


def _zst(path, data):
    path.write_bytes(zstandard.ZstdCompressor().compress(data))


def test_decompress_plain_zst(tmp_path):
    src = tmp_path / "technology.snapshot.zst"
    _zst(src, b"snapshot-bytes")
    out = restore_ops.decompress(src)
    assert out.endswith("technology.snapshot")
    assert Path(out).read_bytes() == b"snapshot-bytes"


def test_decompress_tar_zst_returns_dump_dir(tmp_path):
    # build a dump dir with one nested dir holding a file, tar+zstd it
    inner = tmp_path / "src" / "dump"
    inner.mkdir(parents=True)
    (inner / "entities.data.json").write_text("{}")
    tar_path = tmp_path / "arango-dump.tar"
    with tarfile.open(tar_path, "w") as tf:
        tf.add(inner, arcname="dump")
    archive = tmp_path / "arango-dump.tar.zst"
    _zst(archive, tar_path.read_bytes())

    out = Path(restore_ops.decompress(archive))
    assert out.is_dir()
    assert (out / "entities.data.json").exists()  # unwrapped the single inner dir


def test_restore_qdrant_bundle_replaces_then_streams(tmp_path, monkeypatch):
    from embeddington.format import bundle, records

    path = tmp_path / "base.jsonl.zst"
    bundle.write_bundle(
        path,
        [
            records.header("2.0.0", None, "aa", 2, 0, 0),
            records.point_upsert("p1", [0.1], {"file_name": "f"}),
            records.point_upsert("p2", [0.2], {"file_name": "g"}),
        ],
    )
    calls = []

    class W:
        def recreate_collection(self, **cfg):
            calls.append(("recreate", cfg))

        def create_collection(self, **cfg):  # pragma: no cover — must NOT be used
            raise AssertionError(
                "baseline restore must REPLACE the collection, not create-if-absent"
            )

        def upsert_points(self, pts, batch=256):
            calls.append(("upsert", [p[0] for p in pts]))

    monkeypatch.setattr(
        restore_ops.writers.QdrantConsumerWriter,
        "connect",
        classmethod(lambda cls, url, coll: W()),
    )
    restore_ops.restore_qdrant_bundle(
        "http://q",
        "technology",
        path,
        {"size": 1024, "distance": "Cosine", "hnsw_m": 16, "hnsw_ef_construct": 100},
    )
    assert calls[0] == (
        "recreate",
        {"size": 1024, "distance": "Cosine", "hnsw_m": 16, "hnsw_ef_construct": 100},
    )
    assert calls[1] == ("upsert", ["p1", "p2"])


def test_make_baseline_importer_wires_ops_in_order(tmp_path, monkeypatch):
    calls = []

    class _RC:
        def download_asset(self, tag, asset, dest, sha):
            calls.append(("download", asset, sha))
            return str(dest)

    monkeypatch.setattr(
        restore_ops,
        "decompress",
        lambda p: calls.append(("decompress", p)) or f"{p}.out",
    )
    monkeypatch.setattr(
        restore_ops, "restore_qdrant_snapshot", lambda *a: calls.append(("qdrant", a))
    )
    monkeypatch.setattr(restore_ops, "restore_arango_dump", lambda *a: calls.append(("arango", a)))
    monkeypatch.setattr(
        restore_ops, "ensure_named_graph", lambda *a, **k: calls.append(("graph", a))
    )
    monkeypatch.setattr(
        restore_ops.lexical_index,
        "ensure_chunk_text_index",
        lambda *a, **k: calls.append(("lexical", a)) or "ready",
    )

    importer = restore_ops.make_baseline_importer(
        _RC(),
        tmp_path,
        "http://q",
        "technology",
        "http://a",
        "technology_kg",
        "root",
        "pw",
    )
    entry = {
        "tag": "baseline-2026-06",
        "head_sha": "abc123",
        "assets": {
            "qdrant": "technology.snapshot.zst",
            "arango": "arango-dump.tar.zst",
        },
        "sha256": {"qdrant": "qs", "arango": "as"},
    }
    result = importer(entry)

    assert result == {"head_sha": "abc123", "chunk_text_status": "ready"}
    kinds = [c[0] for c in calls]
    assert kinds.count("download") == 2
    # entry carries no "format" -> snapshot leg: make_baseline_importer's restore_q lambda
    # decompresses the Qdrant asset itself (its second decompress, alongside the arango
    # leg's), and restore_qdrant_snapshot receives the DECOMPRESSED path -- unchanged
    # transition-window behavior, now living in the lambda instead of import_baseline.
    assert kinds.count("decompress") == 2
    decompress_paths = [c[1] for c in calls if c[0] == "decompress"]
    assert any(str(p).endswith("technology.snapshot.zst") for p in decompress_paths)
    assert "qdrant" in kinds and "arango" in kinds
    qdrant_call = next(c for c in calls if c[0] == "qdrant")
    assert qdrant_call[1][2].endswith("technology.snapshot.zst.out")
    # named graph created, THEN the lexical index warmed, against the same qdrant url/collection
    assert kinds[-2:] == ["graph", "lexical"]
    assert calls[-1] == ("lexical", ("http://q", "technology"))


def test_make_baseline_importer_routes_bundle_format_without_decompressing_qdrant(
    tmp_path, monkeypatch
):
    """A bundle-format manifest entry must skip the snapshot leg entirely: no decompress
    of the Qdrant asset, and restore_qdrant_bundle (not restore_qdrant_snapshot) runs,
    receiving the still-compressed .zst plus the manifest's qdrant_collection config."""
    calls = []

    class _RC:
        def download_asset(self, tag, asset, dest, sha):
            calls.append(("download", asset, sha))
            return str(dest)

    monkeypatch.setattr(
        restore_ops,
        "decompress",
        lambda p: calls.append(("decompress", p)) or f"{p}.out",
    )
    monkeypatch.setattr(
        restore_ops, "restore_qdrant_bundle", lambda *a: calls.append(("bundle", a))
    )
    monkeypatch.setattr(
        restore_ops, "restore_qdrant_snapshot", lambda *a: calls.append(("snapshot", a))
    )
    monkeypatch.setattr(restore_ops, "restore_arango_dump", lambda *a: calls.append(("arango", a)))
    monkeypatch.setattr(
        restore_ops, "ensure_named_graph", lambda *a, **k: calls.append(("graph", a))
    )
    monkeypatch.setattr(
        restore_ops.lexical_index,
        "ensure_chunk_text_index",
        lambda *a, **k: calls.append(("lexical", a)) or "ready",
    )

    importer = restore_ops.make_baseline_importer(
        _RC(), tmp_path, "http://q", "technology", "http://a", "technology_kg", "root", "pw"
    )
    cfg = {"size": 1024, "distance": "Cosine", "hnsw_m": 16, "hnsw_ef_construct": 100}
    entry = {
        "tag": "baseline-2026-06",
        "head_sha": "abc123",
        "format": "bundle",
        "qdrant_collection": cfg,
        "assets": {"qdrant": "technology.jsonl.zst", "arango": "arango-dump.tar.zst"},
        "sha256": {"qdrant": "qs", "arango": "as"},
    }
    result = importer(entry)

    assert result == {"head_sha": "abc123", "chunk_text_status": "ready"}
    kinds = [c[0] for c in calls]
    assert "snapshot" not in kinds  # bundle format never touches the snapshot leg
    # only the arango asset is decompressed; the bundle streams its .zst directly
    assert kinds.count("decompress") == 1
    bundle_call = next(c for c in calls if c[0] == "bundle")
    assert bundle_call[1][0] == "http://q"
    assert bundle_call[1][1] == "technology"
    assert bundle_call[1][2].endswith("technology.jsonl.zst")
    assert bundle_call[1][3] == cfg


def test_make_baseline_importer_prints_the_chunk_text_status(tmp_path, monkeypatch, capsys):
    """An ordinary `update` run through a real baseline restore leaves a visible trace,
    even though the status isn't threaded into updater.update's structured receipt."""

    class _RC:
        def download_asset(self, tag, asset, dest, sha):
            return str(dest)

    monkeypatch.setattr(restore_ops, "decompress", lambda p: f"{p}.out")
    monkeypatch.setattr(restore_ops, "restore_qdrant_snapshot", lambda *a: None)
    monkeypatch.setattr(restore_ops, "restore_arango_dump", lambda *a: None)
    monkeypatch.setattr(restore_ops, "ensure_named_graph", lambda *a, **k: None)
    monkeypatch.setattr(
        restore_ops.lexical_index, "ensure_chunk_text_index", lambda *a, **k: "building"
    )

    importer = restore_ops.make_baseline_importer(
        _RC(), tmp_path, "http://q", "technology", "http://a", "technology_kg", "root", "pw"
    )
    entry = {
        "tag": "baseline-2026-06",
        "head_sha": "abc123",
        "assets": {"qdrant": "technology.snapshot.zst", "arango": "arango-dump.tar.zst"},
        "sha256": {"qdrant": "qs", "arango": "as"},
    }

    importer(entry)

    assert "chunk_text index: building" in capsys.readouterr().out


class _FakeGraphDb:
    """Minimal fake of a python-arango StandardDatabase for graph/collection ops."""

    def __init__(self):
        self.graphs = set()
        self.collections = set()
        self.edge_defs = {}  # graph_name -> (edge_collection, from_, to_)
        self.deleted_graphs = []
        self.deleted_collections = []

    def has_graph(self, name):
        return name in self.graphs

    def create_graph(self, name):
        self.graphs.add(name)
        db = self

        class _Graph:
            def create_edge_definition(
                self, edge_collection, from_vertex_collections, to_vertex_collections
            ):
                db.edge_defs[name] = (
                    edge_collection,
                    from_vertex_collections,
                    to_vertex_collections,
                )

        return _Graph()

    def delete_graph(self, name, ignore_missing=False, drop_collections=None):
        self.deleted_graphs.append((name, ignore_missing, drop_collections))
        self.graphs.discard(name)

    def delete_collection(self, name, ignore_missing=False):
        self.deleted_collections.append((name, ignore_missing))
        self.collections.discard(name)


def _patch_arango_client(monkeypatch, fake_db):
    import arango

    class _FakeClient:
        def __init__(self, hosts, **_options):
            pass

        def db(self, name, username, password):
            return fake_db

    monkeypatch.setattr(arango, "ArangoClient", _FakeClient)


def test_ensure_named_graph_defaults_to_v2_names_byte_identical(monkeypatch):
    db = _FakeGraphDb()
    _patch_arango_client(monkeypatch, db)
    restore_ops.ensure_named_graph("http://a", "technology_kg", "root", "pw")
    assert db.graphs == {"servicenow_graph_v2"}
    assert db.edge_defs["servicenow_graph_v2"] == (
        "relationships_v2",
        ["entities_v2"],
        ["entities_v2"],
    )


def test_ensure_named_graph_uses_resolved_v3_names(monkeypatch):
    db = _FakeGraphDb()
    _patch_arango_client(monkeypatch, db)
    restore_ops.ensure_named_graph(
        "http://a",
        "technology_kg",
        "root",
        "pw",
        graph_name="servicenow_graph_v3",
        entities="entities_v3",
        relationships="relationships_v3",
    )
    assert db.graphs == {"servicenow_graph_v3"}
    assert db.edge_defs["servicenow_graph_v3"] == (
        "relationships_v3",
        ["entities_v3"],
        ["entities_v3"],
    )


def test_ensure_named_graph_is_idempotent_when_already_present(monkeypatch):
    db = _FakeGraphDb()
    db.graphs.add("servicenow_graph_v3")
    _patch_arango_client(monkeypatch, db)
    restore_ops.ensure_named_graph(
        "http://a",
        "technology_kg",
        "root",
        "pw",
        graph_name="servicenow_graph_v3",
        entities="entities_v3",
        relationships="relationships_v3",
    )
    assert "servicenow_graph_v3" not in db.edge_defs  # create_graph never called


def test_drop_old_schema_collections_removes_graph_and_collections(monkeypatch):
    from embeddington.apply import schema_names

    db = _FakeGraphDb()
    db.graphs.add("servicenow_graph_v2")
    db.collections.update({"entities_v2", "relationships_v2"})
    _patch_arango_client(monkeypatch, db)

    restore_ops.drop_old_schema_collections(
        "http://a", "technology_kg", "root", "pw", schema_names.resolve_schema_names("v2")
    )

    assert db.deleted_graphs == [("servicenow_graph_v2", True, False)]
    assert ("entities_v2", True) in db.deleted_collections
    assert ("relationships_v2", True) in db.deleted_collections
    assert db.graphs == set()
    assert db.collections == set()


def test_drop_old_schema_collections_is_a_noop_when_already_absent(monkeypatch):
    """A second v3 restore in a row (or --force-baseline): nothing left of v2 to
    drop, and that must not raise."""
    from embeddington.apply import schema_names

    db = _FakeGraphDb()  # nothing pre-seeded
    _patch_arango_client(monkeypatch, db)

    restore_ops.drop_old_schema_collections(
        "http://a", "technology_kg", "root", "pw", schema_names.resolve_schema_names("v2")
    )  # must not raise

    assert db.deleted_graphs == [("servicenow_graph_v2", True, False)]


def test_make_baseline_importer_v3_entry_resolves_graph_names_and_drops_v2(tmp_path, monkeypatch):
    """The kg_schema field drives ensure_named_graph's names, and a v3 restore drops
    the now-orphaned v2 collections/graph."""
    calls = []

    class _RC:
        def download_asset(self, tag, asset, dest, sha):
            return str(dest)

    monkeypatch.setattr(restore_ops, "decompress", lambda p: f"{p}.out")
    monkeypatch.setattr(restore_ops, "restore_qdrant_snapshot", lambda *a: None)
    monkeypatch.setattr(restore_ops, "restore_arango_dump", lambda *a: None)
    monkeypatch.setattr(
        restore_ops, "ensure_named_graph", lambda *a, **k: calls.append(("graph", k))
    )
    monkeypatch.setattr(
        restore_ops,
        "drop_old_schema_collections",
        lambda *a: calls.append(("drop", a[-1])),
    )
    monkeypatch.setattr(
        restore_ops.lexical_index, "ensure_chunk_text_index", lambda *a, **k: "ready"
    )

    importer = restore_ops.make_baseline_importer(
        _RC(), tmp_path, "http://q", "technology", "http://a", "technology_kg", "root", "pw"
    )
    entry = {
        "tag": "baseline-2026-09",
        "head_sha": "abc123",
        "kg_schema": "v3",
        "assets": {"qdrant": "technology.snapshot.zst", "arango": "arango-dump.tar.zst"},
        "sha256": {"qdrant": "qs", "arango": "as"},
    }
    importer(entry)

    graph_call = next(c for c in calls if c[0] == "graph")
    assert graph_call[1] == {
        "graph_name": "servicenow_graph_v3",
        "entities": "entities_v3",
        "relationships": "relationships_v3",
    }
    drop_call = next(c for c in calls if c[0] == "drop")
    assert drop_call[1] == {
        "entities": "entities_v2",
        "relationships": "relationships_v2",
        "graph": "servicenow_graph_v2",
        "search_view": "entities_v2_search",
    }


def test_make_baseline_importer_retargets_writer_and_persists_before_the_drop(
    tmp_path, monkeypatch
):
    """C1 fix: the writer used for the diff-apply loop that follows this call (in the
    SAME updater.update() invocation) must be retargeted, and the schema persisted,
    BEFORE the old-schema drop -- not after this function returns, which a failing
    diff apply would never reach."""
    calls = []

    class _RC:
        def download_asset(self, tag, asset, dest, sha):
            return str(dest)

    class _FakeWriter:
        def retarget(self, *, entities, relationships):
            calls.append(("retarget", entities, relationships))

    monkeypatch.setattr(restore_ops, "decompress", lambda p: f"{p}.out")
    monkeypatch.setattr(restore_ops, "restore_qdrant_snapshot", lambda *a: None)
    monkeypatch.setattr(restore_ops, "restore_arango_dump", lambda *a: None)
    monkeypatch.setattr(restore_ops, "ensure_named_graph", lambda *a, **k: None)
    monkeypatch.setattr(
        restore_ops, "drop_old_schema_collections", lambda *a: calls.append(("drop",))
    )
    monkeypatch.setattr(
        restore_ops.lexical_index, "ensure_chunk_text_index", lambda *a, **k: "ready"
    )

    importer = restore_ops.make_baseline_importer(
        _RC(),
        tmp_path,
        "http://q",
        "technology",
        "http://a",
        "technology_kg",
        "root",
        "pw",
        arango_writer=_FakeWriter(),
        persist_kg_schema=lambda schema: calls.append(("persist", schema)),
    )
    entry = {
        "tag": "baseline-2026-09",
        "head_sha": "abc123",
        "kg_schema": "v3",
        "assets": {"qdrant": "technology.snapshot.zst", "arango": "arango-dump.tar.zst"},
        "sha256": {"qdrant": "qs", "arango": "as"},
    }
    importer(entry)

    assert calls == [
        ("retarget", "entities_v3", "relationships_v3"),
        ("persist", "v3"),
        ("drop",),
    ]


def test_make_baseline_importer_persists_v2_for_a_no_kg_schema_entry(tmp_path, monkeypatch):
    calls = []

    class _RC:
        def download_asset(self, tag, asset, dest, sha):
            return str(dest)

    class _FakeWriter:
        def retarget(self, *, entities, relationships):
            calls.append(("retarget", entities, relationships))

    monkeypatch.setattr(restore_ops, "decompress", lambda p: f"{p}.out")
    monkeypatch.setattr(restore_ops, "restore_qdrant_snapshot", lambda *a: None)
    monkeypatch.setattr(restore_ops, "restore_arango_dump", lambda *a: None)
    monkeypatch.setattr(restore_ops, "ensure_named_graph", lambda *a, **k: None)
    monkeypatch.setattr(
        restore_ops, "drop_old_schema_collections", lambda *a: calls.append(("drop",))
    )
    monkeypatch.setattr(
        restore_ops.lexical_index, "ensure_chunk_text_index", lambda *a, **k: "ready"
    )

    importer = restore_ops.make_baseline_importer(
        _RC(),
        tmp_path,
        "http://q",
        "technology",
        "http://a",
        "technology_kg",
        "root",
        "pw",
        arango_writer=_FakeWriter(),
        persist_kg_schema=lambda schema: calls.append(("persist", schema)),
    )
    entry = {
        "tag": "baseline-2026-06",
        "head_sha": "abc123",
        "assets": {"qdrant": "technology.snapshot.zst", "arango": "arango-dump.tar.zst"},
        "sha256": {"qdrant": "qs", "arango": "as"},
    }
    importer(entry)

    assert calls == [("retarget", "entities_v2", "relationships_v2"), ("persist", "v2")]
    # no ("drop",) -- same-generation restore skips it entirely


def test_make_baseline_importer_without_arango_writer_or_persist_still_works(tmp_path, monkeypatch):
    """Existing/simple callers that don't need retarget or persistence (most tests in
    this file) must keep working with neither kwarg passed."""
    monkeypatch.setattr(restore_ops, "decompress", lambda p: f"{p}.out")
    monkeypatch.setattr(restore_ops, "restore_qdrant_snapshot", lambda *a: None)
    monkeypatch.setattr(restore_ops, "restore_arango_dump", lambda *a: None)
    monkeypatch.setattr(restore_ops, "ensure_named_graph", lambda *a, **k: None)
    monkeypatch.setattr(
        restore_ops.lexical_index, "ensure_chunk_text_index", lambda *a, **k: "ready"
    )

    class _RC:
        def download_asset(self, tag, asset, dest, sha):
            return str(dest)

    importer = restore_ops.make_baseline_importer(
        _RC(), tmp_path, "http://q", "technology", "http://a", "technology_kg", "root", "pw"
    )
    entry = {
        "tag": "baseline-2026-06",
        "head_sha": "abc123",
        "assets": {"qdrant": "technology.snapshot.zst", "arango": "arango-dump.tar.zst"},
        "sha256": {"qdrant": "qs", "arango": "as"},
    }
    result = importer(entry)
    assert result == {"head_sha": "abc123", "chunk_text_status": "ready"}


def test_make_baseline_importer_v2_entry_never_drops_anything(tmp_path, monkeypatch):
    """A same-generation restore (kg_schema absent, or explicitly "v2") must not call
    drop_old_schema_collections at all -- there is nothing orphaned to remove."""
    calls = []

    class _RC:
        def download_asset(self, tag, asset, dest, sha):
            return str(dest)

    monkeypatch.setattr(restore_ops, "decompress", lambda p: f"{p}.out")
    monkeypatch.setattr(restore_ops, "restore_qdrant_snapshot", lambda *a: None)
    monkeypatch.setattr(restore_ops, "restore_arango_dump", lambda *a: None)
    monkeypatch.setattr(restore_ops, "ensure_named_graph", lambda *a, **k: None)
    monkeypatch.setattr(restore_ops, "drop_old_schema_collections", lambda *a: calls.append("drop"))
    monkeypatch.setattr(
        restore_ops.lexical_index, "ensure_chunk_text_index", lambda *a, **k: "ready"
    )

    importer = restore_ops.make_baseline_importer(
        _RC(), tmp_path, "http://q", "technology", "http://a", "technology_kg", "root", "pw"
    )
    entry = {
        "tag": "baseline-2026-06",
        "head_sha": "abc123",
        "assets": {"qdrant": "technology.snapshot.zst", "arango": "arango-dump.tar.zst"},
        "sha256": {"qdrant": "qs", "arango": "as"},
    }
    importer(entry)

    assert calls == []


def test_restore_qdrant_bundle_replaces_a_populated_collection(tmp_path, monkeypatch):
    """A baseline applied to a populated install must REPLACE, not merge.

    The measured failure this pins: ``create_collection`` is a no-op when the
    collection exists and the restore path was create+upsert only, so restoring
    the v2 baseline into an existing install left the previous generation's
    points beside the new ones -- two generations of every document, which is
    the exact disease a corpus rebuild exists to cure.
    """
    from consumer import writers
    from embeddington.format import bundle, records

    path = tmp_path / "base.jsonl.zst"
    bundle.write_bundle(
        path,
        [
            records.header("3.0.0", None, "aa", 2, 0, 0),
            records.point_upsert("new-1", [0.1], {"file_name": "f"}),
            records.point_upsert("new-2", [0.2], {"file_name": "g"}),
        ],
    )

    from tests.consumer.conftest import FakeQdrantClient

    client = FakeQdrantClient()
    # A pre-existing install: one point already stored, collection present.
    client.points["stale-legacy-id"] = {"vector": [9.9], "payload": {"file_name": "old"}}
    client.exists = True

    monkeypatch.setattr(
        restore_ops.writers.QdrantConsumerWriter,
        "connect",
        classmethod(lambda cls, url, coll: writers.QdrantConsumerWriter(client, coll)),
    )
    restore_ops.restore_qdrant_bundle(
        "http://q",
        "technology",
        path,
        {"size": 1024, "distance": "Cosine", "hnsw_m": 16, "hnsw_ef_construct": 100},
    )

    assert client.deleted is True, "the collection was never dropped"
    assert "stale-legacy-id" not in client.points, "a pre-existing point survived"
    assert set(client.points) == {"new-1", "new-2"}
    assert len(client.points) == 2, "final count must equal the bundle's exactly"


# --- Custom search analyzers the dump's views need (issue #162) ---------------
#
# arangodump does not export the _analyzers system collection, and arangorestore
# does not create the analyzers a view's links name. Without them the restored
# view rejects every query ("Unable to look up analyzer 'technology_kg::norm_en'").

_NORM_EN = {
    "name": "norm_en",
    "type": "norm",
    "properties": {"locale": "en", "case": "lower", "accent": False},
    "features": ["frequency", "norm"],
}


def _write_view(dump_dir, name, definitions):
    import json

    (dump_dir / f"{name}.view.json").write_text(
        json.dumps(
            {
                "name": name,
                "type": "arangosearch",
                "links": {"entities_v3": {"analyzerDefinitions": definitions}},
            }
        )
    )


class _FakeAnalyzerDb:
    def __init__(self, existing=("identity", "text_en"), db_name="technology_kg"):
        self.databases = set()
        self.analyzer_list = [
            {"name": n if n in ("identity", "text_en") else f"{db_name}::{n}"} for n in existing
        ]
        self.created = []

    def has_database(self, name):
        return name in self.databases

    def create_database(self, name):
        self.databases.add(name)

    def analyzers(self):
        return self.analyzer_list

    def create_analyzer(self, name, analyzer_type, properties=None, features=None):
        self.created.append((name, analyzer_type, properties, features))


def test_ensure_view_analyzers_creates_the_custom_ones_a_dumped_view_needs(tmp_path, monkeypatch):
    _write_view(
        tmp_path,
        "entities_v3_search",
        [
            {"name": "identity", "type": "identity", "properties": {}, "features": []},
            _NORM_EN,
            {"name": "text_en", "type": "text", "properties": {}, "features": []},
        ],
    )
    (tmp_path / "entities_v3.structure.json").write_text("{}")  # not a view: ignored
    db = _FakeAnalyzerDb()
    _patch_arango_client(monkeypatch, db)

    created = restore_ops.ensure_view_analyzers("http://a", "technology_kg", "root", "pw", tmp_path)

    assert created == ["norm_en"]
    assert db.created == [("norm_en", "norm", _NORM_EN["properties"], _NORM_EN["features"])]
    assert "technology_kg" in db.databases  # created before the analyzer, not left to restore


def test_ensure_view_analyzers_skips_an_analyzer_the_database_already_has(tmp_path, monkeypatch):
    _write_view(tmp_path, "entities_v3_search", [_NORM_EN])
    db = _FakeAnalyzerDb(existing=("identity", "text_en", "norm_en"))
    db.databases.add("technology_kg")
    _patch_arango_client(monkeypatch, db)

    assert (
        restore_ops.ensure_view_analyzers("http://a", "technology_kg", "root", "pw", tmp_path) == []
    )
    assert db.created == []


def test_ensure_view_analyzers_is_a_noop_for_a_dump_without_views(tmp_path, monkeypatch):
    db = _FakeAnalyzerDb()
    _patch_arango_client(monkeypatch, db)
    assert (
        restore_ops.ensure_view_analyzers("http://a", "technology_kg", "root", "pw", tmp_path) == []
    )
    assert db.created == [] and db.databases == set()


def test_make_baseline_importer_creates_view_analyzers_before_arangorestore(tmp_path, monkeypatch):
    calls = []

    class _RC:
        def download_asset(self, tag, asset, dest, sha):
            return str(dest)

    monkeypatch.setattr(restore_ops, "decompress", lambda p: f"{p}.out")
    monkeypatch.setattr(restore_ops, "restore_qdrant_snapshot", lambda *a: None)
    monkeypatch.setattr(
        restore_ops, "ensure_view_analyzers", lambda *a: calls.append(("analyzers", a[-1]))
    )
    monkeypatch.setattr(
        restore_ops, "restore_arango_dump", lambda *a: calls.append(("arango", a[-1]))
    )
    monkeypatch.setattr(restore_ops, "ensure_named_graph", lambda *a, **k: None)
    monkeypatch.setattr(
        restore_ops.lexical_index, "ensure_chunk_text_index", lambda *a, **k: "ready"
    )
    importer = restore_ops.make_baseline_importer(
        _RC(), tmp_path, "http://q", "technology", "http://a", "technology_kg", "root", "pw"
    )
    importer(
        {
            "tag": "baseline-x",
            "head_sha": "abc",
            "assets": {"qdrant": "q.snapshot.zst", "arango": "arango-dump.tar.zst"},
            "sha256": {"qdrant": "qs", "arango": "as"},
        }
    )
    assert [k for k, _ in calls] == ["analyzers", "arango"]
    assert calls[0][1] == calls[1][1]  # same dump directory
