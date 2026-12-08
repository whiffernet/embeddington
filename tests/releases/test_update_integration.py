"""Update one held release on REAL Qdrant and Arango (throwaway stacks only).

Skipped unless EMBEDDINGTON_IT_QDRANT_URL and EMBEDDINGTON_IT_ARANGO_URL are both set. Each test
gets a uniquely named Qdrant collection and Arango database, dropped at teardown, and its own
state dir under tmp_path. The feeds are read through a fake fetcher: nothing reaches a network
beyond the two store URLs.
"""

import copy
import json
import os
import random
import uuid

import pytest

from consumer import writers
from consumer.releases import state, stores
from consumer.releases import update as update_mod
from consumer.releases.index import feed_client, parse_index
from embeddington import release_ops
from embeddington.apply.apply_release import apply_release_diff
from embeddington.format import records
from tests.apply.test_apply_release import _entry
from tests.releases import fixtures as fx
from tests.releases.conftest import FakeFetcher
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
LATER = "2026-12-08T03:00:00+00:00"


@pytest.fixture
def live():
    """(qdrant, arango) real writers over a fresh collection and database."""
    from arango import ArangoClient
    from qdrant_client import QdrantClient

    tag = uuid.uuid4().hex[:10]
    collection, db_name = f"it_update_{tag}", f"it_update_{tag}"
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


@pytest.fixture
def both(live):
    """Releases a and b, sharing shared.md, E1, E2 and R1, plus ``_put_extras``' shapes."""
    qdrant, arango = live
    for release in ("a", "b"):
        rng = random.Random(release)
        bundle = []
        for rec in _bundle_with_uuid_points(release):
            if rec.get("kind") == "point":
                rec = {**rec, "vector": [rng.uniform(-1, 1) for _ in range(DIM)]}
            bundle.append(rec)
        apply_release_diff(lambda b=bundle: iter(b), release, qdrant, arango)
    _put_extras(arango)
    return qdrant, arango


def _fetcher(*feeds):
    urls = {}
    for feed in feeds:
        base = f"https://github.com/{fx.REPO}/releases/download/feed-{feed.release}"
        urls[f"{base}/manifest.json"] = json.dumps(feed.manifest).encode("utf-8")
        for name, data in feed.assets.items():
            urls[f"{base}/{name}"] = data
    return FakeFetcher(urls)


def _strip(doc):
    return {k: v for k, v in doc.items() if k not in ("_id", "_rev")}


def _picture_of(qdrant, arango, release):
    """What ``release`` holds: its points, the entities it tags, its edge entries, its counts."""
    points = {}
    for page in qdrant.scroll_points_in_release(release):
        points.update({p["id"]: (p["vector"], p["payload"]) for p in page})
    entities = [_strip(d) for page in arango.iter_entities() for d in page]
    tagged = {d["_key"] for d in entities if release in d.get("releases", [])}
    entries = {}
    for page in arango.iter_edges():
        for doc in page:
            mine = [e for e in doc["provenance"] if e.get("release") == release]
            if mine:
                entries[doc["_key"]] = release_ops.canonical_provenance(mine)
    counts = stores.count_release(qdrant, arango, release)
    return copy.deepcopy((points, tagged, entries, counts))


def _only_tagged(arango, release):
    """The docs of the entities ``release`` alone tags."""
    docs = [_strip(d) for page in arango.iter_entities() for d in page]
    return {d["_key"]: d for d in docs if d.get("releases") == [release]}


def test_a_diff_applied_to_a_leaves_b_intact_on_real_stores(both, tmp_path):
    qdrant, arango = both
    b_before = _picture_of(qdrant, arango, "b")
    b_only = _only_tagged(arango, "b")
    a_before = _picture_of(qdrant, arango, "a")
    assert b_before[0] and b_before[2]["R1"] and b_before[2]["RB"]  # b has a point and entries
    assert set(b_only) == {"E4"}
    # a stops publishing shared.md, its R1 entry and its tag on E2, and asserts b's edge RB.
    rb_from_a = records.edge_upsert(
        "RB",
        _eid("E6"),
        _eid("E4"),
        "USES",
        {"predicate": "USES", "provenance": [_entry("a", confidence=0.4, doc="rb.md")]},
    )
    body = [
        records.point_delete_in_release("a", "shared.md"),
        records.edge_delete_in_release("a", "R1"),
        records.entity_delete_in_release("a", "E2"),
        records.in_release(rb_from_a, "a"),
    ]
    feed_a = fx.build_feed(
        "a", tmp_path / "feeds", diffs=[fx.diff_records("a", "a-base", "a-d1", body)]
    )
    feed_b = fx.build_feed("b", tmp_path / "feeds")
    held = {
        "a": state.HeldRelease("a", "pinned", cursor="a-base"),
        "b": state.HeldRelease("b", "pinned", cursor="b-base"),
    }
    state_dir = tmp_path / "state"
    state.save(state_dir, state.ReleaseState(held=held))
    fetcher = _fetcher(feed_a, feed_b)
    index = parse_index(copy.deepcopy(fx.INDEX_DOC))

    outcomes, proposals = update_mod.update_releases(
        index_loader=lambda: index,
        client_for=lambda entry: feed_client(fetcher, fx.REPO, entry),
        endpoints=fx.ENDPOINTS,  # only an add would use it, and this update adds nothing
        qdrant=qdrant,
        arango=arango,
        state_dir=state_dir,
        work_dir=tmp_path / "work",
        now=lambda: LATER,
    )

    assert [(o.release, o.outcome, o.applied, o.error) for o in outcomes] == [
        ("a", "updated", 1, None),
        ("b", "up-to-date", 0, None),
    ]
    assert proposals == []
    # a's side moved ...
    a_after = _picture_of(qdrant, arango, "a")
    assert a_before[0] and not a_after[0]  # a's only point (shared.md) is gone
    assert "R1" not in a_after[2] and "E2" not in a_after[1]
    assert [e["source_document"] for e in a_after[2]["RB"]] == ["a/rb.md"]
    # ... and b's points, tags and edge provenance, and the entities only b tags, are exactly
    # as they were.
    assert _picture_of(qdrant, arango, "b") == b_before
    assert {k: d for k, d in _only_tagged(arango, "b").items() if k in b_only} == b_only
    assert state.load(state_dir).held["a"].cursor == "a-d1"
    assert (state_dir / "current_release").read_text() == "a\n"
