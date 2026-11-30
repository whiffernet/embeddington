"""Neo4j drop-in for :class:`arango_client.ArangoKGClient` (issue #149).

Selected by ``EMBEDDINGTON_STORE=neo4j`` through ``server._get_arango``. Same
sync method signatures, same return shapes, and failures raise
:class:`Neo4jKGError` -- a subclass of :class:`arango_client.ArangoError` -- so
every ``except ArangoError`` in ``server`` and ``enrich`` degrades exactly as it
does for Arango.

Schema it reads (written by ``tests/neo4j_eval/load_neo4j.py`` through
:mod:`neo4j_mapping`): ``(:Entity:<Type>)`` nodes whose ``id`` property is the
Arango ``_id`` (``<entities-collection>/<key>``, unique constraint), relationships typed
by predicate carrying ``predicate``; derived ``name_norm`` (norm_en, TEXT index
``entity_name_norm``) and ``name_text_en`` (text_en tokens, full-text index
``entity_name_ft`` with the ``whitespace`` analyzer).

find_entities. Arango seeds from the active schema's search view::

    ANALYZER(c.name == @needle_lc OR STARTS_WITH(c.name, @needle_lc)
             OR LIKE(c.name, @needle_like), "norm_en")
    OR ANALYZER(TOKENS(@needle, "text_en") ALL == c.name, "text_en")

ranks by ``match_rank`` (exact 3 / prefix 2 / substring 1 / token-only 0 on
``LOWER(name)``) then BM25, caps at ``FIND_CANDIDATE_CAP``, and only then
traverses 1-hop degree to sort ``match_rank DESC, degree DESC``. Here:

* The norm_en arm is ``name_norm CONTAINS needle_lc``. ArangoSearch does not
  analyze the right-hand side of ``==``/``STARTS_WITH``/``LIKE``, which is why
  Arango passes the Python-lowercased needle; equality and prefix imply
  substring, and the LIKE pattern escapes its wildcards, so the three clauses
  are exactly one substring test against the normalized name.
* The text_en arm requires every needle token (:func:`neo4j_mapping.text_en_tokens`,
  the same function that produced ``name_text_en``) as a term of the
  full-text index. A needle with no tokens makes ``[] ALL == c.name``
  vacuously true in ArangoSearch, so every entity is a candidate.
* ``match_rank`` and the two sorts are computed in Cypher with the same
  formulas; the cap is applied before the degree count, as in Arango.
* BM25 is the one thing not reproduced: Lucene's score stands in for
  ArangoSearch's when the candidate pool overflows the cap (see
  ``KNOWN_FIND_DIFFS`` in ``tests/test_neo4j_kg_client.py``).

Degree. ``LENGTH(FOR x IN 1..1 ANY e GRAPH g RETURN 1)`` counts every incident
edge once, and a self-loop once per direction it is found in. Degree is
computed at query time as non-loop incident relationships plus
``SELF_LOOP_DEGREE_WEIGHT`` per loop; the integration test
``test_self_loop_degree_parity`` pins the weight against Arango.

neighbors / neighbors_stratified. Arango's AQL is
``FOR v, e IN 1..@depth ANY @start GRAPH @graph`` with the default uniqueness
(uniqueVertices "none", uniqueEdges "path"): every path is a row ``(v, e)`` of
its last vertex and last edge, the same edge may come back from many paths, and
the start vertex can reappear at depth 2. The type/coverage FILTERs on ``e``
filter emitted rows only; they never prune the walk. Rows are then sorted,
capped, ranked per predicate and capped again (see the method docstrings), and
Python keeps the first row per vertex id and per edge key.

The Cypher reproduces that row multiset without enumerating paths. An "ANY
occurrence" of vertex ``x`` is ``(r, other end)`` for each incident non-loop
relationship plus ``SELF_LOOP_DEGREE_WEIGHT`` copies of each self-loop. For
each neighbor ``a`` of the start with its occurrence list ``e1s``:

* depth 1 emits ``(a, e1)`` once per occurrence;
* depth 2 emits ``(b, e2)`` for each occurrence of ``a`` with weight
  ``size([x IN e1s WHERE x <> e2])`` -- the number of first hops a path can take
  without reusing ``e2`` (uniqueEdges "path");
* depth 3 likewise with weight ``size([x IN e1s WHERE x <> e2 AND x <> e3])``
  and ``e3 <> e2``.

Weighted rows go through ``ORDER BY ... LIMIT $pool_cap`` (a top-K heap, never a
materialized path list; each row carries weight >= 1, so the top ``pool_cap``
rows always cover Arango's ``pool_cap``-row pool) and only then are summed per
``(v, e)``. :func:`rank_neighbor_rows` expands the weights, cuts the pool at
exactly ``pool_cap`` rows and applies the per-predicate rank and final sort in
Python. A second query fetches full properties for the returned rows only, so
``provenance_json`` is parsed once per returned edge, and every edge goes
through ``arango_client._apply_edge_view`` -- the same function Arango's
results go through. Rows equal on every Arango sort key have no specified
order in AQL; here they are ordered by edge key, then vertex id, then pool
position (the parity tests prove any difference against Arango is such a tie).

shortest_path. Arango enumerates ``K_SHORTEST_PATHS`` (Yen: loopless, ascending
length), filters by coverage_only BEFORE ``LIMIT 20``, and only then -- in Python, on the
20 finished candidates -- drops paths over ``max_hops``, suppresses Release-mediated
ones and abstains on hub intermediates. The Cypher reproduces exactly that, not a
"hub-free shortest path": ``SHORTEST 20`` over ``{1,max_hops}`` coverage-passing
relationships (inline predicate, pruned during the search) with a loopless pre-filter
(Neo4j selects among trails), and the same Python post-processing. Applying the
Release/hub rules inside the search would find a clean 21st path where Arango abstains.

No writes: this module only issues read queries.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

try:
    from . import config
    from .arango_client import (
        FIND_CANDIDATE_CAP,
        NEIGHBORS_POOL_CAP,
        PATH_CANDIDATE_CAP,
        PATH_EXCLUDED_INTERMEDIATE_TYPES,
        PATH_HUB_DEGREE_CEILING,
        ArangoError,
        ArangoKGClient,
        _apply_edge_view,
    )
    from .neo4j_mapping import node_to_entity, rel_to_edge, text_en_tokens
except ImportError:  # pragma: no cover — flat-layout import fallback
    import config  # type: ignore[no-redef]
    from arango_client import (  # type: ignore[no-redef,import-not-found]
        FIND_CANDIDATE_CAP,
        NEIGHBORS_POOL_CAP,
        PATH_CANDIDATE_CAP,
        PATH_EXCLUDED_INTERMEDIATE_TYPES,
        PATH_HUB_DEGREE_CEILING,
        ArangoError,
        ArangoKGClient,
        _apply_edge_view,
    )
    from neo4j_mapping import (  # type: ignore[no-redef,import-not-found]
        node_to_entity,
        rel_to_edge,
        text_en_tokens,
    )

logger = logging.getLogger("embeddington.neo4j")

__all__ = [
    "Neo4jKGClient",
    "Neo4jKGError",
    "fulltext_query",
    "path_query",
    "rank_neighbor_rows",
    "stratify_rows",
]

NAME_FULLTEXT_INDEX = "entity_name_ft"
# Times a self-loop counts toward degree. ASSUMPTION, pinned live by
# test_self_loop_degree_parity: Arango's depth-1 ANY traversal looks the vertex
# up in both the _from and the _to edge index, so a loop is yielded twice.
SELF_LOOP_DEGREE_WEIGHT = 2

_RANK = (
    "WITH e, score, toLower(e.name) AS nm "
    "WITH e, score, CASE WHEN nm = $needle_lc THEN 3 "
    "WHEN nm STARTS WITH $needle_lc THEN 2 "
    "WHEN nm CONTAINS $needle_lc THEN 1 ELSE 0 END AS match_rank "
)
_CANDIDATES = (
    "CALL () { "  # explicit empty scope: bare CALL {} is deprecated in 5.x
    "MATCH (e:Entity) WHERE e.name_norm CONTAINS $needle_lc RETURN e, 0.0 AS score "
    "UNION ALL "
    f"CALL db.index.fulltext.queryNodes('{NAME_FULLTEXT_INDEX}', $ft_query) YIELD node, score "
    "WHERE node:Entity RETURN node AS e, score "
    "} "
    "WITH e, max(score) AS score "
)
# A needle with no text_en token: `[] ALL == c.name` matches every document.
_ALL_CANDIDATES = "MATCH (e:Entity) WITH e, 0.0 AS score "
_DEGREE = "COUNT { (e)-[r]-(o) WHERE o <> e } + $loop_weight * COUNT { (e)-[r]->(e) }"
_FIND_TAIL = (
    _RANK + "ORDER BY match_rank DESC, score DESC "
    "LIMIT $cand_cap "
    f"WITH e, match_rank, {_DEGREE} AS degree "
    "ORDER BY match_rank DESC, degree DESC "
    "LIMIT $limit "
    "RETURN e.id AS id, e.name AS name, e.type AS type, "
    "e.source_documents[0..5] AS source_documents, e.releases AS releases, "
    "e.updated_at AS updated_at, degree AS degree"
)
FIND_QUERY = _CANDIDATES + _FIND_TAIL
FIND_ALL_QUERY = _ALL_CANDIDATES + _FIND_TAIL
# Uncapped candidate counts per match_rank (parity diagnostics only).
RANK_HISTOGRAM_QUERY = _CANDIDATES + _RANK + "RETURN match_rank, count(*) AS n"
RANK_HISTOGRAM_ALL_QUERY = _ALL_CANDIDATES + _RANK + "RETURN match_rank, count(*) AS n"

_PRED = "($preds IS NULL OR toUpper(r.predicate) IN $preds)"
COUNT_EDGES_QUERY = (
    "MATCH (e:Entity {id: $start}) "
    f"RETURN COUNT {{ (e)-[r]-(o) WHERE o <> e AND {_PRED} }} "
    f"+ $loop_weight * COUNT {{ (e)-[r]->(e) WHERE {_PRED} }} AS c"
)
GET_ENTITY_QUERY = "MATCH (e:Entity {id: $id}) RETURN properties(e) AS props LIMIT 1"
# schema() reads the token catalog and the count store instead of scanning every
# entity and relationship (~2.6 s on P). The loader writes one label per entity
# `type` and one relationship type per `predicate` (both via safe_label), so the
# non-empty catalog entries ARE the distinct values. The scans below remain as the
# fallback for a catalog name the loader could not have written, and as the
# reference in test_schema_catalog_equals_property_scan.
SCHEMA_TYPES_QUERY = "MATCH (e:Entity) RETURN DISTINCT e.type AS t"
SCHEMA_PREDICATES_QUERY = "MATCH (:Entity)-[r]->(:Entity) RETURN DISTINCT r.predicate AS p"
SCHEMA_LABELS_QUERY = "CALL db.labels() YIELD label RETURN label"
SCHEMA_REL_TYPES_QUERY = (
    "CALL db.relationshipTypes() YIELD relationshipType RETURN relationshipType AS t"
)
# Labels the loader adds that are not entity types.
RESERVED_LABELS = frozenset({"Entity", "Chunk", "CollectionMeta"})
_SAFE_TOKEN = re.compile(r"[A-Z][A-Za-z_]*")


def _count_store_query(labels: list[str], rel_types: list[str]) -> str:
    """One row of count-store lookups: column ``c<i>`` counts the i-th name.

    Labels come first, then relationship types. Each lookup is its own
    ``CALL () {}`` holding a bare single-label / single-type ``count`` with no
    grouping key -- the only shape the planner answers from the count store
    (a ``RETURN 'X' AS name, count(n)`` branch becomes a label scan). Every name
    must already have passed ``_SAFE_TOKEN``, which makes splicing it safe.
    """
    subs = [f"CALL () {{ MATCH (n:`{x}`) RETURN count(n) AS c{i} }}" for i, x in enumerate(labels)]
    subs += [
        f"CALL () {{ MATCH ()-[r:`{x}`]->() RETURN count(r) AS c{len(labels) + i} }}"
        for i, x in enumerate(rel_types)
    ]
    cols = ", ".join(f"c{i}" for i in range(len(subs)))
    return " ".join(subs) + f" RETURN {cols}"


PROBE_QUERY = "MATCH (e:Entity) RETURN 1 AS ok LIMIT 1"
CAN_READ_QUERY = (
    "RETURN EXISTS { MATCH (e:Entity) WHERE e.id STARTS WITH $prefix } "
    "OR EXISTS { MATCH ()-[r]->() WHERE r.id STARTS WITH $prefix } AS present"
)


# --- neighbors / neighbors_stratified ---------------------------------------------
# Same value as the 5000-row pool LIMIT in ArangoKGClient.neighbors_stratified.
STRATIFIED_POOL_CAP = 5000


def _occurrences(x: str, r: str, y: str) -> str:
    """Subquery yielding ``r, y`` once per way an Arango ANY expansion of ``x`` finds an edge.

    A non-loop relationship once; a self-loop ``$loop_weight`` times (Arango
    looks ``x`` up in both the ``_from`` and the ``_to`` edge index).
    """
    return (
        f"CALL ({x}) {{ "
        f"MATCH ({x})-[{r}]-({y}) WHERE {y} <> {x} RETURN {r}, {y} "
        "UNION ALL "
        f"MATCH ({x})-[{r}]->({x}) UNWIND range(1, $loop_weight) AS dup RETURN {r}, {x} AS {y} "
        "} "
    )


def _coverage(r: str) -> str:
    """Cypher form of ``arango_client.COVERAGE_ONLY_EDGE_FILTER`` on relationship ``r``."""
    return (
        f"(NOT $coverage_only OR size(coalesce({r}.origins, [])) = 0 "
        f"OR any(o IN coalesce({r}.origins, []) WHERE o IS NULL OR o <> 'pdf-legacy'))"
    )


def _neighbors_filter(r: str) -> str:
    """``FILTER e.predicate IN @types`` (when given) + the coverage filter, on ``r``."""
    return f"($types IS NULL OR {r}.predicate IN $types) AND {_coverage(r)}"


def _neighbors_query(depth: int) -> str:
    """Candidate-row query for ``neighbors`` at ``depth`` (1..3); see the module docstring.

    Args:
        depth: Clamped traversal depth.

    Returns:
        Cypher returning ``eid, key, vid, predicate, confidence, prov, w`` rows:
        at most ``$pool_cap`` weighted rows, best first by Arango's pool sort,
        aggregated per ``(vertex, edge)`` after the cut.
    """
    branches = [
        f"UNWIND e1s AS e WITH a AS v, e WHERE {_neighbors_filter('e')} RETURN v, e, 1 AS w "
    ]
    if depth >= 2:
        branches.append(
            _occurrences("a", "e2", "b") + "WITH b, e2, size([x IN e1s WHERE x <> e2]) AS w "
            f"WHERE w > 0 AND {_neighbors_filter('e2')} "
            "RETURN b AS v, e2 AS e, w "
        )
    if depth >= 3:
        branches.append(
            _occurrences("a", "e2", "b")
            + "WITH e1s, e2, b WHERE size([x IN e1s WHERE x <> e2]) > 0 "
            + _occurrences("b", "e3", "c")
            + "WITH c, e3, e2, e1s WHERE e3 <> e2 "
            "WITH c, e3, size([x IN e1s WHERE x <> e2 AND x <> e3]) AS w "
            f"WHERE w > 0 AND {_neighbors_filter('e3')} "
            "RETURN c AS v, e3 AS e, w "
        )
    return (
        "MATCH (s:Entity {id: $start}) "
        + _occurrences("s", "e1", "a")
        + "WITH a, collect(e1) AS e1s "
        "CALL (a, e1s) { " + "UNION ALL ".join(branches) + "} "
        "WITH v, e, w, coalesce(e.provenance_count, 0) AS prov "
        "ORDER BY CASE WHEN e.confidence IS NULL THEN 0 ELSE 1 END DESC, e.confidence DESC, "
        "prov DESC, e.key ASC, v.id ASC "
        "LIMIT $pool_cap "
        "WITH v, e, prov, sum(w) AS w "
        "RETURN elementId(e) AS eid, e.key AS key, v.id AS vid, e.predicate AS predicate, "
        "e.confidence AS confidence, prov AS prov, w AS w"
    )


NEIGHBORS_QUERIES = {d: _neighbors_query(d) for d in (1, 2, 3)}

STRATIFIED_QUERY = (
    "MATCH (s:Entity {id: $start}) " + _occurrences("s", "e", "v") + "WITH v, e "
    f"WHERE ($preds IS NULL OR toUpper(e.predicate) IN $preds) AND {_coverage('e')} "
    "WITH v, e, coalesce(e.confidence, 0.5) AS cconf "
    "ORDER BY cconf DESC, e.key ASC, v.id ASC "
    "LIMIT $pool_cap "
    "RETURN elementId(e) AS eid, e.key AS key, v.id AS vid, e.predicate AS predicate, "
    "cconf AS cconf"
)

# Full properties for the returned rows only. Expected plan on a loaded DB:
# DirectedRelationshipByElementIdSeek + NodeUniqueIndexSeek (entity_id constraint);
# pinned live by test_traversal_query_plans_use_seeks.
DETAIL_QUERY = (
    "CALL () { "
    "MATCH ()-[r]->() WHERE elementId(r) IN $eids "
    "RETURN 'edge' AS kind, elementId(r) AS ref, properties(r) AS props "
    "UNION ALL "
    "MATCH (n:Entity) WHERE n.id IN $vids "
    "RETURN 'node' AS kind, n.id AS ref, properties(n) AS props "
    "} "
    "RETURN kind, ref, props"
)


# --- shortest_path -------------------------------------------------------------------
# Arango's kg_path is `FOR p IN ANY K_SHORTEST_PATHS @from TO @to GRAPH @graph FILTER
# <every edge passes coverage_only> LIMIT 20` followed by Python: drop paths longer than
# max_hops, then suppress Release-mediated candidates, then return the first candidate whose
# intermediates are all at or below the hub ceiling, else abstain. Only the coverage filter
# sits before the LIMIT; the Release and hub rules filter the 20 FINISHED candidates. So
# the Release/hub predicates are deliberately NOT applied during the Neo4j search either:
# doing so would find a clean 21st path where Arango abstains.
#
# K_SHORTEST_PATHS (Yen) yields loopless paths in ascending length. Neo4j's SHORTEST k
# selects among trails (no repeated relationship, nodes may repeat), so the loopless rule
# is a pre-filter inside the parenthesized pattern (selection happens among paths that
# satisfy it). The coverage test is an inline relationship predicate, so it prunes during
# the search. Because paths come in ascending length, "first 20, then drop > max_hops"
# keeps the same paths as "first 20 of length <= max_hops", which is what the bounded
# quantifier selects; only the order among equal-length paths is engine-defined.
_LOOPLESS = "all(i IN range(1, length(p)) WHERE NOT nodes(p)[i] IN nodes(p)[0..i])"


def path_query(max_hops: int, cap: int) -> str:
    """Candidate-path query for ``shortest_path``.

    ``SHORTEST k`` and quantifier bounds must be literals in Cypher, so both are
    formatted in from validated ints; every caller value is a parameter.

    Args:
        max_hops: Clamped hop bound (1-6).
        cap: Number of shortest paths to select (``PATH_CANDIDATE_CAP``).

    Returns:
        Cypher returning ``vertices`` (node property maps in path order) and
        ``edges`` (relationship property maps in path order), one row per path.

    Raises:
        ValueError: If either bound is not a positive int.
    """
    for v in (max_hops, cap):
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            raise ValueError(f"path bound must be a positive int, got {v!r}")
    return (
        "MATCH (a:Entity {id: $from}), (b:Entity {id: $to}) "
        f"MATCH SHORTEST {cap} (p = (a)-[r WHERE {_coverage('r')}]-{{1,{max_hops}}}(b) "
        f"WHERE {_LOOPLESS}) "
        "RETURN [n IN nodes(p) | properties(n)] AS vertices, "
        "[x IN relationships(p) | properties(x)] AS edges"
    )


PATH_NODE_QUERY = "MATCH (a:Entity {id: $id}) RETURN properties(a) AS props LIMIT 1"
# Same formula as find/count_edges (non-loop incident rels + SELF_LOOP_DEGREE_WEIGHT per
# loop), i.e. Arango's `LENGTH(FOR x IN 1..1 ANY vid GRAPH @graph RETURN 1)`. Computed at
# query time rather than read from the loader's stored `degree` (`COUNT { (e)--() }`),
# whose self-loop weight is not pinned against Arango.
PATH_DEGREE_QUERY = (
    f"UNWIND $ids AS vid MATCH (e:Entity {{id: vid}}) RETURN vid AS id, {_DEGREE} AS degree"
)


def _path_doc(row: dict) -> dict:
    """A Neo4j path row as Arango's ``{vertices, edges}`` documents."""
    return {
        "vertices": [node_to_entity(dict(v)) for v in row["vertices"]],
        "edges": [rel_to_edge(dict(e)) for e in row["edges"]],
    }


