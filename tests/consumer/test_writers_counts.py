"""counts_by_type / counts_by_predicate: ordered, limited, release-scoped, absence-guarded."""

import pytest
from arango.exceptions import ArangoServerError

from consumer import writers


def _seeded(db):
    w = writers.ArangoConsumerWriter(db)
    for i, (t, rels) in enumerate(
        [("tool", ["a"]), ("tool", ["a", "b"]), ("tool", ["b"]), ("person", ["a"]), ("org", [])]
    ):
        db.collections["entities_v2"][f"e{i}"] = {"_key": f"e{i}", "type": t, "releases": rels}
    for i, (p, rel) in enumerate([("uses", "a"), ("uses", "b"), ("owns", "a")]):
        db.collections["relationships_v2"][f"r{i}"] = {
            "_key": f"r{i}",
            "predicate": p,
            "provenance": [{"release": rel}],
        }
    return w


def test_counts_by_type_orders_and_limits(fake_arango_db):
    w = _seeded(fake_arango_db)
    assert w.counts_by_type() == [("tool", 3), ("org", 1), ("person", 1)]
    assert w.counts_by_type(limit=2) == [("tool", 3), ("org", 1)]
    assert fake_arango_db.aql.opened == fake_arango_db.aql.closed


def test_counts_by_predicate_orders_and_scopes_to_a_release(fake_arango_db):
    w = _seeded(fake_arango_db)
    assert w.counts_by_predicate() == [("uses", 2), ("owns", 1)]
    assert w.counts_by_predicate(release="b") == [("uses", 1)]
    assert w.counts_by_type(release="b") == [("tool", 2)]


@pytest.mark.parametrize("method", ["counts_by_type", "counts_by_predicate"])
def test_counts_by_type_absent_collection_is_empty(fake_arango_db, method):
    w = writers.ArangoConsumerWriter(fake_arango_db)
    del fake_arango_db.collections["entities_v2"]
    del fake_arango_db.collections["relationships_v2"]
    assert getattr(w, method)() == []
    fake_arango_db.db_exists = False
    assert getattr(w, method)() == []


@pytest.mark.parametrize("method", ["counts_by_type", "counts_by_predicate"])
def test_counts_propagate_a_real_arango_failure(fake_arango_db, method):
    w = writers.ArangoConsumerWriter(fake_arango_db)
    fake_arango_db.server_error = (11, "not authorized to execute this request", 401)
    with pytest.raises(ArangoServerError) as exc:
        getattr(w, method)()
    assert exc.value.http_code == 401
