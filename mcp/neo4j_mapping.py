"""Pure, lossless mapping between source records and Neo4j properties.

Single source of truth for how Qdrant points and Arango entities/edges become
Neo4j nodes/relationships and back (issue #149). Used by the loader, the
fidelity gate and the Neo4j clients. No driver import: everything here is
plain dict/list transformation.

Conventions:
    * Arango ``_id/_key/_from/_to`` become ``id/key/from_id/to_id``; ``_rev`` is
      dropped (it is store-internal and never compared).
    * Neo4j cannot store null properties, so null-valued source fields are
      omitted and recorded in a ``null_fields`` list for the inverse.
    * Neo4j properties may only be primitives or homogeneous lists of them.
      Edge ``provenance`` is the one permitted nested field and is stored as
      ``provenance_json`` (+ derived ``provenance_count``). Any other nested
      field raises ``ValueError`` naming it. Qdrant payloads carry no nested
      values (``_node_content`` is already a JSON string), so the same rule
      applies to chunks.
    * Derived fields added for search (``name_variants_text``, ``name_norm``,
      ``name_text_en``, ``degree``, ``provenance_count``) are stripped by the
      inverses.

ArangoSearch analyzer emulation. ``find_entities`` seeds from the
v3 search view, which indexes ``name`` with two analyzers:
``<db>::norm_en`` (``norm``: locale en, case lower, accent false -- the whole
name as one lowercased, accent-stripped token) and the built-in ``text_en``
(``text``: ICU word segmentation, case lower, accent false, Snowball English
stemming, no stopwords). :func:`norm_en` and :func:`text_en_tokens` reproduce
both in Python; the loader stores their output as ``name_norm`` and
``name_text_en`` and the Neo4j KG client applies the same functions to the
needle, so both sides of every comparison are produced by one implementation
(Lucene analyzers are not used for matching: ``english`` removes stopwords,
uses Porter rather than Porter2 and keeps accents).
"""

import json
import re
import struct
import unicodedata
from functools import lru_cache
from typing import Any

import regex

META_KIND = "__collection_meta__"
NULL_FIELDS = "null_fields"
# Property the loader stamps on the :CollectionMeta node: the Qdrant collection the
# database was loaded from. Load metadata, not source data (fidelity ignores it); the
# vector client fails closed on any other collection name.
COLLECTION_BINDING = "qdrant_collection"
_LABEL_RE = re.compile(r"[A-Z][A-Za-z_]*")
_ENTITY_DERIVED = {"name_variants_text", "name_norm", "name_text_en", "degree"}
# Default Unicode word boundaries (UAX #29), the basis of ICU's word BreakIterator.
_WORD_BOUNDARY = regex.compile(r"(?wV1)\b")
# Arango's text_en segmenter (measured with TOKENS on ArangoDB 3.12.4, ICU 64.2):
# FULL STOP joins only digit.digit ("12.34", "v2.1") and breaks between letters
# ("sys_user.manager" -> two words), i.e. it acts as MidNum, not MidNumLet; colons
# stay MidLetter ("role:admin" is one word). A '.' not flanked by digits is
# replaced by a space before UAX #29 segmentation.
_NON_NUMERIC_FULL_STOP = regex.compile(r"(?<!\p{Nd})\.|\.(?!\p{Nd})")
# A segment is a word (ICU rule status != UBRK_WORD_NONE) only if it has a letter or
# a decimal digit: "_" alone and "²" are dropped, "__x" is kept.
_WORD_CHAR = regex.compile(r"[\p{Alphabetic}\p{Nd}]")
_EDGE_DERIVED = {"provenance_count"}
_PRIMS = (str, int, float, bool)


def _strip_accents(text: str) -> str:
    """ICU ``NFD; [:Nonspacing Mark:] Remove; NFC`` -- what ``accent: false`` does."""
    nfd = unicodedata.normalize("NFD", text)
    return unicodedata.normalize("NFC", "".join(c for c in nfd if unicodedata.category(c) != "Mn"))


