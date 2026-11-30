"""Round-trip tests for the pure Neo4j record mapping (issue #149, task 3)."""

import json
import struct
from pathlib import Path

import neo4j_mapping as m
import pytest

FIX = Path(__file__).parent / "fixtures" / "neo4j_mapping"


def load(name):
    return json.loads((FIX / f"{name}.json").read_text())


def strip_rev(doc):
    return {k: v for k, v in doc.items() if k != "_rev"}


def test_entity_roundtrip_and_derived_fields():
    e = load("entity")
    n = m.entity_to_node(e)
    assert n["id"] == e["_id"] and n["key"] == e["_key"]
    assert "_rev" not in n and "_id" not in n
    assert n["name_variants_text"] == " ".join(e["name_variants"])
    n["degree"] = 3  # derived by a later task
    assert m.node_to_entity(n) == strip_rev(e)


def test_entity_null_and_nested():
    e = load("entity")
    e["note"] = None
    n = m.entity_to_node(e)
    assert "note" not in n
    assert m.node_to_entity(n) == strip_rev(e)
    e2 = load("entity")
    e2["blob"] = {"a": 1}
    with pytest.raises(ValueError, match="blob"):
        m.entity_to_node(e2)


def test_edge_roundtrip():
    e = load("edge")
    r = m.edge_to_rel(e)
    assert r["key"] == e["_key"] and r["id"] == e["_id"]
    assert r["from_id"] == e["_from"] and r["to_id"] == e["_to"]
    assert json.loads(r["provenance_json"]) == e["provenance"]
    assert r["provenance_count"] == 2
    assert "provenance" not in r and "_rev" not in r
    assert m.rel_to_edge(r) == strip_rev(e)


def test_edge_unexpected_nested_raises_with_name():
    e = load("edge")
    e["extra"] = [{"x": 1}]
    with pytest.raises(ValueError, match="extra"):
        m.edge_to_rel(e)


def test_chunk_roundtrip_bit_identical():
    p = load("point")
    c = m.point_to_chunk(p)
    assert c["id"] == p["id"]
    assert c["embedding"] == p["vector"]
    assert c["chunk_text"] == p["payload"]["chunk_text"]
    back = m.chunk_to_point(c)
    assert back == p
    assert m.vector_bytes(back["vector"]) == m.vector_bytes(p["vector"])


def test_chunk_empty_text_and_nested_payload():
    p = load("point")
    p["payload"]["chunk_text"] = ""
    assert m.chunk_to_point(m.point_to_chunk(p)) == p
    p2 = load("point")
    p2["payload"]["deep"] = {"a": 1}
    with pytest.raises(ValueError, match="deep"):
        m.point_to_chunk(p2)


def test_meta_point():
    mp = load("meta_point")
    assert m.point_to_chunk(mp) is None
    n = m.meta_point_to_node(mp)
    assert n["id"] == mp["id"] and n["kind"] == "__collection_meta__"
    assert n["embed_dim"] == 1024 and "embedding" not in n


def test_vector_bytes_float32_le():
    assert m.vector_bytes([1.0, -2.5]) == struct.pack("<2f", 1.0, -2.5)


def test_safe_label():
    preds = {"USES_TABLE", "NOT_OK1", "USES_TABLE\n"}
    assert m.safe_label("USES_TABLE", preds) == "USES_TABLE"
    for bad in ("X`) DETACH DELETE n//", "NOT_IN_SET", "NOT_OK1", "lower", "USES_TABLE\n"):
        with pytest.raises(ValueError):
            m.safe_label(bad, preds | {"X`) DETACH DELETE n//", "lower"})


# --- ArangoSearch analyzer emulation (task 6: find_entities parity) -----------


@pytest.mark.parametrize(
    "name, expected",
    [
        ("Enterprise Security", "enterprise security"),
        ("Café Résumé", "cafe resume"),  # norm_en: case lower, accent false
        ("sys_user", "sys_user"),
        ("ITSM Pro+", "itsm pro+"),  # norm keeps punctuation: one token, whole name
    ],
)
def test_norm_en_lowercases_and_strips_accents(name, expected):
    assert m.norm_en(name) == expected


# Expected values are Arango's own output: TOKENS(text, "text_en") on the battery
# ArangoDB 3.12.4 (ICU 64.2), captured during the #149 live phase.
@pytest.mark.parametrize(
    "text, tokens",
    [
        ("Assignment of incidents", ["assign", "of", "incid"]),  # no stopwords, Porter2
        ("ITSM Pro+", ["itsm", "pro"]),  # punctuation is not a word
        ("cmdb_ci.name sys_user", ["cmdb_ci", "name", "sys_us"]),  # '.' breaks letters
        ("role:admin", ["role:admin"]),  # ':' is MidLetter: one word (live failure 2)
        (
            "work.management.assignment.ignoreTravelTimeCalculation",  # live failure 1
            ["work", "manag", "assign", "ignoretraveltimecalcul"],
        ),
        ("sys_user (admin)", ["sys_us", "admin"]),
        (
            "read ACL on sys_user.manager which requires the sn_hs_csc.contractor role",
            [
                "read",
                "acl",
                "on",
                "sys_us",
                "manag",
                "which",
                "requir",
                "the",
                "sn_hs_csc",
                "contractor",
                "role",
            ],
        ),  # live failure 3: the candidate Neo4j missed
        ("Café Résumé", ["cafe", "resum"]),  # accents stripped before stemming
        ("v2.1 7.4", ["v2.1", "7.4"]),  # '.' joins digit.digit
        ("e.g. U.S.A.", ["e", "g", "u", "s", "a"]),
        ("3.14abc ab1.cd", ["3.14abc", "ab1", "cd"]),
        ("_ __x x²", ["__x", "x"]),  # "_" alone and "²" are not words
        (
            "ab'cd ab’cd ab:cd ab：cd ab,cd 12,34",
            ["ab'cd", "ab’cd", "ab:cd", "ab：cd", "ab", "cd", "12,34"],
        ),
        ('+-&&||!(){}[]^"~*?:\\/', []),
        ("", []),
    ],
)
def test_text_en_tokens_emulate_arango_text_en(text, tokens):
    assert m.text_en_tokens(text) == tokens


def test_entity_to_node_adds_search_fields_and_inverse_strips_them():
    e = load("entity")
    n = m.entity_to_node(e)
    assert n["name_norm"] == m.norm_en(e["name"])
    assert n["name_text_en"] == " ".join(m.text_en_tokens(e["name"]))
    assert m.node_to_entity(n) == strip_rev(e)


def test_entity_without_string_name_gets_no_search_fields():
    e = load("entity")
    e["name"] = None
    n = m.entity_to_node(e)
    assert "name_norm" not in n and "name_text_en" not in n
    assert m.node_to_entity(n) == strip_rev(e)