def _path_order(p: dict) -> tuple:
    """Deterministic order: length, then vertex ids, then edge keys (Neo4j string order)."""
    return (
        len(p["edges"]),
        [_tiebreak(v.get("_id")) for v in p["vertices"]],
        [_tiebreak(e.get("_key")) for e in p["edges"]],
    )


def _conf_key(conf: Any) -> tuple:
    """AQL sort order of a confidence: ``null`` below every number."""
    return (0, 0) if conf is None else (1, conf)


def _tiebreak(text: Any) -> bytes:
    """Neo4j's string order (UTF-16 code units), matching the Cypher ``ORDER BY``."""
    return str(text).encode("utf-16-be")


def rank_neighbor_rows(cands: list[dict], pool_cap: int, row_cap: int) -> list[dict]:
    """Arango's pool cut, per-predicate rank and final cut over weighted candidate rows.

    Mirrors, in order: ``SORT e.confidence DESC, LENGTH(e.provenance) DESC`` +
    ``LIMIT @pool_cap`` (rows, so a candidate of weight ``w`` is ``w`` rows);
    ``COLLECT p = predicate INTO grp`` with ``pred_rank`` = position in the
    group (pool order preserved); ``SORT confidence DESC, provenance DESC,
    pred_rank ASC`` + ``LIMIT @row_cap``.

    Args:
        cands: Rows with ``key``, ``vid``, ``predicate``, ``confidence``, ``prov``
            and ``w`` (identical rows already summed into ``w``).
        pool_cap: The pool LIMIT.
        row_cap: The final LIMIT (clamped ``limit``).

    Returns:
        The final rows in order, one dict per traversal row (duplicates kept).
    """
    ordered = sorted(cands, key=lambda c: (_tiebreak(c["key"]), _tiebreak(c["vid"])))
    ordered.sort(key=lambda c: (_conf_key(c["confidence"]), c["prov"]), reverse=True)
    pool: list[dict] = []
    for c in ordered:
        pool.extend([c] * min(int(c["w"]), pool_cap - len(pool)))
        if len(pool) >= pool_cap:
            break
    seen: dict[Any, int] = {}
    ranked: list[tuple[int, dict]] = []
    for c in pool:
        rank = seen.get(c["predicate"], 0)
        seen[c["predicate"]] = rank + 1
        ranked.append((rank, c))
    ranked.sort(key=lambda t: t[0])  # stable: ties keep pool order
    ranked.sort(key=lambda t: (_conf_key(t[1]["confidence"]), t[1]["prov"]), reverse=True)
    return [c for _, c in ranked[:row_cap]]


