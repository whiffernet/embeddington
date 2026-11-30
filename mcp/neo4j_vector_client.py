"""Neo4j drop-in for :class:`qdrant_client.QdrantSearchClient` (issue #149).

Selected by ``EMBEDDINGTON_STORE=neo4j``. It serves the same async interface
and returns ``{id, score, text, source, metadata}`` dicts built from the same
payload a Qdrant point carries (rebuilt by :func:`neo4j_mapping.chunk_to_point`
and read with the same ``_extract_payload_text``), so ``enrich``, ``hybrid``,
``grounding`` and ``budget`` cannot tell the stores apart.

Schema it reads (written by ``tests/neo4j_eval/load_neo4j.py``): ``:Chunk``
nodes with ``id``, ``embedding`` and every payload field; vector index
``chunk_embedding`` (1024-d, cosine); full-text index ``chunk_text_ft`` on
``Chunk.chunk_text`` built with the ``simple`` analyzer. ``:CollectionMeta``
has no embedding and no ``:Chunk`` label, so neither index can return it.

One Neo4j database holds one collection, fail closed. The loader stamps the
Qdrant collection it loaded on the single ``:CollectionMeta`` node
(``qdrant_collection``); :meth:`Neo4jVectorClient.probe_collection` and
:meth:`Neo4jVectorClient.search` refuse any other name (and a missing or
ambiguous stamp) instead of serving the loaded dataset under the wrong name.

Scores. Neo4j reports cosine similarity normalised to ``(1 + cos) / 2`` (both
the vector index and ``vector.similarity.cosine``); Qdrant reports ``cos``.
Every score is converted back with :func:`to_cosine`, so the server's score
threshold keeps its Qdrant meaning. Scores are then rounded to float32 with
the shortest round-trip repr (:func:`float32_shortest`), Qdrant's precision.

Dense lane. The vector index is asked for ``max(limit, VECTOR_CANDIDATES)``
candidates (env ``EMBEDDINGTON_NEO4J_VECTOR_CANDIDATES``, default 500), which
are reranked by exact ``vector.similarity.cosine``; the top ``limit`` are
returned with those exact scores. Lucene's HNSW breadth equals k, so asking
for only ``limit`` misses true neighbours Qdrant returns.

Lexical lane (Qdrant ``MatchText`` on ``chunk_text``, word tokenizer,
lowercase). Qdrant splits text into maximal alphanumeric runs and matches a
chunk when every token of the match string is one of the chunk's tokens. This
client reproduces that in two steps, both fully parameterised:

1. Candidates: a Lucene query requiring every letter run of every token
   against ``chunk_text_ft``. The ``simple`` analyzer indexes maximal letter
   runs, and every letter run of a whole alphanumeric doc token is itself a
   whole letter run of the doc, so this candidate set is a SUPERSET of
   Qdrant's matches. (The default ``standard`` analyzer keeps ``cmdb_rel_ci``
   and ``com.snc.discovery`` as single tokens and would miss chunks Qdrant
   matches.)
2. Exact filter: per token, a Java regex requiring the token as a whole
   alphanumeric run (case-insensitive, Unicode classes), which is precisely
   Qdrant's membership test.

The survivors are ranked by exact cosine against the query vector and cut to
``limit`` -- the same "filter, then top-k by similarity" Qdrant performs. The
literal-token post-filter stays in ``enrich`` where it already is; applying it
here would change which chunks fill the top ``limit`` and break parity.

No writes: this module only issues read queries.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import os
import re
import struct
from typing import Any, Optional

import httpx

try:
    from .neo4j_mapping import COLLECTION_BINDING, chunk_to_point
    from .probe import probe_with_retry
    from .qdrant_client import QdrantError, _extract_payload_text
except ImportError:  # pragma: no cover — flat-layout import fallback
    from neo4j_mapping import (  # type: ignore[no-redef,import-not-found]
        COLLECTION_BINDING,
        chunk_to_point,
    )
    from probe import probe_with_retry  # type: ignore[no-redef,import-not-found]
    from qdrant_client import (  # type: ignore[no-redef,attr-defined,import-not-found]
        QdrantError,
        _extract_payload_text,
    )

logger = logging.getLogger("embeddington.neo4j")

__all__ = [
    "Neo4jError",
    "Neo4jVectorClient",
    "escape_lucene",
    "float32_shortest",
    "fulltext_query",
    "props_to_result",
    "qdrant_word_tokens",
    "to_cosine",
    "token_regexes",
]

VECTOR_INDEX = "chunk_embedding"
FULLTEXT_INDEX = "chunk_text_ft"
FULLTEXT_ANALYZER = "simple"
# DOTALL, CASE_INSENSITIVE, UNICODE_CASE, UNICODE_CHARACTER_CLASS: `\w` then
# covers Unicode letters/digits like Python's `\w` (and Qdrant's is_alphanumeric).
JAVA_REGEX_FLAGS = "(?siuU)"
# Characters with meaning in Lucene query syntax.
_LUCENE_SPECIAL = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')
# A maximal alphanumeric run (Python `\w` minus underscore).
_ALNUM_RUN = re.compile(r"[^\W_]+")
# Payload keys Qdrant's client keeps out of `metadata`.
_NON_METADATA = ("text", "_node_content", "chunk_text")

_RESULT_COLUMNS = "RETURN node {.*, embedding: null} AS props, score"
# Lucene's HNSW search breadth equals the k it is asked for, so asking for
# exactly `limit` returned only 5-8 of the true top 10 on dataset P (live phase,
# #149), while Qdrant (ef ~ 100+) returns the exact top 10. Oversample
# VECTOR_CANDIDATES from the index, then rerank by EXACT cosine and keep
# `limit`. The approximate index score is discarded; returned scores are exact.
# Measured on 150,948 chunks (bge-m3 1024-d, Neo4j 5.26.33 default HNSW
# M=16/ef_construction=100), recall@10 vs exact over 200 queries:
#   k=10 0.72 | k=100 0.976 (40/200 miss, p50 76 ms) | k=200 0.9915 (117 ms)
#   k=300 0.995 (150 ms) | k=500 0.998 (4/200 miss, 202 ms)
# Qdrant's own HNSW: 0.9965 (5/200 miss). k=100 failed a parity query on a
# freshly built index (HNSW builds are nondeterministic), hence 500.
VECTOR_CANDIDATES = 500
VECTOR_CANDIDATES_ENV = "EMBEDDINGTON_NEO4J_VECTOR_CANDIDATES"
VECTOR_QUERY = (
    f"CALL db.index.vector.queryNodes('{VECTOR_INDEX}', $candidates, $vector) YIELD node "
    "WHERE node:Chunk "
    "WITH node, vector.similarity.cosine(node.embedding, $vector) AS score "
    "ORDER BY score DESC, node.id LIMIT $k "
    f"{_RESULT_COLUMNS}"
)
_LEXICAL_TAIL = (
    "AND all(r IN $regexes WHERE node.chunk_text =~ r) "
    "WITH node, vector.similarity.cosine(node.embedding, $vector) AS score "
    "ORDER BY score DESC, node.id LIMIT $k "
    f"{_RESULT_COLUMNS}"
)
LEXICAL_QUERY = (
    f"CALL db.index.fulltext.queryNodes('{FULLTEXT_INDEX}', $lucene) YIELD node "
    "WHERE node:Chunk " + _LEXICAL_TAIL
)
# Tokens with no letters (e.g. a version like 7.4) have no full-text term; the
# exact regex filter alone then decides, over every chunk.
LEXICAL_SCAN_QUERY = "MATCH (node:Chunk) WHERE node.chunk_text IS NOT NULL " + _LEXICAL_TAIL
BINDING_QUERY = f"MATCH (m:CollectionMeta) RETURN m.{COLLECTION_BINDING} AS collection"
INDEX_QUERY = (
    "SHOW INDEXES YIELD name, state, options WHERE name = $name RETURN name, state, options"
)


class Neo4jError(QdrantError):
    """Raised on any Neo4j failure.

    Subclasses :class:`QdrantError` so every caller that already degrades on a
    Qdrant failure (``enrich``'s dense lane) handles Neo4j identically.
    """


def vector_candidates() -> int:
    """HNSW candidate count, from ``EMBEDDINGTON_NEO4J_VECTOR_CANDIDATES``.

    Returns:
        The override when set, else :data:`VECTOR_CANDIDATES`.

    Raises:
        ValueError: If the override is not a positive integer.
    """
    raw = os.environ.get(VECTOR_CANDIDATES_ENV)
    if raw is None or not raw.strip():
        return VECTOR_CANDIDATES
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ValueError(f"{VECTOR_CANDIDATES_ENV}={raw!r} is not a positive integer")
    return value


def to_cosine(score: float) -> float:
    """Convert a Neo4j normalised cosine score to Qdrant's cosine scale.

    Args:
        score: ``(1 + cos) / 2`` as returned by Neo4j.

    Returns:
        ``cos``.
    """
    return 2.0 * float(score) - 1.0


def float32_shortest(x: float) -> float:
    """Round to float32 and return the float with its shortest round-trip repr.

    Qdrant computes scores in float32 and its JSON carries the shortest
    decimal that round-trips the float32 (e.g. ``0.65399426``). Neo4j computes
    in float64 (``0.6539943218231201``), which serialises longer and shifted
    enrich's token estimate (dataset C sweep, #149). This gives Neo4j scores
    the same precision and representation. No numpy (not a runtime dep).

    Args:
        x: A finite score.

    Returns:
        The shortest decimal (<= 9 significant digits) whose float32 equals
        float32(``x``), as a Python float.
    """
    bits = struct.pack("<f", x)
    f32 = struct.unpack("<f", bits)[0]
    for digits in range(1, 10):
        candidate = float(f"{f32:.{digits}g}")
        if struct.pack("<f", candidate) == bits:
            return candidate
    return f32  # unreachable: 9 significant digits always round-trip float32


def qdrant_word_tokens(text: str) -> list[str]:
    """Tokenize like Qdrant's ``word`` tokenizer with ``lowercase: true``.

    Args:
        text: Any text.

    Returns:
        Lowercased maximal alphanumeric runs, in order (duplicates kept).
    """
    return _ALNUM_RUN.findall(text.lower())


def _letter_runs(token: str) -> list[str]:
    """Maximal runs of letters in ``token`` (what Lucene's ``simple`` analyzer keeps)."""
    return ["".join(g) for is_alpha, g in itertools.groupby(token, str.isalpha) if is_alpha]


def escape_lucene(term: str) -> str:
    """Backslash-escape every Lucene query-syntax character.

    Args:
        term: Raw term.

    Returns:
        The term, safe to embed in a Lucene query string.
    """
    return _LUCENE_SPECIAL.sub(r"\\\1", term)


def fulltext_query(match_text: str) -> Optional[str]:
    """Lucene candidate query: every letter run of every token is required.

    Args:
        match_text: The lexical-lane match string.

    Returns:
        A query like ``"cmdb" AND "rel" AND "ci"``, or ``None`` when the
        match string contains no letters.
    """
    terms: list[str] = []
    for tok in qdrant_word_tokens(match_text):
        for run in _letter_runs(tok):
            if run not in terms:
                terms.append(run)
    if not terms:
        return None
    return " AND ".join(f'"{escape_lucene(t)}"' for t in terms)


def token_regexes(match_text: str) -> list[str]:
    """One Java regex per distinct token, true iff it is a whole word of the text.

    Args:
        match_text: The lexical-lane match string.

    Returns:
        Full-match patterns for Cypher's ``=~``.
    """
    out: list[str] = []
    for tok in dict.fromkeys(qdrant_word_tokens(match_text)):
        body = re.escape(tok)  # tokens are alphanumeric; escaping is defensive
        out.append(f"{JAVA_REGEX_FLAGS}.*(?<![^\\W_]){body}(?![^\\W_]).*")
    return out


def props_to_result(props: dict, score: float) -> Optional[dict[str, Any]]:
    """Map a Chunk node's properties to the Qdrant client's result dict.

    Args:
        props: Chunk properties; ``embedding`` may be absent or null (the
            queries project it away).
        score: Neo4j normalised score.

    Returns:
        ``{id, score, text, source, metadata}`` exactly as
        ``QdrantSearchClient.search`` builds it, or ``None`` when the chunk
        has no recoverable text (Qdrant's client drops those too).
    """
    payload = chunk_to_point({**props, "embedding": props.get("embedding") or []})["payload"]
    text = _extract_payload_text(payload)
    if not text:
        return None
    return {
        "id": str(props["id"]),
        "score": float32_shortest(to_cosine(score)),
        "text": text,
        "source": (payload.get("source") or payload.get("file_name") or ""),
        "metadata": {k: v for k, v in payload.items() if k not in _NON_METADATA},
    }


def binding_mismatch(rows: list[dict], collection: str) -> Optional[str]:
    """Why a database's collection binding does not serve ``collection``.

    Args:
        rows: :data:`BINDING_QUERY` records (one per ``:CollectionMeta`` node).
        collection: The requested collection name.

    Returns:
        ``None`` iff there is exactly one ``:CollectionMeta`` node and its
        ``qdrant_collection`` equals ``collection``; otherwise the reason.
    """
    found = [r.get("collection") for r in rows]
    if found == [collection]:
        return None
    if not found:
        return "no :CollectionMeta node (load the database with tests/neo4j_eval/load_neo4j.py)"
    if len(found) > 1:
        return f"{len(found)} :CollectionMeta nodes (expected exactly one)"
    if not found[0]:
        return (
            f":CollectionMeta has no {COLLECTION_BINDING} (loaded before the binding "
            "existed; reload with tests/neo4j_eval/load_neo4j.py)"
        )
    return f"it was loaded from collection {found[0]!r}, not {collection!r}"


class Neo4jVectorClient:
    """Async Neo4j vector/lexical search with ``QdrantSearchClient``'s interface.

    Args:
        uri: Bolt URI.
        user: Neo4j user.
        password: Neo4j password.
        database: Neo4j database name.
        collection: Collection this client serves; must equal the
            ``qdrant_collection`` the loader stamped (checked before the first
            search, fail closed).
        timeout: Per-query transaction timeout and connection timeout, seconds.
        driver: Optional pre-built async driver (tests).

    Raises:
        ValueError: If ``EMBEDDINGTON_NEO4J_VECTOR_CANDIDATES`` is invalid.
    """

    def __init__(
        self,
        uri: str,
        user: str,
        password: str,
        database: str,
        collection: str,
        timeout: float = 30.0,
        driver: Any = None,
    ) -> None:
        self.uri = uri
        self.user = user
        self._password = password
        self.database = database
        self.collection = collection
        self.timeout = timeout
        self._driver = driver
        self.vector_candidates = vector_candidates()
        self._binding_verified = False

    def _get_driver(self) -> Any:
        if self._driver is None:
            from neo4j import AsyncGraphDatabase

            self._driver = AsyncGraphDatabase.driver(
                self.uri,
                auth=(self.user, self._password),
                connection_timeout=self.timeout,
            )
        return self._driver

    async def _run_raw(self, query: str, params: dict) -> list[dict]:
        """Run one read query; driver exceptions propagate unchanged."""
        from neo4j import READ_ACCESS, Query

        async with self._get_driver().session(
            database=self.database, default_access_mode=READ_ACCESS
        ) as session:
            result = await session.run(Query(query, timeout=self.timeout), params)
            return await result.data()

    async def _run(self, query: str, params: dict) -> list[dict]:
        """Run one read query, wrapping every failure in :class:`Neo4jError`.

        Args:
            query: Cypher text (constant; all values in ``params``).
            params: Query parameters.

        Returns:
            Records as dicts.

        Raises:
            Neo4jError: On any driver, server or timeout failure.
        """
        from neo4j.exceptions import DriverError
        from neo4j.exceptions import Neo4jError as DriverNeo4jError

        try:
            return await self._run_raw(query, params)
        except (DriverNeo4jError, DriverError, OSError, asyncio.TimeoutError) as exc:
            raise Neo4jError(f"neo4j query failed: {type(exc).__name__}: {exc}") from exc

    async def _ensure_binding(self) -> None:
        """Verify once per client that the database holds ``self.collection``.

        Only success is cached, so a refused or failed check is repeated.

        Raises:
            Neo4jError: If the binding query fails or the stamp does not match.
        """
        if self._binding_verified:
            return
        why = binding_mismatch(await self._run(BINDING_QUERY, {}), self.collection)
        if why is not None:
            raise Neo4jError(
                f"{self.uri} database '{self.database}' cannot serve collection "
                f"'{self.collection}': {why}"
            )
        self._binding_verified = True

    async def search(
        self, vector: list[float], limit: int = 10, match_text: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """Search by vector similarity, optionally restricted like Qdrant MatchText.

        Args:
            vector: Query embedding.
            limit: Max number of results.
            match_text: When given, restricts results to chunks whose
                ``chunk_text`` contains every word token of this text (Qdrant
                ``MatchText`` semantics; see module docstring).

        Returns:
            List of ``{id, score, text, source, metadata}`` dicts, best first,
            ``score`` on Qdrant's cosine scale.

        Raises:
            Neo4jError: On any Neo4j failure, or if the database was not loaded
                from ``self.collection`` (fail closed, before any search query).
        """
        await self._ensure_binding()
        if not match_text:
            candidates = max(limit, self.vector_candidates)
            rows = await self._run(
                VECTOR_QUERY, {"k": limit, "candidates": candidates, "vector": vector}
            )
        else:
            regexes = token_regexes(match_text)
            if not regexes:
                # No word token at all (e.g. '*"('): nothing can match.
                return []
            lucene = fulltext_query(match_text)
            params = {"k": limit, "vector": vector, "regexes": regexes}
            if lucene is None:
                rows = await self._run(LEXICAL_SCAN_QUERY, params)
            else:
                rows = await self._run(LEXICAL_QUERY, {**params, "lucene": lucene})
        out = []
        for row in rows:
            res = props_to_result(row["props"], row["score"])
            if res is not None:
                out.append(res)
        return out

    async def _index_state(self, name: str) -> Optional[dict]:
        rows = await self._run(INDEX_QUERY, {"name": name})
        return rows[0] if rows else None

    async def chunk_text_status(self) -> str:
        """State of the ``chunk_text_ft`` full-text index.

        Returns:
            "ready" when the index is ONLINE with the ``simple`` analyzer;
            "building" while it populates; "absent" when it is missing or
            built with another analyzer (its candidates would no longer be a
            superset of Qdrant's, so the lexical lane must degrade);
            "unavailable" when the probe fails or the index FAILED.
        """
        try:
            row = await self._index_state(FULLTEXT_INDEX)
        except Neo4jError as exc:
            logger.warning("chunk_text_ft status probe failed: %s", exc)
            return "unavailable"
        if row is None:
            return "absent"
        analyzer = ((row.get("options") or {}).get("indexConfig") or {}).get("fulltext.analyzer")
        if analyzer != FULLTEXT_ANALYZER:
            logger.warning(
                "chunk_text_ft uses analyzer %r, not %r -- lexical lane disabled",
                analyzer,
                FULLTEXT_ANALYZER,
            )
            return "absent"
        state = row.get("state")
        if state == "ONLINE":
            return "ready"
        if state == "POPULATING":
            return "building"
        return "unavailable"

    async def probe_collection(
        self,
        collection: str,
        retries: int = 0,
        backoff: float = 1.0,
        timeout: Optional[float] = None,
        deadline: Optional[float] = None,
    ) -> tuple[bool, str]:
        """Probe whether this Neo4j database can serve vector search.

        Succeeds iff the ``chunk_embedding`` vector index exists and is
        ONLINE and the database's single ``:CollectionMeta`` node carries
        ``qdrant_collection == collection`` (fail closed: any other name, or a
        missing / ambiguous stamp, is refused). Unreachable-server failures
        are retried with the shared startup policy
        (:func:`probe.probe_with_retry`); an answer that came back (auth
        failure, missing index, wrong collection) is reported on the first
        attempt.

        Args:
            collection: Collection the database must have been loaded from.
            retries: Additional attempts after a retryable failure.
            backoff: Seconds before the first retry; doubles each attempt.
            timeout: Per-attempt timeout override (defaults to the client's).
            deadline: Total seconds across all attempts.

        Returns:
            ``(ok, detail)``; ``detail`` is empty when ``ok``.
        """
        from neo4j.exceptions import DriverError, ServiceUnavailable, SessionExpired
        from neo4j.exceptions import Neo4jError as DriverNeo4jError

        per_attempt = self.timeout if timeout is None else timeout

        async def attempt() -> tuple[bool, str]:
            try:
                rows = await asyncio.wait_for(
                    self._run_raw(INDEX_QUERY, {"name": VECTOR_INDEX}), per_attempt
                )
                bound = await asyncio.wait_for(self._run_raw(BINDING_QUERY, {}), per_attempt)
            # Map "never answered" onto the transport errors the shared policy
            # retries, so Qdrant, /embed and Neo4j share one retry contract.
            except (ServiceUnavailable, SessionExpired, OSError) as exc:
                raise httpx.NetworkError(f"{type(exc).__name__}: {exc}") from exc
            except asyncio.TimeoutError as exc:
                raise httpx.ConnectTimeout(f"no answer within {per_attempt}s") from exc
            except (DriverNeo4jError, DriverError) as exc:
                return False, (
                    f"{self.uri} rejected the probe ({type(exc).__name__}: {exc}) -- "
                    "check NEO4J_USER / NEO4J_PASSWORD / NEO4J_DATABASE"
                )
            state = rows[0].get("state") if rows else None
            if state != "ONLINE":
                return False, (
                    f"{self.uri} database '{self.database}' cannot serve collection "
                    f"'{collection}': vector index '{VECTOR_INDEX}' is "
                    f"{state or 'missing'}"
                )
            why = binding_mismatch(bound, collection)
            if why is not None:
                return False, (
                    f"{self.uri} database '{self.database}' cannot serve collection "
                    f"'{collection}': {why}"
                )
            return True, ""

        return await probe_with_retry(
            attempt,
            target=self.uri,
            what="Neo4j",
            retries=retries,
            backoff=backoff,
            deadline=deadline,
        )

    async def can_read_collection(
        self,
        collection: str,
        retries: int = 0,
        backoff: float = 1.0,
        timeout: Optional[float] = None,
        deadline: Optional[float] = None,
    ) -> bool:
        """Boolean form of :meth:`probe_collection`.

        Args:
            collection: Logical collection name.
            retries: See :meth:`probe_collection`.
            backoff: See :meth:`probe_collection`.
            timeout: See :meth:`probe_collection`.
            deadline: See :meth:`probe_collection`.

        Returns:
            True iff the probe succeeded.
        """
        ok, _ = await self.probe_collection(
            collection, retries=retries, backoff=backoff, timeout=timeout, deadline=deadline
        )
        return ok

    async def close(self) -> None:
        """Close the underlying driver, if one was created."""
        if self._driver is not None:
            await self._driver.close()
