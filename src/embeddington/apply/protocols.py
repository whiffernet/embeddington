"""Narrow writer interfaces the apply layer depends on (real adapters in a later plan)."""

from typing import Protocol


class QdrantWriter(Protocol):
    """Minimal write surface for the technology collection."""

    def upsert_point(self, point_id: str, vector: list[float], payload: dict) -> None: ...

    def delete_point(self, point_id: str) -> None: ...

    def delete_points_by_filename(self, filename: str) -> None: ...


class ArangoWriter(Protocol):
    """Minimal write surface for the KG's entity/relationship collections.

    Schema-generation-agnostic: which physical collections (``entities_v2`` /
    ``relationships_v2``, or their ``v3`` successors) an implementation actually
    writes into is a construction-time concern of the adapter (see
    ``consumer.writers.ArangoConsumerWriter`` and
    ``embeddington.apply.schema_names.resolve_schema_names``), not part of this
    protocol.
    """

    def upsert_entity(self, key: str, doc: dict) -> None: ...

    def upsert_edge(self, key: str, from_: str, to: str, doc: dict) -> None: ...

    def delete_entity(self, key: str) -> None: ...

    def delete_edge(self, key: str) -> None: ...


class ReleaseQdrantWriter(Protocol):
    """Write surface for per-release feeds: release-scoped point deletes."""

    def upsert_point(self, point_id: str, vector: list[float], payload: dict) -> None: ...

    def delete_points_by_filename_in_release(self, filename: str, release: str) -> None:
        """Delete points matching BOTH payload ``filename`` and payload ``release``."""
        ...


class ReleaseArangoWriter(Protocol):
    """Read-modify-write surface for per-release feeds.

    Reads return the stored document (None when absent); writes replace the whole
    document. Store-managed fields (``_id``, ``_rev``) carried over from a read are
    never written back.
    """

    def get_entity(self, key: str) -> dict | None: ...

    def get_edge(self, key: str) -> dict | None: ...

    def put_entity(self, key: str, doc: dict) -> None: ...

    def put_edge(self, key: str, from_: str, to: str, doc: dict) -> None: ...

    def delete_entity(self, key: str) -> None: ...

    def delete_edge(self, key: str) -> None: ...

    def entity_has_edges(self, entity_id: str) -> bool:
        """Return whether any edge has ``entity_id`` as its source or target."""
        ...

    def entity_id(self, key: str) -> str:
        """Return the full handle ``<entities collection>/<key>``."""
        ...
