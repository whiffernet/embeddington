"""Drop a release on REAL Qdrant and Arango (throwaway stacks only).

Skipped unless EMBEDDINGTON_IT_QDRANT_URL and EMBEDDINGTON_IT_ARANGO_URL are both set. Each test
gets a uniquely named Qdrant collection and Arango database, dropped at teardown, and its own
state dir under tmp_path. Points carry 8-dimensional vectors in a Cosine collection, so a
rollback is checked to give back the exact vectors Qdrant stored.
"""

import copy
import os
import random
import uuid

import pytest

from consumer import writers
from consumer.releases import drop as drop_mod
from consumer.releases import errors, state, stores
from consumer.releases.index import parse_index
from embeddington import release_ops
from embeddington.apply.apply_release import apply_release_diff
from tests.releases import fixtures as fx
from tests.releases.test_stores import _eid, _put_extras
from tests.releases.test_stores_integration import _bundle_with_uuid_points, _system

QDRANT_URL = os.environ.get("EMBEDDINGTON_IT_QDRANT_URL")
ARANGO_URL = os.environ.get("EMBEDDINGTON_IT_ARANGO_URL")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (QDRANT_URL and ARANGO_URL),
        reason="set EMBEDDINGTON_IT_QDRANT_URL and EMBEDDINGTON_IT_ARANGO_URL",
    ),
]

USER, PASSWORD = "root", ""
DIM = 8
INDEX = parse_index(copy.deepcopy(fx.INDEX_DOC))


@pytest.fixture
def live():
    """(qdrant, arango) real writers over a fresh collection and database."""
    from arango import ArangoClient
    from qdrant_client import QdrantClient

    tag = uuid.uuid4().hex[:10]
    collection, db_name = f"it_drop_{tag}", f"it_drop_{tag}"
    _system().create_database(db_name)
    db = ArangoClient(hosts=ARANGO_URL).db(db_name, username=USER, password=PASSWORD)
    db.create_collection("entities_v3")
    db.create_collection("relationships_v3", edge=True)
    client = QdrantClient(url=QDRANT_URL)
    qdrant = writers.QdrantConsumerWriter(client, collection)
    qdrant.ensure_collection(DIM, "Cosine", 16, 100)
    arango = writers.ArangoConsumerWriter(
        db, entities="entities_v3", relationships="relationships_v3"
    )
    try:
        yield qdrant, arango
    finally:
        if client.collection_exists(collection):
            client.delete_collection(collection)
        _system().delete_database(db_name, ignore_missing=True)


def _apply(release, qdrant, arango):
    """Apply the shared bundle for ``release``, its points given DIM-long vectors."""
    rng = random.Random(release)
    bundle = []
    for rec in _bundle_with_uuid_points(release):
        if rec.get("kind") == "point":
            rec = {**rec, "vector": [rng.uniform(-1, 1) for _ in range(DIM)]}
        bundle.append(rec)
    apply_release_diff(lambda: iter(bundle), release, qdrant, arango)


@pytest.fixture
def both(live):
    """Releases a and b, plus the shapes of ``_put_extras`` (E6 tagged a, touched by b's RB)."""
    qdrant, arango = live
    for release in ("a", "b"):
        _apply(release, qdrant, arango)
    _put_extras(arango)
    return qdrant, arango


def _hold(state_dir, *releases):
    held = {r: state.HeldRelease(r, "pinned") for r in releases}
    state.save(state_dir, state.ReleaseState(held=held))


def _drop(qdrant, arango, state_dir, name, now=fx.NOW):
    return drop_mod.drop_release(
        name, state_dir=state_dir, qdrant=qdrant, arango=arango, now=lambda: now, index=INDEX
    )


def _preview(qdrant, arango, state_dir, name):
    return drop_mod.preview_drop(
        name, state=state.load(state_dir), qdrant=qdrant, arango=arango, index=INDEX
    )


def _strip(doc):
    return {k: v for k, v in doc.items() if k not in ("_id", "_rev")}


def _picture(qdrant, arango):
    """Every point (vector and payload), entity and edge; the store-managed _id/_rev left out."""
    points = {}
    for release in ("a", "b", "c"):
        for page in qdrant.scroll_points_in_release(release):
            points.update({p["id"]: (p["vector"], p["payload"]) for p in page})
    assert qdrant.point_count() == len(points)  # no point outside a, b and c
    entities = {d["_key"]: _strip(d) for page in arango.iter_entities() for d in page}
    edges = {d["_key"]: _strip(d) for page in arango.iter_edges() for d in page}
    return copy.deepcopy((points, entities, edges))


def _strip_also(monkeypatch, other):
    real = release_ops.trim_edge_provenance

    def faulty(stored, release):
        trimmed = real(stored, release)
        return None if trimmed is None else real(trimmed, other)

    monkeypatch.setattr(release_ops, "trim_edge_provenance", faulty)


def _promised(result):
    return {k: v for k, v in result.__dict__.items() if k != "journal"}