def stratify_rows(pool: list[dict], per_predicate: int, overall: int) -> list[dict]:
    """``neighbors_stratified``'s by_pred UNION top_overall, one row per edge, key order.

    Args:
        pool: Pool rows (``key``, ``vid``, ``predicate``, ``cconf``), any order.
        per_predicate: Rows kept per distinct predicate (``SLICE(grp, 0, @pp)``).
        overall: Overall top rows (``SLICE(pool, 0, @overall)``).

    Returns:
        The first row per edge key, sorted by key (``COLLECT eid`` output order).
    """
    ordered = sorted(pool, key=lambda c: (_tiebreak(c["key"]), _tiebreak(c["vid"])))
    ordered.sort(key=lambda c: c["cconf"], reverse=True)
    groups: dict[Any, list[dict]] = {}
    for c in ordered:
        grp = groups.setdefault(c["predicate"], [])
        if len(grp) < per_predicate:
            grp.append(c)
    first: dict[str, dict] = {}
    for c in [c for grp in groups.values() for c in grp] + ordered[:overall]:
        first.setdefault(c["key"], c)
    return [first[k] for k in sorted(first)]


def _substring240(value: Any) -> str:
    """AQL ``SUBSTRING(value, 0, 240)``: null becomes ``""``."""
    if value is None:
        return ""
    return (value if isinstance(value, str) else str(value))[:240]


