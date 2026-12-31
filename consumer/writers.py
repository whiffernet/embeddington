"""Real Qdrant/Arango write adapters implementing Plan-1's writer protocols.

These write to the USER's local stack. An edge's ``predicate`` is carried inside the
record's ``doc`` and persisted as an attribute on the relationships edge (the
consumer half of Plan-1 I1 — no protocol change needed). ``ArangoConsumerWriter``
targets the pre-cutover v2 collections by default; a caller resolves the v3 pair via
``embeddington.apply.schema_names.resolve_schema_names`` for a v3 install.
"""

import contextlib
from collections.abc import Generator, Iterable, Iterator
from typing import Any

from arango.exceptions import (
    AQLQueryExecuteError,
    ArangoError,
    ArangoServerError,
    CollectionListError,
    DocumentCountError,
)
from arango.http import DefaultHTTPClient
from qdrant_client import models as qmodels
from requests import Session
from requests.exceptions import Timeout

from consumer import qdrant_key
from embeddington.errors import EmbeddingtonError

# ArangoDB ERR codes that mean "the thing you asked about is not there".
_ERR_DOCUMENT_NOT_FOUND = 1202
_ERR_COLLECTION_NOT_FOUND = 1203
_ERR_DATABASE_NOT_FOUND = 1228
QDRANT_TIMEOUT = 300  # seconds per Qdrant call: a large release's delete or scroll page is slow
ARANGO_TIMEOUT = 1800  # seconds per ArangoDB call: a slow computer needs minutes to read a release
# A reader with a limit of its own: a query reads every edge of a release, so it gets longer than
# a count. The server ends it a little before the reader gives up, and so never works for nobody.
AQL_READ_TIMEOUT = 120
AQL_READ_RUNTIME = 115
_ERR_QUERY_KILLED = 1500
AQL_CURSOR_TTL = 3600  # seconds an AQL cursor lives between batches: a release walk is long

# Fields the store owns; a read-modify-write must not send them back.
_STORE_MANAGED = ("_id", "_rev")

# Every AQL statement below takes its values as bind variables (``@name``, ``@@col`` for a
# collection); no value is ever formatted into the text.
_AQL_ALL = "FOR d IN @@col RETURN d"
_AQL_BY_KEYS = "FOR d IN @@col FILTER d._key IN @keys RETURN d"
_AQL_EDGES_WITH_RELEASE = (
    "FOR d IN @@col FILTER IS_ARRAY(d.provenance) AND @release IN d.provenance[*].release RETURN d"
)
_AQL_COUNT_EDGES_WITH_RELEASE = (
    "FOR d IN @@col FILTER IS_ARRAY(d.provenance) AND @release IN d.provenance[*].release "
    "COLLECT WITH COUNT INTO n RETURN n"
)
_AQL_ENTITIES_TAGGED = (
    "FOR d IN @@col FILTER IS_ARRAY(d.releases) AND @release IN d.releases RETURN d"
)
_AQL_COUNT_ENTITIES_TAGGED = (
    "FOR d IN @@col FILTER IS_ARRAY(d.releases) AND @release IN d.releases "
    "COLLECT WITH COUNT INTO n RETURN n"
)
_AQL_HAS_ENTITY_TAGGED = (
    "FOR d IN @@col FILTER IS_ARRAY(d.releases) AND @release IN d.releases LIMIT 1 RETURN 1"
)
_AQL_COUNTS_BY_TYPE = (
    "FOR e IN @@col COLLECT t = e.type WITH COUNT INTO n SORT n DESC, t ASC LIMIT @limit "
    "RETURN [t, n]"
)
_AQL_COUNTS_BY_TYPE_IN_RELEASE = (
    "FOR e IN @@col FILTER IS_ARRAY(e.releases) AND @release IN e.releases "
    "COLLECT t = e.type WITH COUNT INTO n SORT n DESC, t ASC LIMIT @limit RETURN [t, n]"
)
_AQL_COUNTS_BY_PREDICATE = (
    "FOR r IN @@col COLLECT p = r.predicate WITH COUNT INTO n SORT n DESC, p ASC LIMIT @limit "
    "RETURN [p, n]"
)
_AQL_COUNTS_BY_PREDICATE_IN_RELEASE = (
    "FOR r IN @@col FILTER IS_ARRAY(r.provenance) AND @release IN r.provenance[*].release "
    "COLLECT p = r.predicate WITH COUNT INTO n SORT n DESC, p ASC LIMIT @limit RETURN [p, n]"
)
_AQL_BARE_ENTITIES = (
    "FOR d IN @@col FILTER IS_ARRAY(d.releases) AND LENGTH(d.releases) == 0 RETURN d"
)
_AQL_IDS_WITH_EDGES = (
    "FOR d IN @@col FILTER d._from IN @ids OR d._to IN @ids "
    "FOR x IN [d._from, d._to] FILTER x IN @ids RETURN DISTINCT x"
)
_AQL_IDS_WITH_OTHER_EDGES = (
    "FOR d IN @@col FILTER (d._from IN @ids OR d._to IN @ids) AND d._key NOT IN @skip "
    "FOR x IN [d._from, d._to] FILTER x IN @ids RETURN DISTINCT x"
)

# How many entity ids one ``entity_ids_with_edges`` query carries.
_ID_CHUNK = 1000