def norm_en(text: str) -> str:
    """Emulate the ``norm_en`` analyzer (locale en, case lower, accent false).

    Args:
        text: Raw entity name.

    Returns:
        The single token ArangoSearch indexes: lowercased, accents removed.
    """
    return _strip_accents(text.lower())


@lru_cache(maxsize=1)
def _stemmer() -> Any:
    """Snowball English (Porter2) stemmer -- the libstemmer algorithm text_en uses."""
    import snowballstemmer

    return snowballstemmer.stemmer("english")


def text_en_tokens(text: str) -> list[str]:
    """Emulate ArangoSearch's built-in ``text_en`` analyzer (``TOKENS(text, "text_en")``).

    Word segmentation follows UAX #29 with FULL STOP treated as MidNum (what
    Arango's ICU 64.2 segmenter measurably does); segments without a letter or
    decimal digit (ICU rule status ``UBRK_WORD_NONE``) are dropped. CJK
    dictionary segmentation is not emulated. Each word is lowercased, stripped of
    accents and stemmed with Snowball English. No stopwords are removed.

    Args:
        text: Raw text (an entity name or a search needle).

    Returns:
        Tokens in input order, duplicates kept.
    """
    stem = _stemmer().stemWord
    tokens: list[str] = []
    for seg in _WORD_BOUNDARY.split(_NON_NUMERIC_FULL_STOP.sub(" ", text)):
        if _WORD_CHAR.search(seg):
            tokens.append(stem(_strip_accents(seg.lower())))
    return tokens


def safe_label(value: str, allowed: set[str]) -> str:
    """Validate a string for use as a Cypher label or relationship type.

    Args:
        value: Candidate label/type.
        allowed: The source's own distinct set of permitted values.

    Returns:
        ``value`` unchanged when valid.

    Raises:
        ValueError: If it fails ``^[A-Z][A-Za-z_]*$`` or is not in ``allowed``.
    """
    if not isinstance(value, str) or not _LABEL_RE.fullmatch(value):
        raise ValueError(f"unsafe label {value!r}")
    if value not in allowed:
        raise ValueError(f"label {value!r} not in allowed set")
    return value


def vector_bytes(v: list[float]) -> bytes:
    """Pack a vector as float32 little-endian bytes.

    Args:
        v: Vector components.

    Returns:
        ``len(v) * 4`` bytes.
    """
    return struct.pack(f"<{len(v)}f", *v)


def _check_value(field: str, val: Any) -> None:
    """Raise ValueError if ``val`` is not a Neo4j-storable property value."""
    if isinstance(val, _PRIMS):
        return
    if isinstance(val, list) and all(isinstance(x, _PRIMS) for x in val):
        if len({type(x) for x in val}) <= 1:
            return
    raise ValueError(f"nested or non-primitive field {field!r}")


def _flatten(doc: dict, skip: set[str]) -> dict:
    """Copy scalar fields, omitting nulls and recording them in null_fields."""
    out: dict = {}
    nulls: list[str] = []
    for k, v in doc.items():
        if k in skip:
            continue
        if v is None:
            nulls.append(k)
            continue
        _check_value(k, v)
        out[k] = v
    if nulls:
        out[NULL_FIELDS] = nulls
    return out


def _restore_nulls(props: dict, drop: set[str]) -> dict:
    """Inverse of _flatten: drop derived keys and re-add recorded nulls."""
    out = {k: v for k, v in props.items() if k not in drop and k != NULL_FIELDS}
    for k in props.get(NULL_FIELDS, []):
        out[k] = None
    return out


_ARANGO_IDS = {"_id": "id", "_key": "key", "_from": "from_id", "_to": "to_id"}


def _rename(doc: dict) -> dict:
    """Rename Arango underscore keys to Neo4j-safe names."""
    return {_ARANGO_IDS.get(k, k): v for k, v in doc.items()}