def _vertex_view(props: dict) -> dict:
    """The vertex projection of Arango's neighbors RETURN, from node properties."""
    doc = node_to_entity(dict(props))
    return {
        "id": doc.get("_id"),
        "name": doc.get("name"),
        "type": doc.get("type"),
        "releases": doc.get("releases"),
        "updated_at": doc.get("updated_at"),
    }


def _edge_view_from_rel(props: dict) -> dict:
    """The edge projection of Arango's neighbors RETURN plus ``_apply_edge_view``."""
    doc = rel_to_edge(dict(props))
    edge = {
        "id": doc.get("_key"),
        "source": doc.get("_from"),
        "target": doc.get("_to"),
        "predicate": doc.get("predicate"),
        "confidence": doc.get("confidence"),
        "extraction_type": doc.get("extraction_type"),
        "releases": doc.get("releases"),
        "source_document": doc.get("source_document"),
        "source_quote": _substring240(doc.get("source_quote")),
        "updated_at": doc.get("updated_at"),
        "origins": doc.get("origins"),
        "provenance": doc.get("provenance"),
    }
    _apply_edge_view(edge)
    return edge


class Neo4jKGError(ArangoError):
    """Raised on any Neo4j KG failure.

    Subclasses :class:`ArangoError` so every caller that already degrades on
    an Arango failure handles Neo4j identically.
    """


