# ruff: noqa: E501  (PUBLISHED is a literal copy of the real releases.json)
import copy
import json
import os
from pathlib import Path

import pytest

from consumer.releases import index
from embeddington.errors import ManifestError, SchemaVersionError

REPO = "whiffernet/embeddington"

PUBLISHED = json.loads(
    """
{"current": "brazil", "schema_version": "1.0", "releases": [
 {"baseline_size_bytes": 628090435, "disk_estimate_bytes": 2512361740, "feed_tag": "feed-brazil", "label": "Brazil", "name": "brazil", "status": "current"},
 {"baseline_size_bytes": 609237634, "disk_estimate_bytes": 2436950536, "feed_tag": "feed-australia", "frozen_on": "2026-12-05", "label": "Australia", "name": "australia", "status": "frozen"},
 {"baseline_size_bytes": 498459155, "disk_estimate_bytes": 1993836620, "feed_tag": "feed-zurich", "frozen_on": "2026-09-27", "label": "Zurich", "name": "zurich", "status": "frozen"}]}
"""
)


def _doc():
    return copy.deepcopy(PUBLISHED)


def test_guard_sets_embeddington_home(tmp_path):
    assert Path(os.environ["EMBEDDINGTON_HOME"]) == tmp_path


def test_parse_index_accepts_the_published_shape():
    idx = index.parse_index(_doc())
    assert idx.names() == ["brazil", "australia", "zurich"]
    assert idx.current == "brazil"
    assert idx.schema_version == "1.0"
    assert idx.get("zurich").frozen_on == "2026-09-27"
    assert idx.get("brazil").frozen_on is None
    assert idx.get("brazil").feed_tag == "feed-brazil"
    assert idx.get("brazil").baseline_size_bytes == 628090435
    assert idx.get("nope") is None


def test_parse_index_ignores_unknown_keys():
    doc = _doc()
    doc["future_top"] = 1
    doc["releases"][0]["future_field"] = {"x": 1}
    assert index.parse_index(doc).current == "brazil"


def test_parse_index_accepts_updated_status():
    doc = _doc()
    doc["releases"][1]["status"] = "updated"
    assert index.parse_index(doc).get("australia").status == "updated"


def test_parse_index_refuses_non_object():
    with pytest.raises(ManifestError):
        index.parse_index([])


def test_parse_index_refuses_other_schema_major():
    doc = _doc()
    doc["schema_version"] = "2.0"
    with pytest.raises(ManifestError, match="schema_version"):
        index.parse_index(doc)


def test_parse_index_refuses_missing_schema_version():
    doc = _doc()
    del doc["schema_version"]
    with pytest.raises(ManifestError):
        index.parse_index(doc)


def test_parse_index_refuses_duplicate_names():
    doc = _doc()
    doc["releases"][2]["name"] = "australia"
    with pytest.raises(ManifestError, match="duplicate"):
        index.parse_index(doc)


@pytest.mark.parametrize(
    "bad", ["Brazil", "bra zil", "-x", "x-", "a--b", "", "a_b", "../x", "brazil\n"]
)
def test_parse_index_refuses_bad_names(bad):
    doc = _doc()
    doc["releases"][2]["name"] = bad
    with pytest.raises(ManifestError, match="name"):
        index.parse_index(doc)


def test_parse_index_refuses_unknown_status():
    doc = _doc()
    doc["releases"][1]["status"] = "retired"
    with pytest.raises(ManifestError, match="status"):
        index.parse_index(doc)


def test_parse_index_refuses_no_current_entry():
    doc = _doc()
    doc["releases"][0]["status"] = "updated"
    with pytest.raises(ManifestError, match="current"):
        index.parse_index(doc)


def test_parse_index_refuses_two_current_entries():
    doc = _doc()
    doc["releases"][1]["status"] = "current"
    with pytest.raises(ManifestError, match="current"):
        index.parse_index(doc)


def test_parse_index_refuses_current_naming_another_release():
    doc = _doc()
    doc["current"] = "zurich"
    with pytest.raises(ManifestError, match="current"):
        index.parse_index(doc)


def test_parse_index_refuses_frozen_without_date():
    doc = _doc()
    del doc["releases"][1]["frozen_on"]
    with pytest.raises(ManifestError, match="frozen_on"):
        index.parse_index(doc)


@pytest.mark.parametrize(
    "bad", ["yesterday", "2026-13-40", "20261205", "2026-12-05\n", 20261205, None]
)
def test_parse_index_refuses_frozen_with_bad_date(bad):
    doc = _doc()
    doc["releases"][1]["frozen_on"] = bad
    with pytest.raises(ManifestError, match="frozen_on"):
        index.parse_index(doc)


