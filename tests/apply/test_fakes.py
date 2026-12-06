def test_fake_qdrant_upsert_is_idempotent(fake_qdrant):
    fake_qdrant.upsert_point("p1", [0.1], {"filename": "a.md"})
    fake_qdrant.upsert_point("p1", [0.9], {"filename": "a.md"})  # overwrite
    assert len(fake_qdrant.points) == 1
    assert fake_qdrant.points["p1"]["vector"] == [0.9]


def test_fake_qdrant_delete_by_filename(fake_qdrant):
    fake_qdrant.upsert_point("p1", [0.1], {"filename": "a.md"})
    fake_qdrant.upsert_point("p2", [0.2], {"filename": "b.md"})
    fake_qdrant.delete_points_by_filename("a.md")
    assert set(fake_qdrant.points) == {"p2"}
    fake_qdrant.delete_points_by_filename("nope.md")  # no error when absent


def test_fake_arango_entity_and_edge(fake_arango):
    fake_arango.upsert_entity("E1", {"name": "CMDB"})
    fake_arango.upsert_entity("E1", {"name": "CMDB2"})  # overwrite
    assert fake_arango.entities["E1"]["name"] == "CMDB2"
    fake_arango.upsert_edge("R1", "entities_v2/E1", "entities_v2/E2", {"predicate": "USES"})
    fake_arango.delete_edge("R1")
    fake_arango.delete_edge("R1")  # idempotent, no error
    assert fake_arango.edges == {}


def test_fakes_implement_release_protocols(fake_qdrant, fake_arango):
    fake_qdrant.upsert_point("pA", [0.1], {"filename": "a.md", "release": "R1"})
    fake_qdrant.upsert_point("pB", [0.1], {"filename": "a.md", "release": "R2"})
    fake_qdrant.upsert_point("pC", [0.1], {"filename": "b.md", "release": "R1"})
    fake_qdrant.delete_points_by_filename_in_release("a.md", "R1")
    assert set(fake_qdrant.points) == {"pB", "pC"}

    assert fake_arango.get_entity("E1") is None and fake_arango.get_edge("R1") is None
    fake_arango.put_entity("E1", {"name": "x", "_rev": "old"})
    assert fake_arango.get_entity("E1") == {"name": "x"}
    eid = fake_arango.entity_id("E1")
    assert eid.endswith("/E1")
    assert fake_arango.entity_has_edges(eid) is False
    fake_arango.put_edge("R1", eid, fake_arango.entity_id("E2"), {"predicate": "USES", "_id": "z"})
    assert fake_arango.get_edge("R1") == {"predicate": "USES"}
    assert fake_arango.entity_has_edges(eid) is True
    assert fake_arango.entity_has_edges(fake_arango.entity_id("E2")) is True
    fake_arango.delete_edge("R1")
    assert fake_arango.entity_has_edges(eid) is False
    fake_arango.delete_entity("E1")
    assert fake_arango.get_entity("E1") is None