def test_entity_ids_with_edges_excluding_on_a_real_graph(both):
    _, arango = both
    ids = [_eid(k) for k in ("E1", "E3", "E4", "E6", "E9")]
    assert arango.entity_ids_with_edges_excluding(ids, []) == {
        _eid("E1"),
        _eid("E3"),
        _eid("E4"),
        _eid("E6"),
    }
    assert arango.entity_ids_with_edges_excluding(ids, ["RA"]) == {
        _eid("E1"),  # R1 still touches it
        _eid("E4"),
        _eid("E6"),
    }
    assert arango.entity_ids_with_edges_excluding(ids, ["RA", "R1", "never"]) == {
        _eid("E4"),
        _eid("E6"),
    }
    assert arango.entity_ids_with_edges_excluding(ids, ["RB"]) == {_eid("E1"), _eid("E3")}


def test_a_verified_drop_on_real_stores(both, tmp_path):
    qdrant, arango = both
    _hold(tmp_path, "a", "b")
    b_before = stores.count_release(qdrant, arango, "b")

    preview = _preview(qdrant, arango, tmp_path, "a")
    result = _drop(qdrant, arango, tmp_path, "a")

    assert preview == drop_mod.DropPreview(
        release="a",
        points=1,
        edges_trimmed=1,
        edges_deleted=1,
        entities_untagged=3,
        entities_deleted=1,
        others={"b": stores.ReleaseCounts(1, 3, 2)},
        offered=True,
    )
    assert _promised(result) == _promised(preview)
    assert stores.count_release(qdrant, arango, "b") == b_before
    assert stores.count_release(qdrant, arango, "a") == stores.ReleaseCounts(0, 0, 0)
    assert sorted(state.load(tmp_path).held) == ["b"]
    assert result.journal is None  # a verified drop of an offered release deletes it (R43)
    assert list(drop_mod.backups_dir(tmp_path).iterdir()) == []
    _, entities, _ = _picture(qdrant, arango)
    assert entities["E6"]["releases"] == [] and "E3" not in entities


def test_a_forced_mismatch_rolls_back_to_an_identical_store(both, tmp_path, monkeypatch):
    qdrant, arango = both
    _hold(tmp_path, "a", "b")
    before = _picture(qdrant, arango)
    state_before = state.state_path(tmp_path).read_bytes()
    _strip_also(monkeypatch, "b")

    with pytest.raises(errors.ReleaseCheckFailed) as err:
        _drop(qdrant, arango, tmp_path, "a")

    assert "'b' (edges 2 to 1)" in err.value.detail
    assert _picture(qdrant, arango) == before
    assert state.state_path(tmp_path).read_bytes() == state_before
    kept = f"drop-a-{fx.NOW.replace(':', '-')}-rolled-back.jsonl.zst"
    assert sorted(p.name for p in drop_mod.backups_dir(tmp_path).iterdir()) == [kept]
    assert f"rolled back to how they were before the drop, and its journal is kept as {kept}" in (
        err.value.detail
    )


def test_a_count_preserving_change_to_another_release_rolls_back_on_real_stores(
    both, tmp_path, monkeypatch
):
    qdrant, arango = both
    _hold(tmp_path, "a", "b")
    before = _picture(qdrant, arango)
    state_before = state.state_path(tmp_path).read_bytes()
    real = release_ops.trim_edge_provenance

    def faulty(stored, release):  # R1 keeps b's entry, with another confidence
        trimmed = real(stored, release)
        if trimmed is not None:
            for entry in trimmed["provenance"]:
                if entry.get("release") == "b":
                    entry["confidence"] = 0.1
        return trimmed

    monkeypatch.setattr(release_ops, "trim_edge_provenance", faulty)

    with pytest.raises(errors.ReleaseCheckFailed) as err:
        _drop(qdrant, arango, tmp_path, "a")

    assert "1 edge lost or changed another release's entries" in err.value.detail
    assert "counts" not in err.value.detail  # no count moved
    assert "rolled back to how they were before the drop" in err.value.detail
    assert _picture(qdrant, arango) == before
    assert state.state_path(tmp_path).read_bytes() == state_before


def test_an_orphan_is_predicted_journaled_and_put_back_on_real_stores(both, tmp_path, monkeypatch):
    qdrant, arango = both
    _apply("c", qdrant, arango)  # E1, E2 and R1 for c too
    _hold(tmp_path, "a", "b", "c")
    _drop(qdrant, arango, tmp_path, "a")  # E6 is now bare, kept only by b's RB
    assert arango.get_entities(["E6"])["E6"]["releases"] == []

    preview = _preview(qdrant, arango, tmp_path, "b")
    assert preview.entities_deleted == 2  # E4, and the bare E6 once RB goes
    before = _picture(qdrant, arango)
    with monkeypatch.context() as m:
        _strip_also(m, "c")  # R1 loses c's entry too
        with pytest.raises(errors.ReleaseCheckFailed):
            _drop(qdrant, arango, tmp_path, "b", now="2026-12-08T09:30:00+00:00")
    assert _picture(qdrant, arango) == before  # E6 included

    result = _drop(qdrant, arango, tmp_path, "b", now="2026-12-09T10:45:00+00:00")

    assert _promised(result) == _promised(preview)
    assert arango.get_entities(["E6", "E4"]) == {}
    assert stores.count_release(qdrant, arango, "c") == preview.others["c"]
