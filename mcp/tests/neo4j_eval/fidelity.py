"""Record-level fidelity gate between the battery stores and Neo4j (issue #149).

Both sides are exported into the *source* record shape (Qdrant points, Arango
entities/edges) and hashed per record: vectors by their float32 little-endian
bytes (bit identity), everything else as canonical JSON (sorted keys, so
``1`` and ``1.0`` differ and edge provenance is compared as parsed JSON).
Neo4j-side edge direction is taken from the relationship's actual start/end
nodes, never from stored properties, so a reversed edge cannot hide.

An empty export can never pass: chunks, entities and edges must each be
non-zero.

CLI::

    python -m tests.neo4j_eval.fidelity --dataset {P|C}
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, field
from typing import Iterable, Iterator, Protocol

from neo4j_mapping import (
    COLLECTION_BINDING,
    META_KIND,
    NULL_FIELDS,
    chunk_to_point,
    meta_point_to_node,
    vector_bytes,
)
from tests.neo4j_eval.safety import SCRATCH_ROOT as _SAFETY_SCRATCH_ROOT
from tests.neo4j_eval.safety import secure_scratch_root

SCRATCH_ROOT = _SAFETY_SCRATCH_ROOT
BOLT_URL = "bolt://localhost:19414"
REQUIRED_KINDS = ("chunk", "entity", "edge")


class Source(Protocol):
    """A readable side of the comparison, in source record shape."""

    def iter_points(self) -> Iterable[dict]:
        """Yield Qdrant-shaped points ``{id, payload, vector}`` (meta point included)."""

    def iter_entities(self) -> Iterable[dict]:
        """Yield Arango-shaped entity documents."""

    def iter_edges(self) -> Iterable[dict]:
        """Yield Arango-shaped edge documents."""


@dataclass
class DictSource:
    """In-memory source (tests and exports).

    Attributes:
        points: Qdrant-shaped points.
        entities: Entity documents.
        edges: Edge documents.
    """

    points: list
    entities: list
    edges: list

    def iter_points(self) -> Iterable[dict]:
        """Yield the points."""
        return iter(self.points)

    def iter_entities(self) -> Iterable[dict]:
        """Yield the entities."""
        return iter(self.entities)

    def iter_edges(self) -> Iterable[dict]:
        """Yield the edges."""
        return iter(self.edges)


@dataclass
class FidelityResult:
    """Outcome of :func:`compare`.

    Attributes:
        ok: True only when nothing differs (source-dangling edges are expected
            to be absent from side B) and every required kind is non-empty.
        counts: Side-A counts per kind, ``entity_type:<T>`` and ``predicate:<P>``.
        counts_b: The same for side B.
        missing: Record ids on side A only.
        extra: Record ids on side B only (``#duplicate`` suffix for repeats).
        changed: Record ids on both sides whose hashes differ.
        manifest_mismatch: ``{name: (side_a_count, manifest_count)}`` for every
            independent stage count that side A's reader disagrees with.
    """

    ok: bool
    counts: dict
    counts_b: dict = field(default_factory=dict)
    missing: list = field(default_factory=list)
    extra: list = field(default_factory=list)
    changed: list = field(default_factory=list)
    manifest_mismatch: dict = field(default_factory=dict)
    dangling_source_edges: list = field(default_factory=list)


def dangling_edges(entity_ids: set, edges: Iterable[dict]) -> list[dict]:
    """Find edges whose ``_from`` or ``_to`` entity is absent from the entity set.

    Arango tolerates such edges; Neo4j cannot store a relationship without both
    endpoint nodes, so they are expected to be absent after loading.

    Args:
        entity_ids: Every entity ``_id`` in the source.
        edges: Source edge documents.

    Returns:
        Records ``{id, from, to, predicate, missing_endpoint}``
        (``missing_endpoint`` lists the absent endpoint ids).
    """
    out = []
    for e in edges:
        missing = [x for x in (e.get("_from"), e.get("_to")) if x not in entity_ids]
        if missing:
            out.append(
                {
                    "id": e["_id"],
                    "from": e.get("_from"),
                    "to": e.get("_to"),
                    "predicate": e.get("predicate"),
                    "missing_endpoint": missing,
                }
            )
    return out


def manifest_mismatches(counts: dict, manifest: dict | None) -> dict:
    """Compare reader counts to the stage manifest's independent counts.

    Args:
        counts: Per-kind counts (``chunk``, ``meta``, ``entity``, ``edge``).
        manifest: Stage manifest (``qdrant_points``, ``entities``, ``edges``)
            or None to skip.

    Returns:
        ``{name: (reader_count, manifest_count)}`` for each disagreement.
    """
    if manifest is None:
        return {}
    got = {
        "qdrant_points": counts.get("chunk", 0) + counts.get("meta", 0),
        "entities": counts.get("entity", 0),
        "edges": counts.get("edge", 0),
    }
    return {k: (got[k], manifest[k]) for k in got if got[k] != manifest.get(k)}


def _canon(obj) -> str:
    """Canonical JSON text (sorted keys, compact)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(obj) -> str:
    """sha256 hex of the canonical JSON of ``obj``."""
    return hashlib.sha256(_canon(obj).encode()).hexdigest()


def _export(source: Source) -> Iterator[tuple[str, str, tuple[str, ...]]]:
    """Yield ``(record_id, hash, count_tags)`` for every record of a source."""
    for p in source.iter_points():
        pid = str(p["id"])
        if p["payload"].get("kind") == META_KIND:
            yield f"meta:{pid}", _sha(meta_point_to_node(p)), ("meta",)
        else:
            rec = {"id": pid, "payload": p["payload"], "vector": vector_bytes(p["vector"]).hex()}
            yield f"chunk:{pid}", _sha(rec), ("chunk",)
    for e in source.iter_entities():
        doc = {k: v for k, v in e.items() if k != "_rev"}
        tags = ("entity", f"entity_type:{doc.get('type')}")
        yield f"entity:{doc['_id']}", _sha(doc), tags
    for e in source.iter_edges():
        doc = {k: v for k, v in e.items() if k != "_rev"}
        yield f"edge:{doc['_id']}", _sha(doc), ("edge", f"predicate:{doc.get('predicate')}")


def canonical_records(source: Source) -> Iterator[tuple[str, str]]:
    """Yield ``(record_id, sha256_of_canonical_json)`` for a source.

    Args:
        source: Any object implementing the :class:`Source` protocol.

    Yields:
        Record ids prefixed by kind (``chunk:``, ``meta:``, ``entity:``,
        ``edge:``) and the hex digest of their canonical form, vectors hashed
        as float32 bytes.
    """
    for rid, digest, _ in _export(source):
        yield rid, digest


def _scan(source: Source) -> tuple[dict, list, dict]:
    """Return ``(id->hash, duplicate ids, counts)`` for one side."""
    hashes: dict[str, str] = {}
    dups: list[str] = []
    counts: dict[str, int] = {k: 0 for k in ("chunk", "meta", "entity", "edge")}
    for rid, digest, tags in _export(source):
        if rid in hashes:
            dups.append(f"{rid}#duplicate")
            continue
        hashes[rid] = digest
        for t in tags:
            counts[t] = counts.get(t, 0) + 1
    return hashes, dups, counts


def compare(a: Source, b: Source, manifest: dict | None = None) -> FidelityResult:
    """Compare two sources record by record.

    Args:
        a: Reference side (battery Qdrant + Arango).
        b: Side under test (Neo4j through the inverse mappings).
        manifest: Optional stage manifest; when given, side A's counts must
            equal its independent Qdrant/Arango counts.
        (Edges dangling in side A's own entity set are expected-missing on B.)

    Returns:
        A :class:`FidelityResult`; ``ok`` requires no differences and non-zero
        chunk, entity and edge counts, so an empty load cannot pass.
    """
    ha, dups_a, ca = _scan(a)
    hb, dups_b, cb = _scan(b)
    dangling = dangling_edges({e["_id"] for e in a.iter_entities()}, a.iter_edges())
    expected = {f"edge:{d['id']}" for d in dangling}
    unexpected_present = sorted(expected & set(hb))
    missing = sorted(set(ha) - set(hb) - expected)
    extra = sorted((set(hb) - set(ha)) | set(dups_b) | set(unexpected_present))
    changed = sorted(r for r in set(ha) & set(hb) if ha[r] != hb[r])
    nonzero = all(ca[k] > 0 for k in REQUIRED_KINDS)
    mm = manifest_mismatches(ca, manifest)
    expected_b = dict(ca)
    for d in dangling:
        expected_b["edge"] -= 1
        expected_b[f"predicate:{d['predicate']}"] -= 1
    ok = nonzero and not (missing or extra or changed or dups_a or mm) and expected_b == cb
    return FidelityResult(ok, ca, cb, missing, extra, changed, mm, dangling)


class LiveSource:
    """Battery stack reader: Qdrant scroll (with vectors) + streamed Arango cursors."""

    def __init__(self, manifest: dict, names: dict, arango_password: str, batch: int = 1000):
        """Create the reader.

        Args:
            manifest: Dataset manifest (``qdrant_collection``, ``arango_database``).
            names: Resolved schema names (``entities``, ``relationships``).
            arango_password: Battery Arango root password.
            batch: Qdrant scroll page size.
        """
        from tests.neo4j_eval.safety import assert_test_endpoint
        from tests.neo4j_eval.stage_data import ARANGO_URL, ARANGO_USER, QDRANT_URL

        for url in (QDRANT_URL, ARANGO_URL):
            assert_test_endpoint(url)
        self.qdrant_url, self.collection, self.batch = (
            QDRANT_URL,
            manifest["qdrant_collection"],
            batch,
        )
        self.names = names
        from arango import ArangoClient

        self.db = ArangoClient(hosts=ARANGO_URL).db(
            manifest["arango_database"], username=ARANGO_USER, password=arango_password
        )

    def iter_points(self) -> Iterator[dict]:
        """Scroll every Qdrant point with payload and vector."""
        import httpx

        offset = None
        while True:
            body = {"limit": self.batch, "with_payload": True, "with_vector": True}
            if offset is not None:
                body["offset"] = offset
            r = httpx.post(
                f"{self.qdrant_url}/collections/{self.collection}/points/scroll",
                json=body,
                timeout=600,
            )
            r.raise_for_status()
            res = r.json()["result"]
            yield from res["points"]
            offset = res.get("next_page_offset")
            if offset is None:
                return

    def _stream(self, collection: str) -> Iterator[dict]:
        """Stream a whole Arango collection."""
        yield from self.db.aql.execute(
            "FOR d IN @@c RETURN d", bind_vars={"@c": collection}, batch_size=5000, stream=True
        )

    def iter_entities(self) -> Iterator[dict]:
        """Stream entity documents."""
        return self._stream(self.names["entities"])

    def iter_edges(self) -> Iterator[dict]:
        """Stream edge documents."""
        return self._stream(self.names["relationships"])


class Neo4jSource:
    """Neo4j reader that applies the inverse mappings."""

    def __init__(self, driver, database: str | None = None):
        """Create the reader.

        Args:
            driver: A connected ``neo4j`` driver.
            database: Database name (default database when None).
        """
        self.driver, self.database = driver, database

    def _run(self, query: str) -> Iterator:
        """Stream records of a read query."""
        with self.driver.session(database=self.database, fetch_size=2000) as s:
            yield from s.run(query)

    def iter_points(self) -> Iterator[dict]:
        """Yield chunk points and the meta point reconstructed from nodes.

        The loader's ``qdrant_collection`` stamp on the meta node is load metadata,
        not source data, so it is dropped before comparison.
        """
        for rec in self._run("MATCH (c:Chunk) RETURN properties(c) AS p"):
            yield chunk_to_point(dict(rec["p"]))
        for rec in self._run("MATCH (m:CollectionMeta) RETURN properties(m) AS p"):
            props = dict(rec["p"])
            payload = {
                k: v for k, v in props.items() if k not in ("id", NULL_FIELDS, COLLECTION_BINDING)
            }
            payload.update({k: None for k in props.get(NULL_FIELDS, [])})
            yield {"id": props["id"], "payload": payload, "vector": []}

    def iter_entities(self) -> Iterator[dict]:
        """Yield entities; a missing type label is flagged so the hash differs."""
        from neo4j_mapping import node_to_entity

        for rec in self._run("MATCH (e:Entity) RETURN properties(e) AS p, labels(e) AS l"):
            doc = node_to_entity(dict(rec["p"]))
            t = doc.get("type")
            if isinstance(t, str) and t not in rec["l"]:
                doc["_label_mismatch"] = rec["l"]
            yield doc

    def iter_edges(self) -> Iterator[dict]:
        """Yield edges with direction/type taken from the graph topology."""
        from neo4j_mapping import rel_to_edge

        q = (
            "MATCH (a:Entity)-[r]->(b:Entity) "
            "RETURN properties(r) AS p, type(r) AS t, a.id AS a, b.id AS b"
        )
        for rec in self._run(q):
            doc = rel_to_edge(dict(rec["p"]))
            doc["_from"], doc["_to"] = rec["a"], rec["b"]
            if doc.get("predicate") != rec["t"]:
                doc["_type_mismatch"] = rec["t"]
            yield doc


def run(dataset: str) -> tuple[FidelityResult, dict]:
    """Run the live comparison for a dataset.

    Args:
        dataset: ``P`` or ``C``.

    Returns:
        ``(result, manifest)``.
    """
    from neo4j import GraphDatabase
    from tests.neo4j_eval.safety import assert_test_endpoint
    from tests.neo4j_eval.stage_data import _consumer, load_test_env

    assert_test_endpoint(BOLT_URL)
    manifest = json.loads((SCRATCH_ROOT / dataset / "manifest.json").read_text())
    env = load_test_env()
    names = _consumer()[2].resolve_schema_names("v3")
    a = LiveSource(manifest, names, env["ARANGO_ROOT_PASSWORD"])
    with GraphDatabase.driver(BOLT_URL, auth=("neo4j", env["NEO4J_PASSWORD"])) as driver:
        return compare(a, Neo4jSource(driver), manifest), manifest


def main(argv: list[str] | None = None) -> int:
    """CLI entry: exit 0 only when the fidelity gate passes.

    Args:
        argv: Argument list (defaults to ``sys.argv[1:]``).

    Returns:
        Process exit code.
    """
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dataset", required=True, choices=["P", "C"])
    args = ap.parse_args(argv)
    secure_scratch_root(SCRATCH_ROOT)
    result, manifest = run(args.dataset)
    report = {
        "dataset": args.dataset,
        "ok": result.ok,
        "counts": result.counts,
        "counts_b": result.counts_b,
        "missing": result.missing[:20],
        "n_missing": len(result.missing),
        "extra": result.extra[:20],
        "n_extra": len(result.extra),
        "changed": result.changed[:20],
        "n_changed": len(result.changed),
        "manifest_mismatch": result.manifest_mismatch,
        "dangling_source_edges": result.dangling_source_edges,
        "manifest_counts": {k: manifest.get(k) for k in ("qdrant_points", "entities", "edges")},
    }
    (SCRATCH_ROOT / args.dataset / "fidelity.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
