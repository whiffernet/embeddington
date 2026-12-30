"""Registry and SetupError contract tests."""

import re
from pathlib import Path

import pytest

from installer import errors


def test_every_code_matches_the_emb_pattern():
    assert errors.CODES  # non-empty
    for code in errors.CODES:
        assert re.fullmatch(r"EMB-\d\d", code), code


def test_anchor_is_lowercase_troubleshooting_url():
    assert errors.anchor("EMB-21") == (
        "https://github.com/whiffernet/embeddington/blob/main/docs/troubleshooting.md#emb-21"
    )


def test_setup_error_carries_code_friendly_fix():
    err = errors.SetupError("EMB-21", "Couldn't reach the Docker daemon.", "colima start")
    assert err.code == "EMB-21"
    assert err.friendly == "Couldn't reach the Docker daemon."
    assert err.fix == "colima start"
    assert str(err) == "[EMB-21] Couldn't reach the Docker daemon."


def test_setup_error_rejects_unregistered_codes():
    with pytest.raises(ValueError):
        errors.SetupError("EMB-98", "nope", "nope")


def test_expected_phase_ranges_are_present():
    # The spec's table, pinned: one representative per range.
    for code in ("EMB-10", "EMB-20", "EMB-31", "EMB-41", "EMB-51", "EMB-61"):
        assert code in errors.CODES


def test_claude_desktop_codes_are_registered():
    for code in ("EMB-53", "EMB-54", "EMB-55"):
        assert code in errors.CODES


def test_the_page_says_that_an_approved_change_can_be_made_and_not_be_seen():
    """`apply_prepared` raises EMB-82 for that too, and nothing failed part way then."""
    page = (Path(__file__).resolve().parents[2] / "docs" / "troubleshooting.md").read_text()
    entry = " ".join(page.split('<a id="emb-82"></a>')[1].split("<a id=")[0].split())
    assert "failed part way" in entry and "it was made and embeddington can't see it yet" in entry
    assert "already in place" in entry


def test_engine_codes_are_registered():
    for code in ("EMB-35", "EMB-71", "EMB-72", "EMB-73", "EMB-74", "EMB-81", "EMB-82", "EMB-99"):
        assert code in errors.CODES
