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
    got = fake_arango.get_entity("E1")
    assert {k: v for k, v in got.items() if k not in ("_id", "_rev")} == {"name": "x", "_key": "E1"}
    assert got["_id"] == "entities_v3/E1" and got["_rev"]
    assert "_id" not in fake_arango.entities["E1"] and "_rev" not in fake_arango.entities["E1"]
    eid = fake_arango.entity_id("E1")
    assert eid.endswith("/E1")
    assert fake_arango.entity_has_edges(eid) is False
    fake_arango.put_edge("R1", eid, fake_arango.entity_id("E2"), {"predicate": "USES", "_id": "z"})
    edge = fake_arango.get_edge("R1")
    assert {k: v for k, v in edge.items() if k not in ("_id", "_rev")} == {
        "predicate": "USES",
        "_key": "R1",
        "_from": eid,
        "_to": fake_arango.entity_id("E2"),
    }
    assert edge["_id"] == "relationships_v3/R1"
    assert "_rev" not in fake_arango.edges["R1"]["doc"]
    assert fake_arango.entity_has_edges(eid) is True
    assert fake_arango.entity_has_edges(fake_arango.entity_id("E2")) is True
    fake_arango.delete_edge("R1")
    assert fake_arango.entity_has_edges(eid) is False
    fake_arango.delete_entity("E1")
    assert fake_arango.get_entity("E1") is None


def test_fake_arango_reads_do_not_alias_stored_state(fake_arango):
    nested = {"provenance": [{"release": "R1"}]}
    fake_arango.put_entity("E1", nested)
    nested["provenance"].append({"release": "leak-in"})  # caller mutates after write
    got = fake_arango.get_entity("E1")
    got["provenance"].append({"release": "leak-out"})  # caller mutates a read
    assert fake_arango.get_entity("E1")["provenance"] == [{"release": "R1"}]
    fake_arango.put_edge("R1", "a/1", "a/2", {"provenance": [1]})
    fake_arango.get_edge("R1")["provenance"].append(2)
    assert fake_arango.get_edge("R1")["provenance"] == [1]


def test_fake_arango_rev_is_deterministic_from_content(fake_arango):
    other = type(fake_arango)()
    for f in (fake_arango, other):
        f.put_entity("E1", {"name": "x", "_rev": "stale"})
    assert fake_arango.get_entity("E1")["_rev"] == other.get_entity("E1")["_rev"]
    before = fake_arango.get_entity("E1")["_rev"]
    fake_arango.put_entity("E1", {"name": "y"})
    assert fake_arango.get_entity("E1")["_rev"] != before


def test_fake_qdrant_release_primitives(fake_qdrant):
    fake_qdrant.upsert_points([("a1", [0.1], {"release": "a"}), ("b1", [0.2], {"release": "b"})])
    assert fake_qdrant.count_points_in_release("a") == 1
    assert list(fake_qdrant.scroll_points_in_release("b")) == [
        [{"id": "b1", "vector": [0.2], "payload": {"release": "b"}}]
    ]
    fake_qdrant.delete_points_in_release("a")
    assert set(fake_qdrant.points) == {"b1"}
    assert fake_qdrant.vector_size() is None
    fake_qdrant.ensure_collection(8, "Cosine", 16, 100)
    fake_qdrant.ensure_collection(4, "Cosine", 16, 100)  # never reconfigures
    assert fake_qdrant.vector_size() == 8


def test_fake_arango_release_primitives(fake_arango):
    fake_arango.put_entities([{"_key": "E1", "releases": ["a"]}, {"_key": "E2", "releases": ["b"]}])
    fake_arango.put_edges(
        [
            {
                "_key": "R1",
                "_from": "entities_v3/E1",
                "_to": "entities_v3/E2",
                "provenance": [{"release": "a"}],
            }
        ]
    )
    assert (
        fake_arango.count_entities_tagged("a") == 1
        and fake_arango.count_edges_with_release("a") == 1
    )
    assert {d["_key"] for page in fake_arango.iter_edges_with_release("b") for d in page} == set()
    assert fake_arango.entity_ids_with_edges(["entities_v3/E1", "entities_v3/E9"]) == {
        "entities_v3/E1"
    }
    assert fake_arango.collection_names() == {"entities_v3", "relationships_v3"}
    fake_arango.delete_edges(["R1", "none"])
    fake_arango.delete_entities(["E1", "none"])
    assert (
        set(fake_arango.get_entities(["E1", "E2"])) == {"E2"}
        and fake_arango.get_edges(["R1"]) == {}
    )