class StoreWriteError(EmbeddingtonError):
    """A bulk write or delete to the store failed for a document (not merely "not found")."""


def _delete_keys(collection, name: str, keys: list[str]) -> int:
    """Delete documents by key and report how many were really deleted.

    python-arango's ``delete_many`` has no ``ignore_missing``: every per-document failure
    comes back as an exception OBJECT in the result list rather than being raised. A key that
    is already gone (error 1202) is skipped; any other failure (a write conflict, a read-only
    database, a permission error) raises, so a delete that did not happen is never counted.

    Args:
        collection: The python-arango collection handle.
        name: Its name, for the error message.
        keys: Document ``_key`` values.

    Returns:
        The number of documents deleted.

    Raises:
        StoreWriteError: A document failed to delete for a reason other than "not found". The
            message names the collection and the error code, never document contents.
    """
    deleted = 0
    for outcome in collection.delete_many(list(keys), check_rev=False):
        if isinstance(outcome, Exception):
            code = getattr(outcome, "error_code", None)
            if code == _ERR_DOCUMENT_NOT_FOUND:
                continue
            raise StoreWriteError(f"delete from {name} failed: Arango error code {code}")
        deleted += 1
    return deleted


def _is_absence(exc: ArangoServerError) -> bool:
    """Return whether an Arango server error means "it does not exist" (rather than "it broke").

    python-arango raises CollectionListError / DocumentCountError on ANY non-success response,
    so the exception TYPE says nothing about the cause: a 401 from a per-database ACL, a 500,
    or a 503 from a server still in WAL recovery all arrive as the same class as a 404. Only a
    genuine absence may be reported as an empty store -- everything else must propagate, or the
    updater's guard reads "Arango empty" for a live database and re-imports over it.

    Args:
        exc: The python-arango server error to classify.

    Returns:
        True when the error is a genuine "not found", False for every other failure.
    """
    return exc.http_code == 404 or exc.error_code in (
        _ERR_COLLECTION_NOT_FOUND,
        _ERR_DATABASE_NOT_FOUND,
    )


def arango_client(url: str, *, timeout: int | None = None):
    """Make the client for an ArangoDB server; every connection to one is made here.

    A query that isn't streamed answers only when its whole result is ready, and that grows
    with the release. The library gives up after 60 seconds unless it is told otherwise, which
    a slow computer passed while a baseline's edges were read.

    Args:
        url: Base URL of the ArangoDB server.
        timeout: Seconds after which a call has failed, for a caller that only reads and has
            someone waiting. A query gets ``AQL_READ_TIMEOUT`` instead. The library would send
            a GET without an answer twelve times, each with the whole limit, so such a client
            asks once. What runs out raises `LateAnswer`.

    Returns:
        An ``ArangoClient`` whose requests may each take ``ARANGO_TIMEOUT`` seconds, or
        ``timeout`` when that is given.
    """
    from arango import ArangoClient

    how: dict[str, Any] = {"request_timeout": ARANGO_TIMEOUT}
    if timeout is not None:
        how = {"http_client": _AskOnce(request_timeout=timeout), "resolver_max_tries": 1}
    return ArangoClient(hosts=url, **how)


class LateAnswer(Timeout):
    """ArangoDB didn't answer a reader in time.

    Attributes:
        seconds: How long it had.
    """

    def __init__(self, seconds: float) -> None:
        """Keep the limit.

        Args:
            seconds: How long it had.
        """
        super().__init__(f"ArangoDB didn't answer within {seconds:g} seconds")
        self.seconds = seconds


class _AskOnce(DefaultHTTPClient):
    """The library's HTTP client without its retries."""

    def create_session(self, host: str) -> Session:
        """Return a session that sends each request once."""
        return _ReaderSession()


class _ReaderSession(Session):
    """Gives a query its longer limit, and says of what ran out how long it had.

    A connection that isn't made in time counts too. The library would take it for a refused
    one, and its error doesn't say which it was.
    """

    def request(self, method, url, *args, **how):
        if method.lower() == "post" and url.endswith("/_api/cursor"):
            how["timeout"] = AQL_READ_TIMEOUT
        try:
            return super().request(method, url, *args, **how)
        except Timeout as exc:
            raise LateAnswer(how["timeout"]) from exc


