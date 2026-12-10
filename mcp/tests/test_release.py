"""Release scope resolution (issue #154): current is declared, never guessed."""

import pytest
from release import ReleaseScope, ReleaseUndeclared, resolve_scope

BOTH = ["australia", "brazil"]


def test_explicit_name_scopes_to_it():
    s = resolve_scope("brazil", present=BOTH)
    assert (s.applied, s.label, s.source, s.warnings) == ("brazil", "brazil", "explicit", ())


def test_all_spans_every_release():
    s = resolve_scope("all", present=BOTH, env_default="australia")
    assert s.applied is None and s.label == "all"


def test_unknown_release_warns_and_lists_present():
    s = resolve_scope("zzz", present=BOTH)
    assert s.applied == "zzz"
    assert "Releases present: australia, brazil" in s.warnings[0]


@pytest.mark.parametrize("blank", ["", "   "])
def test_empty_release_matches_nothing_and_warns(blank):
    s = resolve_scope(blank, present=BOTH)
    assert s.applied == "" and s.label == "" and "empty release" in s.warnings[0]


def test_none_uses_declared_current():
    s = resolve_scope(None, declared="australia", present=BOTH)
    assert (s.applied, s.source) == ("australia", "manifest")


def test_env_overrides_declared():
    s = resolve_scope(None, env_default="brazil", declared="australia", present=BOTH)
    assert (s.applied, s.source) == ("brazil", "env")


def test_env_all_keeps_cross_release_default():
    """The maintainer's local instance can keep spanning releases by default."""
    s = resolve_scope(None, env_default="all", declared="australia", present=BOTH)
    assert s.applied is None and s.label == "all" and s.source == "env"


def test_sole_release_is_current_without_declaration():
    s = resolve_scope(None, present=["australia"])
    assert (s.applied, s.source) == ("australia", "sole-release")


def test_several_releases_and_nothing_declared_fails_loud():
    with pytest.raises(ReleaseUndeclared) as e:
        resolve_scope(None, present=BOTH)
    msg = str(e.value)
    # Three asserts, not one wrapped expression: the identifier transform changes this
    # line's length by one character, and a single expression near the 100-column limit
    # formats differently in the two repos.
    assert "australia, brazil" in msg
    assert "release=" in msg
    assert "EMBEDDINGTON_DEFAULT_RELEASE" in msg


def test_never_derives_current_from_names():
    # Alphabetical/wrapping order: a sort picks the wrong one, so we must refuse.
    with pytest.raises(ReleaseUndeclared):
        resolve_scope(None, present=["zurich", "australia"])


def test_empty_collection_is_unscoped():
    s = resolve_scope(None, present=[])
    assert s.applied is None and s.source == "no-releases"


def test_envelope_reports_applied_and_source():
    s = resolve_scope(None, declared="brazil", present=BOTH)
    assert s.envelope() == {"release_applied": "brazil", "release_source": "manifest"}
    assert isinstance(s, ReleaseScope)


def test_a_withheld_release_keeps_its_name_but_matches_nothing():
    """Issue #179: a half-added release is reported by name and filters on no data."""
    s = ReleaseScope("brazil", "brazil", "explicit", withheld=True)
    assert (s.match, s.label, s.envelope()) == (
        "",
        "brazil",
        {"release_applied": "brazil", "release_source": "explicit"},
    )
    assert ReleaseScope("brazil", "brazil", "explicit").match == "brazil"
    assert ReleaseScope("all", None, "explicit", withheld=True).match is None
