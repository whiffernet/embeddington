import pytest

from embeddington import errors
from embeddington.apply import cursor


def _manifest(schema_version="1.0"):
    return {
        "schema_version": schema_version,
        "baselines": [
            {
                "tag": "baseline-2026-06",
                "head_sha": "c3d4",
                "points": 10,
                "entities": 1,
                "edges": 1,
                "assets": {"qdrant": "q.zst", "arango": "a.zst"},
                "sha256": {"qdrant": "x", "arango": "y"},
            }
        ],
        "diffs": [
            {
                "prev_sha": "c3d4",
                "head_sha": "e5f6",
                "asset": "diff-e5f6.jsonl.zst",
                "sha256": "1",
            },
            {
                "prev_sha": "e5f6",
                "head_sha": "a7b8",
                "asset": "diff-a7b8.jsonl.zst",
                "sha256": "2",
            },
        ],
    }


def test_fresh_user_gets_baseline_plus_all_diffs():
    plan = cursor.plan_update(None, _manifest())
    assert plan.mode == "baseline"
    assert plan.baseline["tag"] == "baseline-2026-06"
    assert [d["head_sha"] for d in plan.diffs] == ["e5f6", "a7b8"]


def test_cursor_at_head_is_up_to_date():
    plan = cursor.plan_update("a7b8", _manifest())
    assert plan.mode == "up_to_date"
    assert plan.diffs == []


def test_cursor_in_chain_applies_only_remaining_diffs():
    plan = cursor.plan_update("e5f6", _manifest())
    assert plan.mode == "diffs"
    assert [d["head_sha"] for d in plan.diffs] == ["a7b8"]


def test_cursor_at_baseline_head_applies_all_diffs():
    plan = cursor.plan_update("c3d4", _manifest())
    assert plan.mode == "diffs"
    assert [d["head_sha"] for d in plan.diffs] == ["e5f6", "a7b8"]


def test_unreachable_cursor_falls_back_to_baseline():
    plan = cursor.plan_update("deadbeef", _manifest())  # cursor not in retained chain
    assert plan.mode == "baseline"
    assert [d["head_sha"] for d in plan.diffs] == ["e5f6", "a7b8"]


def test_schema_major_bump_is_gated():
    with pytest.raises(errors.SchemaVersionError):
        cursor.plan_update("e5f6", _manifest(schema_version="5.0"))


def test_supported_major_is_4_and_major4_passes():
    """The kg-v3-cutover release: a schema-aware client understands chain major 4."""
    assert cursor.SUPPORTED_SCHEMA_MAJOR == 4
    cursor.plan_update(None, _manifest(schema_version="4.0"))


def test_major5_still_refused():
    with pytest.raises(errors.SchemaVersionError):
        cursor.plan_update(None, _manifest(schema_version="5.0"))


def test_an_older_client_still_refuses_major4():
    """A client that has NOT taken the kg_schema-aware release must refuse a
    re-rooted (major 4) chain rather than corrupt its graph -- the whole point of
    the major bump: old installs stop cold instead of applying v3 diffs against
    v2 collections."""
    with pytest.raises(errors.SchemaVersionError):
        cursor.plan_update(None, _manifest(schema_version="4.0"), supported_major=3)


def test_an_older_major_is_still_accepted():
    """The gate is `major > supported`, so a schema-2 manifest still applies.

    Deliberate: a newer consumer reading an older chain is forward
    compatibility, and the replace-semantics baseline restore this release adds
    is correct for a 2.x baseline too -- merging was a bug under both schemas.
    Only a manifest NEWER than this consumer understands is refused.
    """
    cursor.plan_update(None, _manifest(schema_version="2.0"))


def test_chain_gap_raises():
    m = _manifest()
    m["diffs"][1]["prev_sha"] = "WRONG"  # break the chain
    with pytest.raises(errors.ChainGapError):
        cursor.plan_update("c3d4", m)