class QdrantConsumerWriter:
    """Implements embeddington.apply.protocols.QdrantWriter against a qdrant client."""

    _DISTANCES = {"cosine": "Cosine", "dot": "Dot", "euclid": "Euclid"}

    def __init__(self, client, collection):
        self._client = client
        self._collection = collection

    @classmethod
    def connect(cls, url, collection, *, timeout=QDRANT_TIMEOUT):
        """Construct from a URL (the user's local Qdrant).

        The client gets an explicit ``QDRANT_TIMEOUT``: the library's default is a few seconds,
        and deleting or scrolling a release of tens of thousands of points takes longer.

        Args:
            url: Base URL of the Qdrant instance (e.g. "http://localhost:6333").
            collection: Name of the Qdrant collection to write to.
            timeout: Seconds one call may take.

        Returns:
            A QdrantConsumerWriter connected to the given collection.
        """
        return cls(qdrant_key.library_client(url, timeout=timeout), collection)

    @property
    def collection(self):
        """The name of the Qdrant collection this writer targets."""
        return self._collection

    def point_count(self) -> int:
        """Return how many points the collection holds.

        The updater uses this to refuse a baseline restore into a store that already has
        the data (which would re-download ~1 GB for nothing). A collection that does not
        exist yet counts as 0, so a genuinely fresh install is never blocked.

        Returns:
            The exact number of points, or 0 if the collection does not exist.
        """
        if not self._client.collection_exists(self._collection):
            return 0
        return self._client.count(self._collection, exact=True).count

    def create_collection(self, size, distance="Cosine", hnsw_m=16, hnsw_ef_construct=100):
        """Create the collection with the manifest's vector config; no-op if it exists.

        The native-snapshot restore created the collection implicitly; the bundle
        restore must do it explicitly and faithfully (spec Component 2b).

        Args:
            size: Vector dimensionality.
            distance: Distance metric name from the manifest ("Cosine"/"Dot"/"Euclid",
                case-insensitive).
            hnsw_m: HNSW graph degree (m) parameter.
            hnsw_ef_construct: HNSW ef_construct parameter.

        Raises:
            ValueError: If ``distance`` is not a recognized metric.
        """
        if self._client.collection_exists(self._collection):
            return
        self._create(size, distance, hnsw_m, hnsw_ef_construct)

    def recreate_collection(self, size, distance, hnsw_m, hnsw_ef_construct):
        """DROP the local collection if present, then create it empty.

        Baseline semantics are replace, not merge: a baseline is a complete
        statement of the corpus at a point in time. ``create_collection`` is
        idempotent and returns early when the collection exists, so a baseline
        applied through it lands BESIDE whatever is already stored -- two
        generations of every document, which is precisely the disease a
        baseline exists to cure.

        Args:
            size: Vector dimensionality from the manifest.
            distance: Distance metric name from the manifest.
            hnsw_m: HNSW graph degree (m) parameter.
            hnsw_ef_construct: HNSW ef_construct parameter.

        Raises:
            ValueError: If ``distance`` is not a recognized metric.
        """
        if self._client.collection_exists(self._collection):
            self._client.delete_collection(self._collection)
        self._create(size, distance, hnsw_m, hnsw_ef_construct)

    def delete_collection(self) -> None:
        """Drop the collection and every point in it; an absent collection is a no-op.

        Unlike ``recreate_collection``, nothing is created in its place: the next
        ``ensure_collection`` makes it again from a manifest's vector config.
        """
        if self._client.collection_exists(self._collection):
            self._client.delete_collection(self._collection)

    def _create(self, size, distance, hnsw_m, hnsw_ef_construct):
        """Create the collection unconditionally. Callers own existence."""
        dist = self._DISTANCES.get(str(distance).lower())
        if dist is None:
            raise ValueError(f"unknown distance {distance!r}")
        self._client.create_collection(
            self._collection,
            vectors_config=qmodels.VectorParams(size=size, distance=qmodels.Distance(dist)),
            hnsw_config=qmodels.HnswConfigDiff(m=hnsw_m, ef_construct=hnsw_ef_construct),
        )

    def upsert_points(self, points, batch=256):
        """Batched upsert of (id, vector, payload) tuples from any iterable.

        upsert_point stays for diffs; a 150k-point full restore needs batching
        to finish in minutes, not hours.

        Args:
            points: Iterable of (point_id, vector, payload) tuples.
            batch: Maximum number of points per upsert call.
        """
        buf: list = []
        for point_id, vector, payload in points:
            buf.append(qmodels.PointStruct(id=point_id, vector=vector, payload=payload))
            if len(buf) >= batch:
                self._client.upsert(self._collection, points=buf)
                buf = []
        if buf:
            self._client.upsert(self._collection, points=buf)

    def ensure_collection(self, size, distance, hnsw_m, hnsw_ef_construct):
        """Create the collection with this vector config only if it is absent.

        Never drops or alters an existing collection, so a held release's points survive.

        Args:
            size: Vector dimensionality.
            distance: Distance metric name ("Cosine"/"Dot"/"Euclid", case-insensitive).
            hnsw_m: HNSW graph degree (m) parameter.
            hnsw_ef_construct: HNSW ef_construct parameter.

        Raises:
            ValueError: If ``distance`` is not a recognized metric.
        """
        self.create_collection(size, distance, hnsw_m, hnsw_ef_construct)

    def vector_size(self) -> int | None:
        """Return the collection's vector dimensionality.

        Returns:
            The configured vector size, or None when the collection does not exist (or
            holds several named vectors, which this consumer never creates).
        """
        if not self._client.collection_exists(self._collection):
            return None
        vectors = self._client.get_collection(self._collection).config.params.vectors
        if isinstance(vectors, dict):
            vectors = next(iter(vectors.values())) if len(vectors) == 1 else None
        return getattr(vectors, "size", None)

    def _release_filter(self, release: str) -> qmodels.Filter:
        """Build the filter matching points whose payload ``release`` equals ``release``."""
        return qmodels.Filter(
            must=[qmodels.FieldCondition(key="release", match=qmodels.MatchValue(value=release))]
        )

    def count_points_in_release(self, release: str) -> int:
        """Return how many points carry ``payload.release == release`` (exact count).

        Args:
            release: The release name to count.

        Returns:
            The exact count, or 0 when the collection does not exist.
        """
        if not self._client.collection_exists(self._collection):
            return 0
        return self._client.count(
            self._collection, count_filter=self._release_filter(release), exact=True
        ).count

    def has_points_in_release(self, release: str) -> bool:
        """Return whether any point carries ``payload.release == release``.

        It looks for one point and reads neither its payload nor its vector.

        Args:
            release: The release name to look for.

        Returns:
            Whether there is one; False when the collection does not exist. Whatever else goes
            wrong is raised.
        """
        if not self._client.collection_exists(self._collection):
            return False
        found, _next = self._client.scroll(
            self._collection,
            scroll_filter=self._release_filter(release),
            limit=1,
            with_payload=False,
            with_vectors=False,
        )
        return bool(found)

    def delete_points_in_release(self, release: str) -> None:
        """Delete every point of one release, by the ``release`` payload field alone.

        Points of every other release are untouched. A collection that does not exist holds
        no point of any release, so there is nothing to delete and nothing is sent.

        Args:
            release: The release whose points are removed.
        """
        if not self._client.collection_exists(self._collection):
            return
        self._client.delete(
            self._collection,
            points_selector=qmodels.FilterSelector(filter=self._release_filter(release)),
        )

    def scroll_points_in_release(self, release: str, batch: int = 256) -> Iterator[list[dict]]:
        """Yield one release's points, with vectors, in pages.

        Args:
            release: The release whose points are read.
            batch: Points per page.

        Yields:
            Non-empty lists of ``{"id", "vector", "payload"}`` dicts; nothing when the
            collection does not exist.
        """
        if not self._client.collection_exists(self._collection):
            return
        offset = None
        while True:
            found, offset = self._client.scroll(
                self._collection,
                scroll_filter=self._release_filter(release),
                limit=batch,
                offset=offset,
                with_payload=True,
                with_vectors=True,
            )
            if found:
                yield [{"id": p.id, "vector": p.vector, "payload": p.payload} for p in found]
            if offset is None:
                return

    def upsert_point(self, point_id: str, vector: list[float], payload: dict) -> None:
        """Upsert a single point into the collection.

        Args:
            point_id: Unique identifier for the Qdrant point.
            vector: Embedding vector as a list of floats.
            payload: Metadata dict to store alongside the vector.
        """
        self._client.upsert(
            self._collection,
            points=[qmodels.PointStruct(id=point_id, vector=vector, payload=payload)],
        )

    def delete_point(self, point_id: str) -> None:
        """Delete a single point by id.

        Args:
            point_id: Unique identifier of the point to delete.
        """
        self._client.delete(
            self._collection,
            points_selector=qmodels.PointIdsList(points=[point_id]),
        )

    def delete_points_by_filename(self, filename: str) -> None:
        """Delete all points whose payload.filename matches the given value.

        Args:
            filename: The filename value to match against payload.filename.
        """
        self._client.delete(
            self._collection,
            points_selector=qmodels.FilterSelector(
                filter=qmodels.Filter(
                    must=[
                        qmodels.FieldCondition(
                            key="filename", match=qmodels.MatchValue(value=filename)
                        )
                    ]
                )
            ),
        )

    def delete_points_by_filename_in_release(self, filename: str, release: str) -> None:
        """Delete the points of one document within one release only.

        Both conditions must hold, so the same filename carried by another release is
        left untouched.

        Args:
            filename: The filename value to match against payload.filename.
            release: The release value to match against payload.release.
        """
        self._client.delete(
            self._collection,
            points_selector=qmodels.FilterSelector(
                filter=qmodels.Filter(
                    must=[
                        qmodels.FieldCondition(
                            key="filename", match=qmodels.MatchValue(value=filename)
                        ),
                        qmodels.FieldCondition(
                            key="release", match=qmodels.MatchValue(value=release)
                        ),
                    ]
                )
            ),
        )

    def delete_points_by_filenames_in_release(self, filenames: list[str], release: str) -> None:
        """Delete the points of several documents within one release only, in one request.

        Args:
            filenames: The values to match against payload.filename; any of them counts.
            release: The release value to match against payload.release.
        """
        if not filenames:
            return
        self._client.delete(
            self._collection,
            points_selector=qmodels.FilterSelector(
                filter=qmodels.Filter(
                    must=[
                        qmodels.FieldCondition(
                            key="filename", match=qmodels.MatchAny(any=list(filenames))
                        ),
                        qmodels.FieldCondition(
                            key="release", match=qmodels.MatchValue(value=release)
                        ),
                    ]
                )
            ),
        )