def _unrename(props: dict) -> dict:
    """Restore Arango underscore keys from Neo4j-safe names."""
    inv = {v: k for k, v in _ARANGO_IDS.items()}
    return {inv.get(k, k): v for k, v in props.items()}


def entity_to_node(doc: dict) -> dict:
    """Map an Arango entity to Neo4j node properties.

    Args:
        doc: Arango entity document.

    Returns:
        Property dict with ``id``, ``key``, all source fields except ``_rev``
        and derived ``name_variants_text``, plus ``name_norm`` and
        ``name_text_en`` when ``name`` is a string.

    Raises:
        ValueError: If a field is nested or non-primitive.
    """
    props = _flatten(_rename(doc), {"_rev"})
    props["name_variants_text"] = " ".join(doc.get("name_variants") or [])
    name = doc.get("name")
    if isinstance(name, str):
        props["name_norm"] = norm_en(name)
        props["name_text_en"] = " ".join(text_en_tokens(name))
    return props


def node_to_entity(props: dict) -> dict:
    """Inverse of :func:`entity_to_node` (derived fields stripped).

    Args:
        props: Neo4j node properties.

    Returns:
        The source entity minus ``_rev``.
    """
    return _unrename(_restore_nulls(props, _ENTITY_DERIVED))


def edge_to_rel(doc: dict) -> dict:
    """Map an Arango edge to Neo4j relationship properties.

    Args:
        doc: Arango edge document (``provenance`` is a list of dicts).

    Returns:
        Property dict with ``key``, ``id``, ``from_id``, ``to_id``, scalar
        fields, ``provenance_json`` and ``provenance_count``.

    Raises:
        ValueError: If any field other than ``provenance`` is nested.
    """
    props = _flatten(_rename(doc), {"_rev", "provenance"})
    if "provenance" in doc and doc["provenance"] is not None:
        prov = doc["provenance"]
        props["provenance_json"] = json.dumps(prov, sort_keys=False)
        props["provenance_count"] = len(prov)
    elif "provenance" in doc:
        props.setdefault(NULL_FIELDS, []).append("provenance")
    return props


def rel_to_edge(props: dict) -> dict:
    """Inverse of :func:`edge_to_rel`.

    Args:
        props: Neo4j relationship properties.

    Returns:
        The source edge minus ``_rev``.
    """
    out = _restore_nulls(props, _EDGE_DERIVED | {"provenance_json"})
    if "provenance_json" in props:
        out["provenance"] = json.loads(props["provenance_json"])
    return _unrename(out)


def point_to_chunk(point: dict) -> dict | None:
    """Map a Qdrant point to Chunk node properties.

    Args:
        point: ``{"id", "payload", "vector"}``.

    Returns:
        Properties with ``id``, ``embedding`` and every payload field, or
        ``None`` for the ``__collection_meta__`` point.

    Raises:
        ValueError: If a payload field is nested or collides with ``id``/
            ``embedding``.
    """
    payload = point["payload"]
    if payload.get("kind") == META_KIND:
        return None
    for reserved in ("id", "embedding", NULL_FIELDS):
        if reserved in payload:
            raise ValueError(f"payload field {reserved!r} collides with reserved name")
    props = _flatten(payload, set())
    props["id"] = str(point["id"])
    props["embedding"] = list(point["vector"])
    return props


def chunk_to_point(props: dict) -> dict:
    """Inverse of :func:`point_to_chunk`.

    Args:
        props: Chunk node properties.

    Returns:
        ``{"id", "payload", "vector"}``.
    """
    payload = _restore_nulls(props, {"id", "embedding"})
    return {"id": props["id"], "payload": payload, "vector": list(props["embedding"])}


def meta_point_to_node(point: dict) -> dict:
    """Map the ``__collection_meta__`` point to a CollectionMeta node.

    The zero vector is deliberately not carried (it must never be indexed).

    Args:
        point: The meta point.

    Returns:
        Properties with ``id`` and the payload fields.
    """
    props = _flatten(point["payload"], set())
    props["id"] = str(point["id"])
    return props