def test_multiple_baselines_picks_latest():
    """baselines[-1] (latest) is chosen; old baseline's SHA is not used."""
    m = {
        "schema_version": "1.0",
        "baselines": [
            {
                "tag": "baseline-old",
                "head_sha": "old1",
                "points": 5,
                "entities": 1,
                "edges": 1,
                "assets": {"qdrant": "q.zst", "arango": "a.zst"},
                "sha256": {"qdrant": "x", "arango": "y"},
            },
            {
                "tag": "baseline-new",
                "head_sha": "new1",
                "points": 10,
                "entities": 2,
                "edges": 2,
                "assets": {"qdrant": "q2.zst", "arango": "a2.zst"},
                "sha256": {"qdrant": "p", "arango": "q"},
            },
        ],
        "diffs": [
            {
                "prev_sha": "new1",
                "head_sha": "new2",
                "asset": "d.jsonl.zst",
                "sha256": "1",
            },
        ],
    }
    plan = cursor.plan_update(None, m)
    assert plan.mode == "baseline"
    assert plan.baseline["tag"] == "baseline-new"
    assert [d["head_sha"] for d in plan.diffs] == ["new2"]

    fallback = cursor.plan_update("old1", m)  # old baseline SHA is unreachable -> latest baseline
    assert fallback.mode == "baseline"
    assert fallback.baseline["tag"] == "baseline-new"


def test_fresh_install_no_diffs_returns_baseline_with_empty_diffs():
    """A manifest with no diffs yet: fresh install gets baseline + empty diff list."""
    m = {
        "schema_version": "1.0",
        "baselines": [
            {
                "tag": "baseline-only",
                "head_sha": "b1",
                "points": 100,
                "entities": 10,
                "edges": 5,
                "assets": {"qdrant": "q.zst", "arango": "a.zst"},
                "sha256": {"qdrant": "x", "arango": "y"},
            },
        ],
        "diffs": [],
    }
    plan = cursor.plan_update(None, m)
    assert plan.mode == "baseline"
    assert plan.baseline["tag"] == "baseline-only"
    assert plan.diffs == []


def test_already_at_baseline_head_with_no_diffs_is_up_to_date():
    """After installing the only baseline, with no diffs, client is up_to_date."""
    m = {
        "schema_version": "1.0",
        "baselines": [
            {
                "tag": "baseline-only",
                "head_sha": "b1",
                "points": 100,
                "entities": 10,
                "edges": 5,
                "assets": {"qdrant": "q.zst", "arango": "a.zst"},
                "sha256": {"qdrant": "x", "arango": "y"},
            },
        ],
        "diffs": [],
    }
    plan = cursor.plan_update("b1", m)
    assert plan.mode == "up_to_date"
    assert plan.diffs == []


def _release_manifest(schema_version, **extra):
    m = _manifest(schema_version)
    m.update(extra)
    return m


def test_legacy_planner_refuses_v5():
    m = _release_manifest("5.0.0", release="brazil")
    with pytest.raises(errors.SchemaVersionError):
        cursor.plan_update(None, m)


def test_release_planner_accepts_only_major_5():
    v5 = _release_manifest("5.0.0", release="brazil")
    assert cursor.plan_release_update(None, v5).mode == "baseline"
    with pytest.raises(errors.SchemaVersionError):
        cursor.plan_release_update(None, _release_manifest("4.0.0"))
    with pytest.raises(errors.SchemaVersionError):
        cursor.plan_release_update(None, _release_manifest("6.0.0", release="brazil"))


def test_release_planner_walks_chain_like_legacy():
    v5 = _release_manifest("5.0.0", release="brazil")
    assert cursor.plan_release_update("c3d4", v5).mode == "diffs"
    assert cursor.plan_release_update("a7b8", v5).mode == "up_to_date"
    assert cursor.plan_release_update("zzzz", v5).mode == "baseline"


def test_release_schema_major_is_5_and_legacy_stays_4():
    assert cursor.RELEASE_SCHEMA_MAJOR == 5
    assert cursor.SUPPORTED_SCHEMA_MAJOR == 4