class ArangoConsumerWriter:
    """Implements embeddington.apply.protocols.ArangoWriter against a python-arango db.

    Which physical collections this writer targets is a construction-time choice, not
    a hardcoded fact: ``entities``/``relationships`` default to the pre-cutover v2
    names (byte-identical to every install before the kg_schema field existed), and a
    caller resolves the pair for a manifest baseline's ``kg_schema`` field via
    ``embeddington.apply.schema_names.resolve_schema_names`` before constructing one of
    these for a v3 install.
    """

    def __init__(
        self, db, *, entities="entities_v2", relationships="relationships_v2", max_runtime=None
    ):
        # Seconds after which the server ends a query (None: when it is done).
        self._max_runtime = max_runtime
        # db.collection() is LAZY in python-arango (no server round-trip), so holding these
        # handles says nothing about whether the database or collections actually exist.
        # Keep the db handle too: it is the only way to ask (has_collection).
        self._db = db
        self._entities_name = entities
        self._relationships_name = relationships
        self._entities = db.collection(entities)
        self._edges = db.collection(relationships)

    def retarget(self, *, entities, relationships):
        """Re-bind this SAME writer instance to a different collection pair.

        A baseline restore that lands a NEW KG schema generation happens mid
        ``consumer.updater.update()``: the writer passed into that call is the one the
        diff-apply loop AFTER the baseline uses, in the same call, so it must be
        updated in place rather than requiring a second writer to be constructed and
        re-threaded through code (``updater.py``) this project does not otherwise
        touch. See ``consumer.restore_ops.make_baseline_importer``'s ``arango_writer``
        parameter, which calls this right after a restore lands.

        Args:
            entities: New entities collection name.
            relationships: New relationships collection name.
        """
        self._entities_name = entities
        self._relationships_name = relationships
        self._entities = self._db.collection(entities)
        self._edges = self._db.collection(relationships)

    @classmethod
    def connect(
        cls,
        url,
        db_name,
        username,
        password,
        *,
        entities="entities_v2",
        relationships="relationships_v2",
        timeout=None,
    ):
        """Construct from a URL (the user's local Arango).

        Args:
            url: Base URL of the ArangoDB instance (e.g. "http://localhost:8529").
            db_name: Name of the ArangoDB database.
            username: ArangoDB username.
            password: ArangoDB password.
            entities: Name of the entities collection (default: the pre-cutover v2 name).
            relationships: Name of the relationships collection (default: the
                pre-cutover v2 name).
            timeout: As `arango_client` takes it.

        Returns:
            An ArangoConsumerWriter connected to the given database.
        """
        return cls(
            arango_client(url, timeout=timeout).db(db_name, username=username, password=password),
            entities=entities,
            relationships=relationships,
            max_runtime=None if timeout is None else AQL_READ_RUNTIME,
        )

    def entity_count(self) -> int:
        """Return how many entities the graph holds.

        Paired with QdrantConsumerWriter.point_count() by the updater's guard. Both stores
        must look populated before a restore is refused: a baseline import writes Qdrant
        first, so "Qdrant full, Arango empty" means an INTERRUPTED import, which must stay
        re-runnable rather than being mistaken for a healthy install.

        Mirrors point_count()'s existence guard. On a fresh consumer stack neither the
        ``technology_kg`` database nor entities_v2 exists yet (arangorestore --create-database
        makes them), and ``StandardCollection.count()`` raises rather than returning 0 in that
        state -- so an unguarded count would crash the very first run.

        ONLY a genuine absence becomes 0. A 401 (per-database ACL), a 403, a 500, or a 503 from
        a server still recovering must propagate: reporting those as 0 would tell the guard the
        graph is empty when it is merely unreachable, and ~1 GB would land on a live store.

        Returns:
            The number of documents in the resolved entities collection, or 0 if the
            collection (or the whole database) does not exist yet.

        Raises:
            ArangoServerError: Any Arango failure that is not a genuine "not found".
        """
        try:
            if not self._db.has_collection(self._entities_name):
                return 0
            return self._entities.count()
        except (CollectionListError, DocumentCountError) as exc:
            if _is_absence(exc):
                return 0  # database or collection genuinely absent -> nothing stored
            raise

    def edge_count(self) -> int:
        """Return how many edges the graph holds, as ``entity_count`` does for entities.

        Returns:
            The number of documents in the resolved relationships collection, or 0 if the
            collection (or the whole database) does not exist yet.

        Raises:
            ArangoServerError: Any Arango failure that is not a genuine "not found".
        """
        try:
            if not self._db.has_collection(self._relationships_name):
                return 0
            return self._edges.count()
        except (CollectionListError, DocumentCountError) as exc:
            if _is_absence(exc):
                return 0
            raise

    def counts_by_type(self, limit: int = 12, release: str | None = None) -> list[tuple[str, int]]:
        """Return the most common entity types and how many entities have each.

        Read-only. Mirrors ``entity_count``'s absence guard: a missing database or collection
        gives ``[]``, and any other Arango failure propagates.

        Args:
            limit: Most types to return.
            release: Count only the entities tagged with this release, when given.

        Returns:
            ``(type, count)`` pairs, most common first; an entity with no type is ``"(none)"``.

        Raises:
            ArangoServerError: Any Arango failure that is not a genuine "not found".
        """
        if release is None:
            return self._grouped(_AQL_COUNTS_BY_TYPE, self._entities_name, limit)
        return self._grouped(
            _AQL_COUNTS_BY_TYPE_IN_RELEASE, self._entities_name, limit, release=release
        )

    def counts_by_predicate(
        self, limit: int = 12, release: str | None = None
    ) -> list[tuple[str, int]]:
        """Return the most common relationship predicates and how many edges have each.

        Read-only, with the same absence guard as ``counts_by_type``.

        Args:
            limit: Most predicates to return.
            release: Count only the edges whose provenance names this release, when given.

        Returns:
            ``(predicate, count)`` pairs, most common first; an edge with none is ``"(none)"``.

        Raises:
            ArangoServerError: Any Arango failure that is not a genuine "not found".
        """
        if release is None:
            return self._grouped(_AQL_COUNTS_BY_PREDICATE, self._relationships_name, limit)
        return self._grouped(
            _AQL_COUNTS_BY_PREDICATE_IN_RELEASE,
            self._relationships_name,
            limit,
            release=release,
        )

    def _grouped(self, query: str, collection: str, limit: int, **bind) -> list[tuple[str, int]]:
        """Run a ``[label, count]`` grouping statement, reading only a true absence as ``[]``."""
        try:
            if not self._db.has_collection(collection):
                return []
            rows = self._aql(query, collection, limit=limit, **bind)
            try:
                return [("(none)" if k is None else str(k), int(n)) for k, n in rows]
            finally:
                rows.close()
        except ArangoServerError as exc:
            if _is_absence(exc):
                return []
            raise

    def upsert_entity(self, key: str, doc: dict) -> None:
        """Upsert an entity vertex into the resolved entities collection.

        Args:
            key: ArangoDB _key for the entity document.
            doc: Attribute dict for the entity vertex.
        """
        self._entities.insert({**doc, "_key": key}, overwrite=True)

    def upsert_edge(self, key: str, from_: str, to: str, doc: dict) -> None:
        """Upsert a relationship edge into the resolved relationships collection.

        The ``predicate`` attribute is carried inside ``doc`` and written as an
        edge attribute (I1 resolution — no protocol-level predicate arg needed).

        Args:
            key: ArangoDB _key for the edge document.
            from_: Full ArangoDB document handle for the source vertex.
            to: Full ArangoDB document handle for the target vertex.
            doc: Extra attributes to store on the edge (must include ``predicate``).
        """
        self._edges.insert({**doc, "_key": key, "_from": from_, "_to": to}, overwrite=True)

    def delete_entity(self, key: str) -> None:
        """Delete an entity vertex by _key, ignoring if already absent.

        Args:
            key: ArangoDB _key of the entity to delete.
        """
        self._entities.delete(key, ignore_missing=True)

    def delete_edge(self, key: str) -> None:
        """Delete a relationship edge by _key, ignoring if already absent.

        Args:
            key: ArangoDB _key of the edge to delete.
        """
        self._edges.delete(key, ignore_missing=True)

    def get_entity(self, key: str) -> dict | None:
        """Read an entity document by _key.

        python-arango's ``get`` already returns None for a missing document (error 1202);
        every other failure (missing collection, 401, 500) raises and propagates.

        Args:
            key: ArangoDB _key of the entity.

        Returns:
            The stored document, or None when absent.
        """
        return self._entities.get(key)

    def get_edge(self, key: str) -> dict | None:
        """Read a relationship edge document by _key (None when absent).

        Args:
            key: ArangoDB _key of the edge.

        Returns:
            The stored document, or None when absent.
        """
        return self._edges.get(key)

    def put_entity(self, key: str, doc: dict) -> None:
        """Replace an entity document wholesale.

        ``_id`` and ``_rev`` are store-managed: a document read back through
        ``get_entity`` carries them, and sending a stale ``_rev`` would be wrong.

        Args:
            key: ArangoDB _key for the entity document.
            doc: Full attribute dict for the entity vertex.
        """
        body = {k: v for k, v in doc.items() if k not in _STORE_MANAGED}
        self._entities.insert({**body, "_key": key}, overwrite=True)

    def put_edge(self, key: str, from_: str, to: str, doc: dict) -> None:
        """Replace a relationship edge document wholesale.

        Args:
            key: ArangoDB _key for the edge document.
            from_: Full ArangoDB document handle for the source vertex.
            to: Full ArangoDB document handle for the target vertex.
            doc: Full attribute dict for the edge; ``_id``/``_rev`` are dropped.
        """
        body = {k: v for k, v in doc.items() if k not in _STORE_MANAGED}
        self._edges.insert({**body, "_key": key, "_from": from_, "_to": to}, overwrite=True)

    def entity_has_edges(self, entity_id: str) -> bool:
        """Return whether any edge touches the entity, as source or target.

        Args:
            entity_id: Full document handle ``<entities collection>/<key>``.

        Returns:
            True when at least one relationship has it as ``_from`` or ``_to``.
        """
        for field in ("_from", "_to"):
            if next(iter(self._edges.find({field: entity_id}, limit=1)), None) is not None:
                return True
        return False

    def entity_id(self, key: str) -> str:
        """Return the full handle for an entity key, using the CURRENT collection name.

        Args:
            key: ArangoDB _key of the entity.

        Returns:
            ``<entities collection>/<key>``; follows ``retarget()``.
        """
        return f"{self._entities_name}/{key}"

    # --- release-aware reads, bulk writes and counts ---

    def _aql(self, query: str, collection: str, **bind) -> Generator[Any, None, None]:
        """Run one bind-variable AQL statement against ``collection``, yielding its rows.

        Rows are documents for a document query, ids for an id query and one number for a
        count, so they are typed ``Any``; each caller knows which it asked for.

        The statement runs when the first row is asked for, so a walk that is never started
        opens nothing on the server. The cursor is asked for explicitly as non-streaming
        (``stream=False``: the server computes the whole result before the first batch, so
        writes made while a caller walks it cannot change what it yields) and with a ``ttl``
        long enough for a release walk whose batches are each followed by bulk writes.

        The cursor is closed in a ``finally``: when the walk ends, and when it stops early
        (the caller breaks off, raises, or drops the generator). A long ``ttl`` would
        otherwise keep a stopped walk's computed result on the server for up to an hour.
        """
        limit = {} if self._max_runtime is None else {"max_runtime": self._max_runtime}
        try:
            cursor = self._db.aql.execute(
                query,
                bind_vars={"@col": collection, **bind},
                stream=False,
                ttl=AQL_CURSOR_TTL,
                **limit,
            )
        except AQLQueryExecuteError as exc:
            if limit and exc.error_code == _ERR_QUERY_KILLED:
                raise LateAnswer(self._max_runtime) from exc
            raise
        try:
            # Not ``yield from``: on an early stop that would call ``cursor.close()`` itself,
            # without ``ignore_missing``, before the ``finally`` closes it again.
            for row in cursor:
                yield row
        finally:
            # A close that fails must not replace the walk's own result or error: the TTL
            # still ends the cursor. A cursor the server already freed (read to its end) is
            # "missing", which ``ignore_missing`` accepts.
            with contextlib.suppress(ArangoError, OSError):
                cursor.close(ignore_missing=True)

    @staticmethod
    def _chunked(rows: Generator[Any, None, None], size: int) -> Iterator[list]:
        """Group rows into lists of at most ``size`` (the last may be shorter).

        ``rows`` is closed when the pages end or stop early, so its cursor is closed then too:
        a finished generator keeps what it holds until it is itself freed.
        """
        buf: list = []
        try:
            for row in rows:
                buf.append(row)
                if len(buf) >= size:
                    yield buf
                    buf = []
            if buf:
                yield buf
        finally:
            rows.close()

    def collection_names(self) -> set[str]:
        """Return the names of the database's non-system collections.

        A database that does not exist yet (a fresh install, before the first restore) has
        none. Any other failure (a 401, a 500, a 503) propagates: it is not an empty database.

        Returns:
            A set of collection names; empty when the database is genuinely absent.

        Raises:
            CollectionListError: Any Arango failure that is not a genuine "not found".
        """
        try:
            listed = self._db.collections()
        except CollectionListError as exc:
            if _is_absence(exc):
                return set()
            raise
        return {c["name"] for c in listed if not c.get("system")}

    def count_collections(self, names: Iterable[str]) -> dict[str, int]:
        """Count the documents of each named collection the database holds.

        Unlike ``entity_count``, this is not bound to the resolved collection names, so it can
        count any KG schema generation the database holds, whichever this writer targets.

        Args:
            names: Collection names to look for.

        Returns:
            ``{name: document count}`` for every name the database holds, in the order of
            ``names``; empty when the database itself does not exist.

        Raises:
            ArangoServerError: Any Arango failure that is not a genuine "not found".
        """
        present = self.collection_names()
        counts = {}
        for name in names:
            if name not in present or name in counts:
                continue
            try:
                counts[name] = self._db.collection(name).count()
            except DocumentCountError as exc:
                if not _is_absence(exc):
                    raise
                # Dropped since the listing: it is simply not there.
        return counts

    def iter_entities(self, batch: int = 1000) -> Iterator[list[dict]]:
        """Yield every entity document in pages.

        Args:
            batch: Documents per page.

        Yields:
            Lists of stored entity documents (with ``_key``, ``_id``, ``_rev``).
        """
        return self._chunked(self._aql(_AQL_ALL, self._entities_name), batch)

    def iter_edges(self, batch: int = 1000) -> Iterator[list[dict]]:
        """Yield every relationship edge document in pages.

        Args:
            batch: Documents per page.

        Yields:
            Lists of stored edge documents.
        """
        return self._chunked(self._aql(_AQL_ALL, self._relationships_name), batch)

    def iter_edges_with_release(self, release: str, batch: int = 1000) -> Iterator[list[dict]]:
        """Yield edges with at least one provenance entry for ``release``.

        Args:
            release: The release name to look for.
            batch: Documents per page.

        Yields:
            Lists of stored edge documents.
        """
        rows = self._aql(_AQL_EDGES_WITH_RELEASE, self._relationships_name, release=release)
        return self._chunked(rows, batch)

    def iter_entities_tagged(self, release: str, batch: int = 1000) -> Iterator[list[dict]]:
        """Yield entities whose ``releases`` list contains ``release``.

        Args:
            release: The release name to look for.
            batch: Documents per page.

        Yields:
            Lists of stored entity documents.
        """
        rows = self._aql(_AQL_ENTITIES_TAGGED, self._entities_name, release=release)
        return self._chunked(rows, batch)

    def iter_bare_entities(self, batch: int = 1000) -> Iterator[list[dict]]:
        """Yield entities whose ``releases`` list is empty, in pages.

        These hold no release's tag; an edge may still keep one. An entity with no
        ``releases`` field at all (a single-release document) is never yielded.

        Args:
            batch: Documents per page.

        Yields:
            Lists of stored entity documents.
        """
        return self._chunked(self._aql(_AQL_BARE_ENTITIES, self._entities_name), batch)

    def count_edges_with_release(self, release: str) -> int:
        """Return how many edges have a provenance entry for ``release``.

        An absent database or collection holds none (0). Any other server error propagates.
        """
        return self._count(_AQL_COUNT_EDGES_WITH_RELEASE, self._relationships_name, release)

    def count_entities_tagged(self, release: str) -> int:
        """Return how many entities list ``release`` in ``releases``.

        An absent database or collection holds none (0). Any other server error propagates.
        """
        return self._count(_AQL_COUNT_ENTITIES_TAGGED, self._entities_name, release)

    def has_entities_tagged(self, release: str) -> bool:
        """Return whether any entity lists ``release`` in ``releases``; it looks for one.

        An absent database or collection holds none (False). Any other server error propagates.
        """
        return self._count(_AQL_HAS_ENTITY_TAGGED, self._entities_name, release) > 0

    def _count(self, query: str, collection: str, release: str) -> int:
        """Run a statement that returns one number, reading an absence (only that) as 0."""
        rows = self._aql(query, collection, release=release)
        try:
            return next(rows, 0)  # the statement runs here, so an absence is raised here
        except ArangoServerError as exc:
            if _is_absence(exc):
                return 0
            raise
        finally:
            rows.close()

    def get_edges(self, keys: list[str]) -> dict[str, dict]:
        """Read several edges by ``_key``; absent keys are omitted.

        Args:
            keys: Edge ``_key`` values.

        Returns:
            A mapping of ``_key`` to stored edge document.
        """
        rows = self._aql(_AQL_BY_KEYS, self._relationships_name, keys=list(keys))
        return {d["_key"]: d for d in rows}

    def get_entities(self, keys: list[str]) -> dict[str, dict]:
        """Read several entities by ``_key``; absent keys are omitted.

        Args:
            keys: Entity ``_key`` values.

        Returns:
            A mapping of ``_key`` to stored entity document.
        """
        rows = self._aql(_AQL_BY_KEYS, self._entities_name, keys=list(keys))
        return {d["_key"]: d for d in rows}

    @staticmethod
    def _bulk_body(docs: list[dict]) -> list[dict]:
        """Copy docs without the store-managed ``_id``/``_rev``."""
        return [{k: v for k, v in d.items() if k not in _STORE_MANAGED} for d in docs]

    def put_edges(self, docs: list[dict]) -> None:
        """Replace several edges wholesale, by ``_key``, in one bulk write.

        One bad document fails the whole call, and nothing of it is stored.

        Args:
            docs: Full edge documents, each with ``_key``, ``_from`` and ``_to``.

        Raises:
            DocumentInsertError: The server refused a document.
        """
        if docs:
            self._edges.import_bulk(self._bulk_body(docs), on_duplicate="replace")

    def put_entities(self, docs: list[dict]) -> None:
        """Replace several entities wholesale, by ``_key``, in one bulk write.

        One bad document fails the whole call, and nothing of it is stored.

        Args:
            docs: Full entity documents, each with ``_key``.

        Raises:
            DocumentInsertError: The server refused a document.
        """
        if docs:
            self._entities.import_bulk(self._bulk_body(docs), on_duplicate="replace")

    def delete_edges(self, keys: list[str]) -> int:
        """Delete several edges by ``_key``; keys already gone are skipped.

        Args:
            keys: Edge ``_key`` values.

        Returns:
            How many edges were actually deleted.

        Raises:
            StoreWriteError: Any failure other than "not found".
        """
        return _delete_keys(self._edges, self._relationships_name, keys) if keys else 0

    def delete_entities(self, keys: list[str]) -> int:
        """Delete several entities by ``_key``; keys already gone are skipped.

        Args:
            keys: Entity ``_key`` values.

        Returns:
            How many entities were actually deleted.

        Raises:
            StoreWriteError: Any failure other than "not found".
        """
        return _delete_keys(self._entities, self._entities_name, keys) if keys else 0

    def entity_ids_with_edges(self, ids: list[str]) -> set[str]:
        """Return which of the given entity ids any edge touches, as source or target.

        Args:
            ids: Full entity handles ``<entities collection>/<key>``.

        Returns:
            The subset of ``ids`` that is the ``_from`` or ``_to`` of at least one edge.
        """
        found: set[str] = set()
        ids = list(ids)
        for i in range(0, len(ids), _ID_CHUNK):
            chunk = ids[i : i + _ID_CHUNK]
            found.update(self._aql(_AQL_IDS_WITH_EDGES, self._relationships_name, ids=chunk))
        return found

    def entity_ids_with_edges_excluding(self, ids: list[str], edge_keys: list[str]) -> set[str]:
        """Return which of the given entity ids an edge touches, leaving some edges out.

        This answers "would this entity still have an edge once these edges are gone?" without
        deleting anything, so a preview can predict what a delete pass will find.

        Args:
            ids: Full entity handles ``<entities collection>/<key>``.
            edge_keys: ``_key`` values of edges to leave out. Every query carries all of them,
                so a caller passes only the edges that may touch ``ids``.

        Returns:
            The subset of ``ids`` that is the ``_from`` or ``_to`` of at least one edge whose
            ``_key`` is not in ``edge_keys``.
        """
        found: set[str] = set()
        ids = list(ids)
        skip = sorted(set(edge_keys))
        for i in range(0, len(ids), _ID_CHUNK):
            chunk = ids[i : i + _ID_CHUNK]
            rows = self._aql(
                _AQL_IDS_WITH_OTHER_EDGES, self._relationships_name, ids=chunk, skip=skip
            )
            found.update(rows)
        return found
