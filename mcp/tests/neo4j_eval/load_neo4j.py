"""Load a staged dataset (P or C) from the battery stack into the Neo4j test DB (#149).

No re-encoding: Qdrant vectors are copied as stored, Arango documents are
mapped losslessly by :mod:`neo4j_mapping`. The loader wipes ONLY the Neo4j test
database and may connect ONLY to ``bolt://localhost:19414``. Per-phase timings
are written to ``<scratch>/<dataset>/load_timings.json`` (``$NEO4J_EVAL_SCRATCH``).

CLI::

    python -m tests.neo4j_eval.load_neo4j --dataset {P|C} [--vector-quantization {on,off}]
    python -m tests.neo4j_eval.load_neo4j --dataset {P|C} --rebuild-vector-index \\
        --vector-quantization {on,off}
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
import time
from pathlib import Path
from typing import Iterable, Iterator
from urllib.parse import urlparse

from neo4j_mapping import (
    COLLECTION_BINDING,
    edge_to_rel,
    entity_to_node,
    meta_point_to_node,
    point_to_chunk,
    safe_label,
)
from tests.neo4j_eval.fidelity import dangling_edges
from tests.neo4j_eval.safety import SCRATCH_ROOT as _SAFETY_SCRATCH_ROOT
from tests.neo4j_eval.safety import assert_test_endpoint, preflight, secure_scratch_root

SCRATCH_ROOT = _SAFETY_SCRATCH_ROOT
BOLT_URL = "bolt://localhost:19414"
EMBED_DIM = 1024

SCHEMA_STATEMENTS = [
    "CREATE CONSTRAINT entity_id IF NOT EXISTS FOR (e:Entity) REQUIRE e.id IS UNIQUE",
    "CREATE CONSTRAINT chunk_id IF NOT EXISTS FOR (c:Chunk) REQUIRE c.id IS UNIQUE",
]
NON_VECTOR_INDEX_STATEMENTS = [
    "CREATE INDEX entity_type IF NOT EXISTS FOR (e:Entity) ON (e.type)",
    # `simple` analyzer (maximal letter runs, lowercased): its tokens are a
    # superset-friendly split of Qdrant's word tokenizer, which the lexical lane
    # needs to reproduce MatchText (see mcp/neo4j_vector_client.py).
    "CREATE FULLTEXT INDEX chunk_text_ft IF NOT EXISTS FOR (c:Chunk) ON EACH [c.chunk_text] "
    "OPTIONS {indexConfig: {`fulltext.analyzer`: 'simple'}}",
    # find_entities (mcp/neo4j_kg_client.py) reproduces the entities_v3_search view:
    # `name_text_en` holds Python-emulated text_en tokens (already lowercased, accent-
    # stripped, Porter2-stemmed), so the index must only split on whitespace;
    # `name_norm` (norm_en) serves the exact/prefix/substring arm via the TEXT index.
    "CREATE FULLTEXT INDEX entity_name_ft IF NOT EXISTS FOR (e:Entity) ON EACH [e.name_text_en] "
    "OPTIONS {indexConfig: {`fulltext.analyzer`: 'whitespace'}}",
    "CREATE TEXT INDEX entity_name_norm IF NOT EXISTS FOR (e:Entity) ON (e.name_norm)",
]


def vector_index_statement(quantization: bool = False) -> str:
    """DDL for the ``chunk_embedding`` vector index with explicit quantization.

    Neo4j 5.26 enables quantization by default; the evaluation sets it
    explicitly so recall and memory can be measured both ways.

    Args:
        quantization: Value for ``vector.quantization.enabled``.

    Returns:
        The ``CREATE VECTOR INDEX`` statement.
    """
    return (
        "CREATE VECTOR INDEX chunk_embedding IF NOT EXISTS FOR (c:Chunk) ON (c.embedding) "
        f"OPTIONS {{indexConfig: {{`vector.dimensions`: {EMBED_DIM}, "
        "`vector.similarity_function`: 'cosine', "
        f"`vector.quantization.enabled`: {'true' if quantization else 'false'}}}}}"
    )


# Default index set (quantization off), kept for callers that read the DDL.
INDEX_STATEMENTS = NON_VECTOR_INDEX_STATEMENTS + [vector_index_statement(False)]


class LoadError(RuntimeError):
    """Raised when the loaded graph does not match the source counts."""


def assert_loader_target(url: str) -> None:
    """Allow only the Neo4j test Bolt endpoint.

    Args:
        url: Bolt URL the loader is about to wipe and write.

    Raises:
        UnsafeEndpointError: If ``url`` is not an allowed loopback test endpoint.
        ValueError: If it is not exactly ``bolt://localhost:19414``.
    """
    assert_test_endpoint(url)
    p = urlparse(url)
    if (p.scheme, p.hostname, p.port) != ("bolt", "localhost", 19414):
        raise ValueError(f"loader may only write to {BOLT_URL}, not {url!r}")


def check_source_counts(chunks: int, meta: int, entities: int, edges: int, manifest: dict) -> None:
    """Check what the loader read against the stage manifest's independent counts.

    Args:
        chunks: Chunk nodes written.
        meta: Meta nodes written.
        entities: Entities written.
        edges: Edges read from the source.
        manifest: Stage manifest.

    Raises:
        LoadError: If the source read was short (or long) of the manifest.
    """
    from tests.neo4j_eval.fidelity import manifest_mismatches

    bad = manifest_mismatches(
        {"chunk": chunks, "meta": meta, "entity": entities, "edge": edges}, manifest
    )
    if bad:
        raise LoadError(f"source read disagrees with manifest: {bad}")


def record_dangling(
    dataset: str, dangling: list[dict], seen: int, created: int, root: Path | None = None
) -> None:
    """Persist skipped dangling edges and reject any unexplained drop.

    Args:
        dataset: ``P`` or ``C``.
        dangling: Records of source edges with a missing endpoint entity.
        seen: Edges read from the source.
        created: Relationships written.
        root: Scratch root (defaults to ``SCRATCH_ROOT``).

    Raises:
        LoadError: If ``created + len(dangling) != seen``.
    """
    root = root or SCRATCH_ROOT
    if dangling:
        (root / dataset / "dangling_edges.json").write_text(json.dumps(dangling, indent=2) + "\n")
        print(
            f"WARNING: {len(dangling)} source edges have a missing endpoint entity and were not "
            f"loaded (see dangling_edges.json)",
            flush=True,
        )
    if created + len(dangling) != seen:
        raise LoadError(f"{seen - created - len(dangling)} edges dropped without explanation")


def batched(items: Iterable, size: int) -> Iterator[list]:
    """Yield lists of at most ``size`` items.

    Args:
        items: Any iterable.
        size: Batch size (> 0).

    Yields:
        Successive lists.
    """
    it = iter(items)
    while chunk := list(itertools.islice(it, size)):
        yield chunk


def distinct_labels(rows: Iterable[dict], key: str) -> set[str]:
    """Collect the distinct non-null string values of ``key``.

    Args:
        rows: Source documents.
        key: Field name (``type`` or ``predicate``).

    Returns:
        The source's own distinct set (the allow-list for ``safe_label``).
    """
    return {r[key] for r in rows if isinstance(r.get(key), str)}


def group_by_label(
    rows: Iterable[dict], key: str, allowed: set[str]
) -> dict[str | None, list[dict]]:
    """Group rows by a validated label value; null values group under ``None``.

    Args:
        rows: Documents.
        key: Field holding the label.
        allowed: Source distinct set.

    Returns:
        Mapping label -> rows.

    Raises:
        ValueError: If a value fails ``safe_label``.
    """
    out: dict[str | None, list[dict]] = {}
    for r in rows:
        v = r.get(key)
        out.setdefault(None if v is None else safe_label(v, allowed), []).append(r)
    return out


def wipe(driver) -> None:
    """Delete all data, indexes and constraints of the Neo4j test database."""
    with driver.session() as s:
        s.run("MATCH (n) CALL { WITH n DETACH DELETE n } IN TRANSACTIONS OF 10000 ROWS").consume()
        for rec in list(s.run("SHOW CONSTRAINTS YIELD name")):
            s.run(f"DROP CONSTRAINT `{rec['name']}` IF EXISTS").consume()
        for rec in list(s.run("SHOW INDEXES YIELD name, type WHERE type <> 'LOOKUP'")):
            s.run(f"DROP INDEX `{rec['name']}` IF EXISTS").consume()


def _stream(db, collection: str) -> Iterator[dict]:
    """Stream an Arango collection."""
    yield from db.aql.execute(
        "FOR d IN @@c RETURN d", bind_vars={"@c": collection}, batch_size=5000, stream=True
    )


def _distinct(db, collection: str, field: str) -> set[str]:
    """Distinct non-null string values of a field via AQL."""
    q = "FOR d IN @@c FILTER IS_STRING(d.@f) RETURN DISTINCT d.@f"
    return set(db.aql.execute(q, bind_vars={"@c": collection, "f": field}))


def _run_all(driver, statements: list[str]) -> None:
    """Run schema statements in one session."""
    with driver.session() as s:
        for q in statements:
            s.run(q).consume()


def load_chunks(driver, points: Iterable[dict], batch_size: int = 500) -> tuple[int, int]:
    """Write Chunk nodes and the CollectionMeta node (never indexed).

    Args:
        driver: Neo4j driver.
        points: Qdrant points with vectors.
        batch_size: Rows per transaction.

    Returns:
        ``(chunks, meta_nodes)`` written.
    """
    n = meta = 0
    with driver.session() as s:
        pending: list[dict] = []
        for p in points:
            props = point_to_chunk(p)
            if props is None:
                s.run("CREATE (m:CollectionMeta) SET m = $p", p=meta_point_to_node(p)).consume()
                meta += 1
                continue
            pending.append(props)
            if len(pending) >= batch_size:
                s.run("UNWIND $rows AS p CREATE (c:Chunk) SET c = p", rows=pending).consume()
                n += len(pending)
                pending = []
        if pending:
            s.run("UNWIND $rows AS p CREATE (c:Chunk) SET c = p", rows=pending).consume()
            n += len(pending)
    return n, meta


def bind_collection(driver, collection: str) -> None:
    """Stamp the source Qdrant collection on the single CollectionMeta node.

    :class:`neo4j_vector_client.Neo4jVectorClient` fails closed unless the requested
    collection equals this stamp, so a database loaded from dataset C
    (``technology_c``) can never answer as ``technology``.

    Args:
        driver: Neo4j driver.
        collection: The manifest's ``qdrant_collection``.

    Raises:
        LoadError: Unless exactly one CollectionMeta node exists.
    """
    with driver.session() as s:
        rec = s.run(
            f"MATCH (m:CollectionMeta) SET m.{COLLECTION_BINDING} = $c RETURN count(m) AS n",
            c=collection,
        ).single()
    n = rec["n"] if rec else 0
    if n != 1:
        raise LoadError(f"expected exactly one CollectionMeta node to bind, found {n}")


def load_entities(driver, docs: Iterable[dict], types: set[str], batch_size: int = 2000) -> int:
    """Write Entity nodes labelled by their ``type``.

    Args:
        driver: Neo4j driver.
        docs: Arango entity documents.
        types: Source distinct ``type`` set.
        batch_size: Rows per transaction.

    Returns:
        Entities written.
    """
    n = 0
    with driver.session() as s:
        for b in batched(docs, batch_size):
            for label, rows in group_by_label(b, "type", types).items():
                extra = f":`{label}`" if label else ""
                s.run(
                    f"UNWIND $rows AS p CREATE (n:Entity{extra}) SET n = p",
                    rows=[entity_to_node(r) for r in rows],
                ).consume()
                n += len(rows)
    return n


def load_edges(
    driver,
    docs: Iterable[dict],
    predicates: set[str],
    batch_size: int = 2000,
    entity_ids: set | None = None,
    dangling: list | None = None,
) -> tuple[int, int]:
    """Write relationships, one Neo4j type per predicate.

    Args:
        driver: Neo4j driver.
        docs: Arango edge documents.
        predicates: Source distinct ``predicate`` set.
        batch_size: Rows per transaction.
        entity_ids: Source entity ``_id`` set; when given, edges with an absent
            endpoint are skipped and recorded instead of written.
        dangling: List that receives the skipped edges' records.

    Returns:
        ``(seen, created)``; ``seen - created`` is the number of skipped
        dangling edges plus any unexplained drop.
    """
    seen = created = 0
    with driver.session() as s:
        for b in batched(docs, batch_size):
            seen += len(b)
            if entity_ids is not None:
                bad = dangling_edges(entity_ids, b)
                if bad:
                    if dangling is not None:
                        dangling.extend(bad)
                    skip = {d["id"] for d in bad}
                    b = [r for r in b if r["_id"] not in skip]
            for pred, rows in group_by_label(b, "predicate", predicates).items():
                if pred is None:
                    raise ValueError("edge without predicate cannot get a relationship type")
                res = s.run(
                    "UNWIND $rows AS r MATCH (a:Entity {id: r.from_id}) "
                    "MATCH (b:Entity {id: r.to_id}) "
                    f"CREATE (a)-[x:`{pred}`]->(b) SET x = r",
                    rows=[edge_to_rel(r) for r in rows],
                ).consume()
                created += res.counters.relationships_created
    return seen, created


def compute_degree(driver) -> None:
    """Store the undirected incident edge count on every Entity."""
    with driver.session() as s:
        s.run(
            "MATCH (e:Entity) CALL { WITH e SET e.degree = COUNT { (e)--() } } "
            "IN TRANSACTIONS OF 10000 ROWS"
        ).consume()


def build_indexes(driver, vector_quantization: bool = False) -> None:
    """Create the range, full-text and vector indexes and wait until online.

    Args:
        driver: Neo4j driver.
        vector_quantization: ``vector.quantization.enabled`` for ``chunk_embedding``.
    """
    with driver.session() as s:
        for stmt in NON_VECTOR_INDEX_STATEMENTS + [vector_index_statement(vector_quantization)]:
            s.run(stmt).consume()
        s.run("CALL db.awaitIndexes(7200)").consume()


def rebuild_vector_index(driver, quantization: bool) -> dict:
    """Drop and recreate ONLY the ``chunk_embedding`` index, then wait for it.

    Lets the perf task compare quantization on/off without a full reload; no
    data, constraint or other index is touched.

    Args:
        driver: Neo4j driver (test DB).
        quantization: ``vector.quantization.enabled`` for the new index.

    Returns:
        ``{"vector_quantization": bool, "seconds": float}`` (build time).
    """
    start = time.monotonic()
    with driver.session() as s:
        s.run("DROP INDEX chunk_embedding IF EXISTS").consume()
        s.run(vector_index_statement(quantization)).consume()
        s.run("CALL db.awaitIndexes(7200)").consume()
    return {"vector_quantization": quantization, "seconds": round(time.monotonic() - start, 3)}


def _open_driver():
    """Driver for the Neo4j test DB only (target asserted first)."""
    from neo4j import GraphDatabase
    from tests.neo4j_eval.stage_data import load_test_env

    assert_loader_target(BOLT_URL)
    return GraphDatabase.driver(BOLT_URL, auth=("neo4j", load_test_env()["NEO4J_PASSWORD"]))


def load(
    dataset: str,
    driver=None,
    db=None,
    names: dict | None = None,
    qdrant_points=None,
    vector_quantization: bool = False,
) -> dict:
    """Wipe the Neo4j test DB and load a staged dataset.

    Args:
        dataset: ``P`` or ``C``.
        driver: Optional pre-built driver (tests).
        db: Optional Arango database handle (tests).
        names: Optional resolved schema names.
        qdrant_points: Optional point iterable overriding the live scroll.
        vector_quantization: ``vector.quantization.enabled`` for the vector
            index (default off); recorded in ``load_timings.json``.

    Returns:
        The timings/counts dict (also written to ``load_timings.json``).

    Raises:
        LoadError: If written counts do not match the source.
    """
    from tests.neo4j_eval.fidelity import LiveSource
    from tests.neo4j_eval.stage_data import _consumer, load_test_env

    manifest = json.loads((SCRATCH_ROOT / dataset / "manifest.json").read_text())
    env = load_test_env()
    names = names or _consumer()[2].resolve_schema_names("v3")
    src = LiveSource(manifest, names, env["ARANGO_ROOT_PASSWORD"])
    db = db or src.db
    own_driver = driver is None
    if own_driver:
        from neo4j import GraphDatabase

        assert_loader_target(BOLT_URL)
        driver = GraphDatabase.driver(BOLT_URL, auth=("neo4j", env["NEO4J_PASSWORD"]))
    t: dict = {}

    def phase(name: str, fn):
        start = time.monotonic()
        out = fn()
        t[name] = round(time.monotonic() - start, 3)
        print(f"{name}: {t[name]}s", flush=True)
        return out

    try:
        phase("wipe", lambda: wipe(driver))
        phase("constraints", lambda: _run_all(driver, SCHEMA_STATEMENTS))
        chunks, meta = phase(
            "import_chunks", lambda: load_chunks(driver, qdrant_points or src.iter_points())
        )
        phase("bind_collection", lambda: bind_collection(driver, manifest["qdrant_collection"]))
        types = _distinct(db, names["entities"], "type")
        preds = _distinct(db, names["relationships"], "predicate")
        entity_ids: set = set()

        def entity_docs():
            for d in _stream(db, names["entities"]):
                entity_ids.add(d["_id"])
                yield d

        ents = phase("import_entities", lambda: load_entities(driver, entity_docs(), types))
        dangling: list = []
        seen, created = phase(
            "import_edges",
            lambda: load_edges(
                driver,
                _stream(db, names["relationships"]),
                preds,
                entity_ids=entity_ids,
                dangling=dangling,
            ),
        )
        phase("degree", lambda: compute_degree(driver))
        phase("index_build", lambda: build_indexes(driver, vector_quantization))
    finally:
        if own_driver:
            driver.close()
    t["vector_quantization"] = vector_quantization
    t["import_total"] = round(
        sum(t[k] for k in ("import_chunks", "import_entities", "import_edges")), 3
    )
    t["counts"] = {
        "chunks": chunks,
        "meta": meta,
        "entities": ents,
        "edges_seen": seen,
        "edges_created": created,
        "edges_dangling": len(dangling),
        "manifest": {k: manifest.get(k) for k in ("qdrant_points", "entities", "edges")},
    }
    out = SCRATCH_ROOT / dataset / "load_timings.json"
    out.write_text(json.dumps(t, indent=2) + "\n")
    record_dangling(dataset, dangling, seen, created)
    check_source_counts(chunks, meta, ents, seen, manifest)
    return t


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the loader CLI.

    Args:
        argv: Argument list (defaults to ``sys.argv[1:]``).

    Returns:
        Parsed arguments.
    """
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dataset", required=True, choices=["P", "C"])
    ap.add_argument(
        "--vector-quantization",
        choices=["on", "off"],
        default="off",
        help="vector.quantization.enabled for chunk_embedding (default off)",
    )
    ap.add_argument(
        "--rebuild-vector-index",
        action="store_true",
        help="only drop and recreate chunk_embedding; no wipe, no reload",
    )
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry: preflight, then wipe and load (or only rebuild the vector index).

    Args:
        argv: Argument list (defaults to ``sys.argv[1:]``).

    Returns:
        Process exit code.
    """
    args = parse_args(argv)
    quantization = args.vector_quantization == "on"
    preflight()
    secure_scratch_root(SCRATCH_ROOT)
    if args.rebuild_vector_index:
        driver = _open_driver()
        try:
            rec = rebuild_vector_index(driver, quantization)
        finally:
            driver.close()
        (SCRATCH_ROOT / args.dataset / "vector_index_rebuild.json").write_text(
            json.dumps(rec, indent=2) + "\n"
        )
        print(json.dumps(rec, indent=2))
        return 0
    print(json.dumps(load(args.dataset, vector_quantization=quantization), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
