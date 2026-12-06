import pytest

from embeddington import errors
from embeddington.format import records


def test_header_roundtrip():
    h = records.header(
        schema_version="1.0",
        prev_sha="a1b2",
        head_sha="c3d4",
        points=2,
        entities=3,
        edges=4,
    )
    line = records.encode(h)
    back = records.decode(line)
    assert back == h
    assert records.is_header(back)
    assert back["_hdr"]["head_sha"] == "c3d4"


def test_point_upsert_roundtrip():
    rec = records.point_upsert(point_id="p1", vector=[0.1, 0.2], payload={"filename": "a.md"})
    back = records.decode(records.encode(rec))
    assert back["op"] == "upsert" and back["kind"] == "point"
    assert back["id"] == "p1" and back["vector"] == [0.1, 0.2]
    assert not records.is_header(back)


def test_entity_and_edge_upsert():
    e = records.entity_upsert(key="E1", doc={"name": "CMDB", "type": "Feature"})
    assert e["_key"] == "E1" and e["doc"]["type"] == "Feature"
    edge = records.edge_upsert(
        key="R1",
        from_="entities_v2/E1",
        to="entities_v2/E2",
        predicate="DEPENDS_ON",
        doc={"source_document": "a.md"},
    )
    assert edge["_from"] == "entities_v2/E1" and edge["predicate"] == "DEPENDS_ON"


def test_delete_builders():
    assert records.point_delete_by_filename("gone.md") == {
        "op": "delete",
        "kind": "point",
        "filename": "gone.md",
    }
    assert records.entity_delete("E9") == {
        "op": "delete",
        "kind": "entity",
        "_key": "E9",
    }
    assert records.edge_delete("R9") == {"op": "delete", "kind": "edge", "_key": "R9"}


def test_decode_rejects_unknown_op():
    with pytest.raises(errors.RecordError):
        records.decode('{"op": "frobnicate", "kind": "point"}')


def test_decode_rejects_unknown_kind():
    with pytest.raises(errors.RecordError):
        records.decode('{"op": "upsert", "kind": "sasquatch"}')


def test_decode_rejects_invalid_json():
    with pytest.raises(errors.RecordError):
        records.decode("{not json")


# --- v5 per-release records ---

from embeddington.errors import RecordError  # noqa: E402


def _ok_upsert_cases(rel):
    return [
        records.in_release(records.point_upsert("p", [0.1], {"release": rel}), rel),
        records.in_release(records.entity_upsert("k", {"releases": [rel]}), rel),
        records.in_release(
            records.edge_upsert(
                "k", "e/a", "e/b", "USES", {"provenance": [{"release": rel}, {"release": rel}]}
            ),
            rel,
        ),
    ]


def test_in_release_does_not_mutate():
    rec = records.entity_delete("k")
    out = records.in_release(rec, "brazil")
    assert out == {"op": "delete", "kind": "entity", "_key": "k", "release": "brazil"}
    assert "release" not in rec


def test_valid_records_pass():
    for rec in _ok_upsert_cases("brazil"):
        records.validate_release_record(rec, "brazil")
    for rec in (
        records.point_delete_in_release("brazil", "a.md"),
        records.edge_delete_in_release("brazil", "k"),
        records.entity_delete_in_release("brazil", "k"),
    ):
        records.validate_release_record(rec, "brazil")


def test_header_release_checked():
    h = records.header("5.0.0", "a", "b", 0, 0, 0, release="brazil")
    assert h["_hdr"]["release"] == "brazil"
    records.validate_release_record(h, "brazil")
    with pytest.raises(RecordError, match="release"):
        records.validate_release_record(h, "australia")
    with pytest.raises(RecordError, match="release"):
        records.validate_release_record(records.header("5.0.0", "a", "b", 0, 0, 0), "brazil")


def test_v4_header_unchanged():
    assert "release" not in records.header("4.0.0", "a", "b", 0, 0, 0)["_hdr"]


def test_point_upsert_payload_release_mismatch_refused():
    rec = records.in_release(records.point_upsert("p", [0.1], {"release": "australia"}), "brazil")
    with pytest.raises(RecordError, match="payload.release"):
        records.validate_release_record(rec, "brazil")
    rec = records.in_release(records.point_upsert("p", [0.1], {}), "brazil")
    with pytest.raises(RecordError, match="payload.release"):
        records.validate_release_record(rec, "brazil")


def test_filename_only_point_delete_is_refused_in_v5():
    rec = records.in_release(records.point_delete_by_filename("a.md"), "brazil")
    records.validate_release_record(rec, "brazil")
    idonly = records.in_release({"op": "delete", "kind": "point", "id": "p"}, "brazil")
    with pytest.raises(RecordError, match="filename"):
        records.validate_release_record(idonly, "brazil")


def test_edge_upsert_provenance_must_be_nonempty_list():
    for doc in ({}, {"provenance": []}, {"provenance": "x"}):
        rec = records.in_release(records.edge_upsert("k", "e/a", "e/b", "USES", doc), "brazil")
        with pytest.raises(RecordError, match="provenance"):
            records.validate_release_record(rec, "brazil")


def test_edge_upsert_with_foreign_provenance_is_refused():
    rec = records.in_release(
        records.edge_upsert(
            "k",
            "e/a",
            "e/b",
            "USES",
            {
                "predicate": "USES",
                "provenance": [{"release": "brazil"}, {"release": "australia"}],
            },
        ),
        "brazil",
    )
    with pytest.raises(RecordError, match="provenance"):
        records.validate_release_record(rec, "brazil")


def test_edge_delete_requires_key():
    rec = records.in_release({"op": "delete", "kind": "edge"}, "brazil")
    with pytest.raises(RecordError, match="_key"):
        records.validate_release_record(rec, "brazil")


def test_entity_upsert_releases_must_equal_exactly_release():
    for doc in ({}, {"releases": ["brazil", "australia"]}, {"releases": ["australia"]}):
        rec = records.in_release(records.entity_upsert("k", doc), "brazil")
        with pytest.raises(RecordError, match="releases"):
            records.validate_release_record(rec, "brazil")


def test_entity_delete_requires_key():
    rec = records.in_release({"op": "delete", "kind": "entity"}, "brazil")
    with pytest.raises(RecordError, match="_key"):
        records.validate_release_record(rec, "brazil")


def test_record_without_release_or_other_release_is_refused():
    rec = records.entity_delete("k")
    with pytest.raises(RecordError, match="release"):
        records.validate_release_record(rec, "brazil")
    with pytest.raises(RecordError, match="release"):
        records.validate_release_record(records.in_release(rec, "australia"), "brazil")


def test_validate_release_record_still_runs_base_validation():
    with pytest.raises(RecordError, match="unknown op"):
        records.validate_release_record(
            {"op": "zap", "kind": "point", "release": "brazil"}, "brazil"
        )
