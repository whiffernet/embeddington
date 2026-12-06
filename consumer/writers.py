"""Real Qdrant/Arango write adapters implementing Plan-1's writer protocols.

These write to the USER's local stack. An edge's ``predicate`` is carried inside the
record's ``doc`` and persisted as an attribute on the relationships edge (the
consumer half of Plan-1 I1 — no protocol change needed). ``ArangoConsumerWriter``
targets the pre-cutover v2 collections by default; a caller resolves the v3 pair via
``embeddington.apply.schema_names.resolve_schema_names`` for a v3 install.
"""

from arango.exceptions import ArangoServerError, CollectionListError, DocumentCountError
from qdrant_client import models as qmodels

# ArangoDB ERR codes that mean "the thing you asked about is not there".
_ERR_COLLECTION_NOT_FOUND = 1203
_ERR_DATABASE_NOT_FOUND = 1228

# Fields the store owns; a read-modify-write must not send them back.
_STORE_MANAGED = ("_id", "_rev")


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


class QdrantConsumerWriter:
    """Implements embeddington.apply.protocols.QdrantWriter against a qdrant client."""

    _DISTANCES = {"cosine": "Cosine", "dot": "Dot", "euclid": "Euclid"}

    def __init__(self, client, collection):
        self._client = client
        self._collection = collection

    @classmethod
    def connect(cls, url, collection):
        """Construct from a URL (the user's local Qdrant).

        Args:
            url: Base URL of the Qdrant instance (e.g. "http://localhost:6333").
            collection: Name of the Qdrant collection to write to.

        Returns:
            A QdrantConsumerWriter connected to the given collection.
        """
        from qdrant_client import QdrantClient

        return cls(QdrantClient(url=url), collection)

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


class ArangoConsumerWriter:
    """Implements embeddington.apply.protocols.ArangoWriter against a python-arango db.

    Which physical collections this writer targets is a construction-time choice, not
    a hardcoded fact: ``entities``/``relationships`` default to the pre-cutover v2
    names (byte-identical to every install before the kg_schema field existed), and a
    caller resolves the pair for a manifest baseline's ``kg_schema`` field via
    ``embeddington.apply.schema_names.resolve_schema_names`` before constructing one of
    these for a v3 install.
    """

    def __init__(self, db, *, entities="entities_v2", relationships="relationships_v2"):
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

        Returns:
            An ArangoConsumerWriter connected to the given database.
        """
        from arango import ArangoClient

        return cls(
            ArangoClient(hosts=url).db(db_name, username=username, password=password),
            entities=entities,
            relationships=relationships,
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