def _quote_term(term: str) -> str:
    """Quote one token as a Lucene phrase (a single term under ``whitespace``)."""
    return '"' + term.replace("\\", "\\\\").replace('"', '\\"') + '"'


def fulltext_query(text: str) -> Optional[str]:
    """Lucene query requiring every text_en token of ``text``.

    Args:
        text: Raw search needle.

    Returns:
        ``+"t1" +"t2" ...`` over the distinct tokens, or ``None`` when ``text``
        has no token (the caller then matches every entity, as ArangoSearch
        does for an empty ``ALL``).
    """
    tokens = list(dict.fromkeys(text_en_tokens(text)))
    if not tokens:
        return None
    return " ".join("+" + _quote_term(t) for t in tokens)


class Neo4jKGClient:
    """Sync Neo4j KG queries with ``ArangoKGClient``'s interface.

    Args:
        uri: Bolt URI.
        user: Neo4j user.
        password: Neo4j password.
        database: Neo4j database name.
        timeout: Per-query transaction timeout and connection timeout, seconds.
        driver: Optional pre-built sync driver (tests).
    """

    def __init__(
        self,
        uri: str,
        user: str,
        password: str,
        database: str,
        timeout: float = 30.0,
        driver: Any = None,
    ) -> None:
        self.uri = uri
        self.user = user
        self._password = password
        self.database = database
        self.timeout = timeout
        self._driver = driver
        # Same resolution point as ArangoKGClient: the entities collection name
        # decides how get_entity turns a key into an `_id`.
        self._entities = config.kg_collections()["entities"]

    def _get_driver(self) -> Any:
        if self._driver is None:
            from neo4j import GraphDatabase

            self._driver = GraphDatabase.driver(
                self.uri, auth=(self.user, self._password), connection_timeout=self.timeout
            )
        return self._driver

    def _run(self, query: str, params: dict, op: str) -> list[dict]:
        """Run one read query, wrapping every failure in :class:`Neo4jKGError`.

        Args:
            query: Cypher text (constant; all values in ``params``).
            params: Query parameters.
            op: Operation name for the error message (``"<op> failed: ..."``).

        Returns:
            Records as dicts.

        Raises:
            Neo4jKGError: On any driver, server or timeout failure.
        """
        from neo4j import READ_ACCESS, Query
        from neo4j.exceptions import DriverError
        from neo4j.exceptions import Neo4jError as DriverNeo4jError

        try:
            with self._get_driver().session(
                database=self.database, default_access_mode=READ_ACCESS
            ) as session:
                return session.run(Query(query, timeout=self.timeout), params).data()
        except (DriverNeo4jError, DriverError, OSError) as exc:
            raise Neo4jKGError(f"{op} failed: {type(exc).__name__}: {exc}") from exc

    def _find_params(self, text: str) -> tuple[bool, dict[str, Any]]:
        """(use_fulltext, params shared by the find and histogram queries)."""
        params: dict[str, Any] = {"needle_lc": text.lower()}
        ft = fulltext_query(text)
        if ft is not None:
            params["ft_query"] = ft
        return ft is not None, params

    def find_entities(self, text: str, limit: int = 10) -> list[dict[str, Any]]:
        """Fuzzy match on entity name, reproducing the ArangoSearch-view seed query.

        Args:
            text: Search needle -- matched case-insensitively against the entity name.
            limit: Maximum number of results to return.

        Returns:
            List of dicts with keys ``id``, ``name``, ``type``,
            ``source_documents`` (first 5), ``releases``, ``updated_at`` and
            ``degree``, ordered ``match_rank DESC, degree DESC``.

        Raises:
            ArangoError: (as :class:`Neo4jKGError`) on query failure.
        """
        use_ft, params = self._find_params(text)
        params.update(limit=limit, cand_cap=FIND_CANDIDATE_CAP, loop_weight=SELF_LOOP_DEGREE_WEIGHT)
        rows = self._run(FIND_QUERY if use_ft else FIND_ALL_QUERY, params, "find_entities")
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "type": r["type"],
                "source_documents": r["source_documents"],
                "releases": r["releases"],
                "updated_at": r["updated_at"],
                "degree": r["degree"],
            }
            for r in rows
        ]

    def _rank_histogram(self, text: str) -> dict[int, int]:
        """Uncapped candidate count per ``match_rank`` (parity diagnostics).

        Args:
            text: Search needle.

        Returns:
            Mapping match_rank -> number of candidates.
        """
        use_ft, params = self._find_params(text)
        query = RANK_HISTOGRAM_QUERY if use_ft else RANK_HISTOGRAM_ALL_QUERY
        return {
            int(r["match_rank"]): int(r["n"]) for r in self._run(query, params, "find_entities")
        }

    def get_entity(self, entity_id: str) -> Optional[dict[str, Any]]:
        """Fetch a full entity document by ``_id``, with ArangoKGClient's semantics.

        Like Arango, only the key part is used: ``<anything>/<key>`` resolves to
        ``<entities-collection>/<key>``. A key that itself contains ``/`` is
        treated as an ``_id`` the way python-arango does (accepted only with the
        entities collection prefix).

        Args:
            entity_id: Full document ID including collection prefix.

        Returns:
            Dict with ``id`` plus all non-underscore source fields (nulls
            restored, derived search fields stripped), or ``None`` if absent.

        Raises:
            ArangoError: (as :class:`Neo4jKGError`) if ``entity_id`` is
                malformed or on query failure.
        """
        if "/" not in entity_id:
            raise Neo4jKGError(f"invalid entity_id (must include collection): {entity_id}")
        rest = entity_id.split("/", 1)[1]
        prefix = f"{self._entities}/"
        if "/" in rest:
            if not rest.startswith(prefix):
                raise Neo4jKGError(
                    f'get_entity failed: bad collection name in document ID "{rest}"'
                )
            doc_id = rest
        else:
            doc_id = prefix + rest
        rows = self._run(GET_ENTITY_QUERY, {"id": doc_id}, "get_entity")
        if not rows:
            return None
        doc = node_to_entity(dict(rows[0]["props"]))
        return {"id": doc["_id"], **{k: v for k, v in doc.items() if not k.startswith("_")}}

    def count_edges(self, entity_id: str, predicates: Optional[list[str]] = None) -> int:
        """Count depth-1 incident edges, optionally predicate-filtered.

        Args:
            entity_id: Starting vertex ``_id``.
            predicates: Optional predicate filter, case-insensitive; empty means none.

        Returns:
            Count of incident edges matching the filter (self-loops weighted
            by ``SELF_LOOP_DEGREE_WEIGHT``); 0 for an unknown vertex.

        Raises:
            ArangoError: (as :class:`Neo4jKGError`) on query failure.
        """
        params = {
            "start": entity_id,
            "preds": [p.upper() for p in predicates] if predicates else None,
            "loop_weight": SELF_LOOP_DEGREE_WEIGHT,
        }
        rows = self._run(COUNT_EDGES_QUERY, params, "count_edges")
        return int(rows[0]["c"]) if rows else 0

    def _degree(self, entity_id: str) -> int:
        """Unfiltered depth-1 degree (the ``degree`` find_entities reports)."""
        return self.count_edges(entity_id)

    def schema(self) -> dict[str, Any]:
        """Distinct entity types and predicate types in the KG.

        Read from the label / relationship-type catalog, keeping only names with
        a non-zero count-store count (no entity or relationship scan).

        Returns:
            Dict with ``entity_types`` and ``predicates``, each sorted.

        Raises:
            ArangoError: (as :class:`Neo4jKGError`) on query failure.
        """
        labels = [
            r["label"]
            for r in self._run(SCHEMA_LABELS_QUERY, {}, "schema")
            if r["label"] not in RESERVED_LABELS
        ]
        rel_types = [r["t"] for r in self._run(SCHEMA_REL_TYPES_QUERY, {}, "schema")]
        if not all(_SAFE_TOKEN.fullmatch(x) for x in [*labels, *rel_types]):
            logger.warning("schema: catalog holds a name the loader cannot write; scanning")
            types = [r["t"] for r in self._run(SCHEMA_TYPES_QUERY, {}, "schema")]
            preds = [r["p"] for r in self._run(SCHEMA_PREDICATES_QUERY, {}, "schema")]
            return {"entity_types": sorted(types), "predicates": sorted(preds)}
        types, preds = [], []
        if labels or rel_types:
            (row,) = self._run(_count_store_query(labels, rel_types), {}, "schema")
            for i, name in enumerate([*labels, *rel_types]):
                # A wipe + reload leaves emptied labels/types in the catalog.
                if row[f"c{i}"] > 0:
                    (types if i < len(labels) else preds).append(name)
        return {"entity_types": sorted(types), "predicates": sorted(preds)}

    def probe_read(self) -> None:
        """Cheap read used as a startup probe (one Entity, LIMIT 1).

        Raises:
            ArangoError: (as :class:`Neo4jKGError`) on any failure; the caller
                treats it as a warn-only startup signal.
        """
        self._run(PROBE_QUERY, {}, "probe_read")

    def can_read_collection(self, collection_name: str) -> bool:
        """Whether this user can read data that came from ``collection_name``.

        One Neo4j database holds the whole KG; a collection counts as readable
        when the query succeeds and some node or relationship has an ``id`` with
        that collection's prefix (an empty source collection reads as False,
        where Arango would say True).

        Args:
            collection_name: Unqualified Arango collection name.

        Returns:
            ``True`` if readable and present, ``False`` otherwise.
        """
        try:
            rows = self._run(
                CAN_READ_QUERY, {"prefix": f"{collection_name}/"}, "can_read_collection"
            )
        except Neo4jKGError:
            return False
        return bool(rows and rows[0]["present"])

    def _assemble(self, rows: list[dict], fetched: int, op: str) -> dict[str, Any]:
        """Fetch full properties for ``rows`` and build Arango's ``{nodes, edges, fetched}``.

        Args:
            rows: Final rows in order (``eid``, ``key``, ``vid``).
            fetched: The ``fetched`` value to report.
            op: Operation name for errors.

        Returns:
            Nodes/edges deduplicated by id, first occurrence wins (Arango's
            ``setdefault`` loop), plus ``fetched``.

        Raises:
            Neo4jKGError: On query failure, or if a row's node/relationship vanished.
        """
        if not rows:
            return {"nodes": [], "edges": [], "fetched": fetched}
        params = {
            "eids": list(dict.fromkeys(r["eid"] for r in rows)),
            "vids": list(dict.fromkeys(r["vid"] for r in rows)),
        }
        found: dict[tuple[str, str], dict] = {
            (d["kind"], d["ref"]): d["props"] for d in self._run(DETAIL_QUERY, params, op)
        }
        nodes: dict[str, dict] = {}
        edges: dict[str, dict] = {}
        try:
            for r in rows:
                if r["vid"] not in nodes:
                    nodes[r["vid"]] = _vertex_view(found[("node", r["vid"])])
                if r["key"] not in edges:
                    edges[r["key"]] = _edge_view_from_rel(found[("edge", r["eid"])])
        except KeyError as exc:
            raise Neo4jKGError(f"{op} failed: row vanished between queries: {exc}") from exc
        return {"nodes": list(nodes.values()), "edges": list(edges.values()), "fetched": fetched}

    def neighbors(
        self,
        entity_id: str,
        depth: int = 1,
        types: Optional[list[str]] = None,
        limit: int = 100,
        coverage_only: bool = False,
    ) -> dict[str, Any]:
        """Connected entities and edges, reproducing ``ArangoKGClient.neighbors`` (v3).

        Args:
            entity_id: Starting vertex ``_id``.
            depth: Traversal depth (clamped to 1-3).
            types: Optional predicate names (case-sensitive) the emitted edge must have.
            limit: Cap on traversal rows (clamped to 1-500); nodes/edges are deduplicated after.
            coverage_only: Drop edges whose ``origins`` are all ``"pdf-legacy"``.

        Returns:
            ``{nodes, edges, fetched}`` in Arango's shapes: rows ordered by
            confidence DESC (null last), ``provenance_count`` DESC, per-predicate
            rank ASC over a ``NEIGHBORS_POOL_CAP``-row pool; ``fetched`` is the
            row count before dedup.

        Raises:
            ArangoError: (as :class:`Neo4jKGError`) on query failure.
        """
        depth = max(1, min(depth, 3))
        limit = max(1, min(limit, 500))
        params = {
            "start": entity_id,
            "types": types or None,
            "coverage_only": bool(coverage_only),
            "pool_cap": NEIGHBORS_POOL_CAP,
            "loop_weight": SELF_LOOP_DEGREE_WEIGHT,
        }
        cands = self._run(NEIGHBORS_QUERIES[depth], params, "neighbors")
        rows = rank_neighbor_rows(cands, NEIGHBORS_POOL_CAP, limit)
        return self._assemble(rows, len(rows), "neighbors")

    def neighbors_stratified(
        self,
        entity_id: str,
        per_predicate: int = 2,
        overall: int = 50,
        predicates: Optional[list[str]] = None,
        coverage_only: bool = False,
    ) -> dict[str, Any]:
        """Depth-1 predicate-diverse sample, reproducing ``ArangoKGClient.neighbors_stratified``.

        Args:
            entity_id: Starting vertex ``_id``.
            per_predicate: Edges kept per distinct predicate (clamped 1-10).
            overall: Overall top-N by confidence to union in (clamped 1-500).
            predicates: Optional predicate filter, case-insensitive.
            coverage_only: Drop edges whose ``origins`` are all ``"pdf-legacy"``.

        Returns:
            ``{nodes, edges, fetched}``: the union, one edge per key, sorted by
            edge key; null confidence orders as 0.5 but is returned as null;
            ``fetched`` is the pool size (at most 5000), 0 when nothing matched.

        Raises:
            ArangoError: (as :class:`Neo4jKGError`) on query failure.
        """
        per_predicate = max(1, min(per_predicate, 10))
        overall = max(1, min(overall, 500))
        params = {
            "start": entity_id,
            "preds": [p.upper() for p in predicates] if predicates else None,
            "coverage_only": bool(coverage_only),
            "pool_cap": STRATIFIED_POOL_CAP,
            "loop_weight": SELF_LOOP_DEGREE_WEIGHT,
        }
        pool = self._run(STRATIFIED_QUERY, params, "neighbors_stratified")
        rows = stratify_rows(pool, per_predicate, overall)
        return self._assemble(rows, len(pool) if rows else 0, "neighbors_stratified")

    def _path_degrees(self, ids: list[str]) -> dict[str, int]:
        """Arango ``_degrees``: depth-1 ANY degree per vertex id (one query)."""
        if not ids:
            return {}
        rows = self._run(
            PATH_DEGREE_QUERY,
            {"ids": ids, "loop_weight": SELF_LOOP_DEGREE_WEIGHT},
            "shortest_path",
        )
        return {r["id"]: int(r["degree"]) for r in rows}

    def shortest_path(
        self, from_id: str, to_id: str, max_hops: int = 4, coverage_only: bool = False
    ) -> Optional[dict[str, Any]]:
        """Shortest USABLE path or an explicit abstention, as ``ArangoKGClient.shortest_path``.

        Selects up to ``PATH_CANDIDATE_CAP`` loopless paths of ascending length
        (at most ``max_hops`` edges; with ``coverage_only`` every edge must pass
        the coverage test, applied during the search), then -- exactly as
        Arango does on its 20 finished candidates -- suppresses those with a
        ``PATH_EXCLUDED_INTERMEDIATE_TYPES`` intermediate and returns the first
        whose intermediates all have degree <= ``PATH_HUB_DEGREE_CEILING``.

        Args:
            from_id: Starting vertex ``_id``.
            to_id: Target vertex ``_id``.
            max_hops: Discard paths longer than this (clamped to 1-6).
            coverage_only: Drop a candidate path if ANY edge's ``origins`` are
                all ``"pdf-legacy"`` (an edge without ``origins`` passes).

        Returns:
            ``{nodes, edges}`` for a usable path (``from_id == to_id`` of an
            existing entity gives the zero-edge path, as K_SHORTEST_PATHS
            does); ``{nodes: [], edges: [], abstained: True, reason, hubs}``
            when every candidate is suppressed; ``None`` when no candidate
            exists (unknown endpoint included).

        Raises:
            ArangoError: (as :class:`Neo4jKGError`) on query failure.
        """
        max_hops = max(1, min(max_hops, 6))  # same safety cap as Arango
        if from_id == to_id:
            rows = self._run(PATH_NODE_QUERY, {"id": from_id}, "shortest_path")
            if not rows:
                return None
            return ArangoKGClient._render_path(
                {"vertices": [node_to_entity(dict(rows[0]["props"]))], "edges": []}
            )
        params = {"from": from_id, "to": to_id, "coverage_only": bool(coverage_only)}
        rows = self._run(path_query(max_hops, PATH_CANDIDATE_CAP), params, "shortest_path")
        candidates = sorted((_path_doc(r) for r in rows), key=_path_order)
        if not candidates:
            return None

        release_mediated = 0
        survivors: list[dict[str, Any]] = []
        for p in candidates:
            inner = p["vertices"][1:-1]
            if any(v.get("type") in PATH_EXCLUDED_INTERMEDIATE_TYPES for v in inner):
                release_mediated += 1
            else:
                survivors.append(p)

        hubs: dict[str, dict[str, Any]] = {}
        if survivors:
            inner_ids = sorted({v["_id"] for p in survivors for v in p["vertices"][1:-1]})
            degrees = self._path_degrees(inner_ids)
            for p in survivors:
                over = [
                    v
                    for v in p["vertices"][1:-1]
                    if degrees.get(v["_id"], 0) > PATH_HUB_DEGREE_CEILING
                ]
                if not over:
                    return ArangoKGClient._render_path(p)
                for v in over:
                    hubs.setdefault(
                        v["_id"],
                        {
                            "id": v["_id"],
                            "name": v.get("name"),
                            "type": v.get("type"),
                            "degree": degrees[v["_id"]],
                        },
                    )

        reason = (
            f"{len(candidates)} candidate path(s) within {max_hops} hops, none usable: "
            f"{release_mediated} release-mediated (suppressed), {len(survivors)} cross an "
            f"intermediate vertex above degree {PATH_HUB_DEGREE_CEILING}"
        )
        return {
            "nodes": [],
            "edges": [],
            "abstained": True,
            "reason": reason,
            "hubs": sorted(hubs.values(), key=lambda h: -h["degree"]),
        }

    def close(self) -> None:
        """Close the driver if one was created."""
        if self._driver is not None:
            self._driver.close()
