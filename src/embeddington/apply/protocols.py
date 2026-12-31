"""Narrow writer interfaces the apply layer depends on (real adapters in a later plan)."""

from collections.abc import Iterable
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
    """Write surface for per-release feeds: bulk upserts and release-scoped point deletes."""

    def upsert_points(
        self, points: Iterable[tuple[str, list[float], dict]], batch: int = 256
    ) -> None:
        """Upsert ``(id, vector, payload)`` tuples, ``batch`` per request."""
        ...

    def delete_points_by_filenames_in_release(self, filenames: list[str], release: str) -> None:
        """Delete points whose payload ``filename`` is listed AND whose ``release`` matches."""
        ...


class ReleaseArangoWriter(Protocol):
    """Read-modify-write surface for per-release feeds, many documents per request.

    Reads return the stored documents by ``_key``, without the absent ones; writes replace
    whole documents. Store-managed fields (``_id``, ``_rev``) carried over from a read are
    never written back. A write or delete that fails for any one document raises; a delete
    of an absent document is not a failure.
    """

    def get_entities(self, keys: list[str]) -> dict[str, dict]: ...

    def get_edges(self, keys: list[str]) -> dict[str, dict]: ...

    def put_entities(self, docs: list[dict]) -> None: ...

    def put_edges(self, docs: list[dict]) -> None:
        """Replace edges by ``_key``; each document carries its ``_from`` and ``_to``."""
        ...

    def delete_entities(self, keys: list[str]) -> int: ...

    def delete_edges(self, keys: list[str]) -> int: ...

    def entity_ids_with_edges_excluding(self, ids: list[str], edge_keys: list[str]) -> set[str]:
        """Return which of ``ids`` an edge other than ``edge_keys`` has as an endpoint."""
        ...

    def entity_id(self, key: str) -> str:
        """Return the full handle ``<entities collection>/<key>``."""
        ...
