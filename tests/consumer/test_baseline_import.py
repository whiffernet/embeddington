"""Tests for the consumer baseline-import orchestration (Plan 3b / Phase D)."""

import pytest

from consumer import baseline_import
from embeddington.errors import ManifestError


def _entry():
    return {
        "tag": "baseline-2026-06",
        "head_sha": "c3d4",
        "points": 62717,
        "entities": 242937,
        "edges": 499836,
        "assets": {
            "qdrant": "technology.snapshot.zst",
            "arango": "arango-dump.tar.zst",
        },
        "sha256": {"qdrant": "qsha", "arango": "asha"},
    }


def test_import_baseline_orchestrates_in_order(tmp_path):
    calls = []

    def download_asset(tag, asset, dest, sha256):
        calls.append(("download", tag, asset, sha256))
        return str(dest)

    def decompress(path):
        calls.append(("decompress", path))
        return path[:-4]  # strip ".zst"

    def restore_qdrant(snap):
        calls.append(("restore_qdrant", snap))

    def restore_arango(dump):
        calls.append(("restore_arango", dump))

    def ensure_graph():
        calls.append(("ensure_graph",))

    def ensure_lexical_index():
        calls.append(("ensure_lexical_index",))
        return "ready"

    result = baseline_import.import_baseline(
        _entry(),
        tmp_path,
        download_asset,
        decompress,
        restore_qdrant,
        restore_arango,
        ensure_graph,
        ensure_lexical_index,
    )

    assert result["head_sha"] == "c3d4"  # still seeds the cursor
    assert result["chunk_text_status"] == "ready"  # the ensure's status lands in the result
    kinds = [c[0] for c in calls]
    # both assets downloaded (checksum-verified); only the Arango asset is decompressed
    # here -- the Qdrant leg is format-dependent and owns its own decompress, so
    # restore_qdrant receives the still-compressed asset (see baseline_import docstring).
    assert kinds.count("download") == 2
    assert kinds.count("decompress") == 1
    assert "restore_qdrant" in kinds and "restore_arango" in kinds
    # Downloads land in a per-restore scratch directory rather than the work dir root, so
    # cleanup can remove one directory instead of guessing at every intermediate the
    # decompression leaves behind.
    scratch = tmp_path / "baseline-baseline-2026-06"
    assert ("restore_qdrant", str(scratch / "technology.snapshot.zst")) in calls
    # the named graph is created LAST, then the lexical index is warmed AFTER it
    assert kinds[-2:] == ["ensure_graph", "ensure_lexical_index"]
    # checksums were passed through to the downloader
    assert ("download", "baseline-2026-06", "technology.snapshot.zst", "qsha") in calls


def test_import_baseline_surfaces_a_degraded_lexical_status(tmp_path):
    """A degraded ensure (e.g. Qdrant not green yet) must not fail the import --
    the status is surfaced for the caller to report, not raised."""

    def noop(*a, **k):
        return None

    result = baseline_import.import_baseline(
        _entry(),
        tmp_path,
        download_asset=lambda tag, asset, dest, sha256: str(dest),
        decompress=lambda p: p[:-4],
        restore_qdrant=noop,
        restore_arango=noop,
        ensure_graph=noop,
        ensure_lexical_index=lambda: "building",
    )

    assert result["chunk_text_status"] == "building"


def _refused(entry, tmp_path):
    """Import `entry`, expecting it to stop before anything ran or was written."""

    def never(*args, **_kwargs):
        raise AssertionError(f"ran with {args}")

    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(ManifestError, match="not a plain file name"):
        baseline_import.import_baseline(entry, work, never, never, never, never, never, never)
    assert list(tmp_path.rglob("*")) == [work]


@pytest.mark.parametrize("name", ["../x", "/etc/x", "a/b", "", ".", "..", "a\\b", None])
@pytest.mark.parametrize("store", ["qdrant", "arango"])
def test_an_asset_name_that_is_no_plain_file_name_stops_it_first(tmp_path, name, store):
    """The manifest is published data, and these names become paths (issue #191)."""
    entry = _entry()
    entry["assets"][store] = name
    _refused(entry, tmp_path)


@pytest.mark.parametrize("tag", ["x/../../../y", "/../../y", "a\\b"])
def test_a_tag_that_leaves_the_work_folder_stops_it_first(tmp_path, tag):
    """The folder named after the tag is deleted whole at the end."""
    _refused({**_entry(), "tag": tag}, tmp_path)