@pytest.mark.parametrize("field", ["baseline_size_bytes", "disk_estimate_bytes"])
@pytest.mark.parametrize("bad", [-1, 1.5, "12", True, None])
def test_parse_index_refuses_bad_sizes(field, bad):
    doc = _doc()
    doc["releases"][0][field] = bad
    with pytest.raises(ManifestError, match=field):
        index.parse_index(doc)


@pytest.mark.parametrize("field", ["label", "feed_tag", "baseline_size_bytes"])
def test_parse_index_refuses_missing_fields(field):
    doc = _doc()
    del doc["releases"][0][field]
    with pytest.raises(ManifestError, match=field):
        index.parse_index(doc)


def test_fetch_index_reads_the_releases_tag(fake_fetcher_cls):
    url = f"https://github.com/{REPO}/releases/download/releases/releases.json"
    fetcher = fake_fetcher_cls({url: json.dumps(PUBLISHED).encode()})
    idx = index.fetch_index(fetcher, REPO)
    assert fetcher.requested == [url]
    assert idx.names() == ["brazil", "australia", "zurich"]


def test_fetch_index_refuses_non_json(fake_fetcher_cls):
    url = f"https://github.com/{REPO}/releases/download/releases/releases.json"
    with pytest.raises(ManifestError):
        index.fetch_index(fake_fetcher_cls({url: b"<html>"}), REPO)


def _manifest(release="australia", version="5.0.0"):
    m = {
        "schema_version": version,
        "baselines": [{"tag": "b", "head_sha": "c3d4", "assets": {}, "sha256": {}}],
        "diffs": [],
    }
    if release is not None:
        m["release"] = release
    return m


def _feed(fake_fetcher_cls, manifest, tag="feed-australia"):
    url = f"https://github.com/{REPO}/releases/download/{tag}/manifest.json"
    fetcher = fake_fetcher_cls({url: json.dumps(manifest).encode()})
    entry = index.parse_index(_doc()).get("australia")
    return index.feed_client(fetcher, REPO, entry), entry, fetcher, url


def test_feed_client_reads_the_releases_own_tag(fake_fetcher_cls):
    client, entry, fetcher, url = _feed(fake_fetcher_cls, _manifest())
    assert index.fetch_feed_manifest(client, entry)["release"] == "australia"
    assert fetcher.requested == [url]


def test_feed_manifest_must_name_its_release(fake_fetcher_cls):
    client, entry, *_ = _feed(fake_fetcher_cls, _manifest(release="zurich"))
    with pytest.raises(ManifestError, match="zurich"):
        index.fetch_feed_manifest(client, entry)


def test_feed_manifest_must_be_v5(fake_fetcher_cls):
    client, entry, *_ = _feed(fake_fetcher_cls, _manifest(version="4.0.0"))
    with pytest.raises(SchemaVersionError):
        index.fetch_feed_manifest(client, entry)


def test_feed_manifest_v6_is_refused_too(fake_fetcher_cls):
    client, entry, *_ = _feed(fake_fetcher_cls, _manifest(version="6.0.0"))
    with pytest.raises(SchemaVersionError):
        index.fetch_feed_manifest(client, entry)


def test_feed_manifest_without_release_is_refused(fake_fetcher_cls):
    client, entry, *_ = _feed(fake_fetcher_cls, _manifest(release=None))
    with pytest.raises(ManifestError):
        index.fetch_feed_manifest(client, entry)


# --- human_size: the one way a size is shown (decimal units, as the install wizard shows them) ---


@pytest.mark.parametrize(
    "n, shown",
    [
        (0, "0 MB"),
        (1, "1 MB"),  # a non-empty download never reads as nothing
        (1_499_999, "1 MB"),
        (1_500_000, "2 MB"),  # half up, not to even
        (2_500_000, "3 MB"),
        (628_090_435, "628 MB"),  # brazil's baseline
        (999_499_999, "999 MB"),
        (999_500_000, "1.0 GB"),  # would round to 1000 MB: shown in GB instead
        (1_000_000_000, "1.0 GB"),
        (1_049_999_999, "1.0 GB"),
        (1_050_000_000, "1.1 GB"),
        (1_735_787_224, "1.7 GB"),  # the three published baselines together
        (2_512_361_740, "2.5 GB"),  # brazil's disk estimate
        (12_345_678_901, "12.3 GB"),
    ],
)
def test_human_size_boundaries(n, shown):
    assert index.human_size(n) == shown


def test_human_size_of_the_published_releases():
    entries = index.parse_index(_doc()).releases
    assert [index.human_size(e.baseline_size_bytes) for e in entries] == [
        "628 MB",
        "609 MB",
        "498 MB",
    ]


@pytest.mark.parametrize("bad", [-1, True, 1.5, "628"])
def test_human_size_refuses_what_is_not_a_byte_count(bad):
    with pytest.raises(ValueError):
        index.human_size(bad)
