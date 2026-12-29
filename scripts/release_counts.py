"""Count what each release holds in a store, and write them to docs/release-counts.json.

For each release, every number is scoped by that release alone, the way the engine scopes it:

- ``points``: Qdrant points whose ``release`` payload names it;
- ``entities``: graph entities whose ``releases`` list names it;
- ``edges``: graph edges with a provenance entry for it;
- ``entity_types``: distinct ``type`` values among those entities;
- ``predicates``: distinct ``predicate`` values among those edges;
- ``relationships_per_entity``: ``edges / entities``, to one decimal place.

An entity or edge that two releases share counts once in each, so the releases' numbers do not
add up to the store's totals.

Usage, from the repo root, against a store that holds every release (the local install's
stores unless told otherwise; nothing is written to them)::

    ARANGO_ROOT_PASSWORD=... python scripts/release_counts.py
    python scripts/release_counts.py --qdrant-url URL --arango-url URL \\
        --collection NAME --database NAME --releases zurich,australia,brazil

The Arango password is read from ``ARANGO_ROOT_PASSWORD`` (as ``consumer/.env`` names it),
never from the command line. The releases default to every ``release`` value the Qdrant
collection's points carry.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Count with THIS checkout's code, as scripts/readme_shots.py draws with it.
for _path in (str(ROOT / "src"), str(ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import httpx  # noqa: E402

from consumer import qdrant_key, writers  # noqa: E402
from embeddington.apply.schema_names import resolve_schema_names  # noqa: E402
from installer import import_step  # noqa: E402

OUT = ROOT / "docs" / "release-counts.json"
_DISTINCT = "FOR d IN @@col FILTER {where} COLLECT v = d.{field} FILTER v != null RETURN v"
_ENTITY_FILTER = "IS_ARRAY(d.releases) AND @release IN d.releases"
_EDGE_FILTER = "IS_ARRAY(d.provenance) AND @release IN d.provenance[*].release"


def store_releases(qdrant_url: str, collection: str) -> list[str]:
    """Every ``release`` value the collection's points carry, sorted.

    Args:
        qdrant_url: Qdrant base URL.
        collection: The collection.

    Returns:
        The release names (Qdrant's exact facet on the ``release`` payload index).

    Raises:
        httpx.HTTPStatusError: Qdrant refused the facet (no ``release`` index, no collection).
    """
    resp = httpx.post(
        f"{qdrant_url.rstrip('/')}/collections/{collection}/facet",
        json={"key": "release", "exact": True, "limit": 1000},
        headers=qdrant_key.headers(qdrant_url),
        timeout=300,
    )
    resp.raise_for_status()
    return sorted(hit["value"] for hit in resp.json()["result"]["hits"])


def _distinct(arango, collection: str, where: str, field: str, release: str) -> int:
    """How many distinct non-null ``field`` values the documents ``where`` selects hold."""
    query = _DISTINCT.format(where=where, field=field)
    rows = arango._db.aql.execute(query, bind_vars={"@col": collection, "release": release})
    return sum(1 for _ in rows)


def release_counts(qdrant, arango, release: str) -> dict:
    """One release's numbers (see the module docstring).

    Args:
        qdrant: A ``consumer.writers.QdrantConsumerWriter``.
        arango: A ``consumer.writers.ArangoConsumerWriter`` bound to the KG's collections.
        release: The release's name.

    Returns:
        ``points``, ``entities``, ``edges``, ``entity_types``, ``predicates`` and
        ``relationships_per_entity``.
    """
    entities = arango.count_entities_tagged(release)
    edges = arango.count_edges_with_release(release)
    return {
        "points": qdrant.count_points_in_release(release),
        "entities": entities,
        "edges": edges,
        "entity_types": _distinct(arango, arango._entities_name, _ENTITY_FILTER, "type", release),
        "predicates": _distinct(
            arango, arango._relationships_name, _EDGE_FILTER, "predicate", release
        ),
        "relationships_per_entity": round(edges / entities, 1) if entities else 0.0,
    }


def main(argv: list[str] | None = None) -> int:
    """Count each release, print a table and write the JSON file.

    Args:
        argv: Command-line arguments (default: ``sys.argv[1:]``).

    Returns:
        The exit status: 0, or 1 when a release holds no point or no entity (it is not in
        the store, so its numbers would be wrong to publish; nothing is written then).
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--qdrant-url", default=import_step.QDRANT_URL)
    parser.add_argument("--collection", default=import_step.COLLECTION)
    parser.add_argument("--arango-url", default=import_step.ARANGO_URL)
    parser.add_argument("--database", default=import_step.ARANGO_DB)
    parser.add_argument("--username", default="root")
    parser.add_argument("--kg-schema", default="v3")
    parser.add_argument("--releases", help="names joined by commas (default: the store's)")
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args(argv)

    names = resolve_schema_names(args.kg_schema)
    qdrant = writers.QdrantConsumerWriter.connect(args.qdrant_url, args.collection)
    arango = writers.ArangoConsumerWriter.connect(
        args.arango_url,
        args.database,
        args.username,
        os.environ.get("ARANGO_ROOT_PASSWORD", ""),
        entities=names["entities"],
        relationships=names["relationships"],
    )
    releases = (
        [r.strip() for r in args.releases.split(",") if r.strip()]
        if args.releases
        else store_releases(args.qdrant_url, args.collection)
    )
    counts = {release: release_counts(qdrant, arango, release) for release in releases}

    fields = list(next(iter(counts.values()))) if counts else []
    print(f"{'release':<12}" + "".join(f"{f:>26}" for f in fields))
    for release, row in counts.items():
        print(f"{release:<12}" + "".join(f"{row[f]:>26,}" for f in fields))
    missing = [r for r, row in counts.items() if not row["points"] or not row["entities"]]
    if missing or not counts:
        print(f"not written: the store holds nothing of {', '.join(missing) or 'any release'}")
        return 1
    args.out.write_text(json.dumps({"releases": counts}, indent=2, sort_keys=True) + "\n")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
