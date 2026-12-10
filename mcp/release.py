"""Release scoping for the embeddington MCP (issue #154).

A collection can hold several ServiceNow docs releases. This module is the single
place that decides which release a tool call is scoped to. It is pure: no I/O, no
clients, so every rule is unit-testable and shared by the vector and KG lanes.

Rules (maintainer decisions, 2026-12-01):

* ``release=None`` means the *current* release. ``current`` is DECLARED, never guessed:
  it comes only from ``EMBEDDINGTON_DEFAULT_RELEASE`` (an override, which may be
  ``"all"``) or the producer-published field the consumer saved at update time. It is
  never derived from release names (alphabetical and wrapping, so a sort picks the
  oldest) and never from an upstream default branch.
* A collection holding exactly one release uses it (public installs).
* A collection holding several releases with nothing declared FAILS LOUDLY on
  ``release=None``; it never picks one.
* ``"all"`` spans every release. A named release scopes to it. An unknown or empty
  name returns nothing plus a warning listing the releases present; it never raises.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional

ALL = "all"

SOURCE_EXPLICIT = "explicit"
SOURCE_ENV = "env"
SOURCE_MANIFEST = "manifest"
SOURCE_SOLE = "sole-release"
SOURCE_NONE = "no-releases"


class ReleaseUndeclared(ValueError):
    """Several releases are present and no current release is declared."""


@dataclass(frozen=True)
class ReleaseScope:
    """The resolved release scope for one call.

    Attributes:
        requested: What the caller passed (None when omitted).
        applied: The release name to filter on, or None for no release filter.
        source: Where the scope came from (explicit, env, manifest, sole-release,
            no-releases).
        warnings: Human-readable notes for the response envelope.
        withheld: The named release's data must not be searched (its add stopped part
            way, issue #179): the call matches nothing, as for a release not present.
    """

    requested: Optional[str]
    applied: Optional[str]
    source: str
    warnings: tuple[str, ...] = field(default_factory=tuple)
    withheld: bool = False

    @property
    def match(self) -> Optional[str]:
        """The release value the stores filter on: ``applied``, or ``""`` when withheld.

        No data carries an empty release, so a withheld release finds nothing, just as a
        name no data carries does. None means no release filter.
        """
        return "" if self.withheld and self.applied is not None else self.applied

    @property
    def label(self) -> str:
        """The ``release_applied`` value reported to the caller."""
        return ALL if self.applied is None else self.applied

    def envelope(self) -> dict:
        """Fields every release-aware response carries."""
        return {"release_applied": self.label, "release_source": self.source}


def _clean(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    return value.strip()


def resolve_scope(
    requested: Optional[str],
    *,
    env_default: Optional[str] = None,
    declared: Optional[str] = None,
    present: Optional[Iterable[str]] = None,
) -> ReleaseScope:
    """Resolve a tool call's release scope.

    Args:
        requested: The caller's ``release`` argument (None = current).
        env_default: ``EMBEDDINGTON_DEFAULT_RELEASE`` (override; may be ``"all"``).
        declared: The producer-declared current release saved by the consumer.
        present: The release names actually in the collection, when known.

    Returns:
        The resolved ``ReleaseScope``.

    Raises:
        ReleaseUndeclared: ``requested`` is None, several releases are present and
            neither ``env_default`` nor ``declared`` names one.
    """
    present_list = sorted({p for p in (present or []) if p})
    req = _clean(requested)

    if requested is not None:
        if req == ALL:
            return ReleaseScope(requested, None, SOURCE_EXPLICIT)
        warnings: tuple[str, ...] = ()
        if not req or (present_list and req not in present_list):
            shown = repr(req) if req else "an empty release"
            warnings = (
                f"unknown release {shown}: no results. Releases present: "
                f"{', '.join(present_list) or 'none'}",
            )
        # applied="" (empty name) filters on a value no chunk carries: nothing matches.
        return ReleaseScope(requested, req, SOURCE_EXPLICIT, warnings)

    env = _clean(env_default)
    if env:
        applied = None if env == ALL else env
        return ReleaseScope(None, applied, SOURCE_ENV)
    dec = _clean(declared)
    if dec:
        return ReleaseScope(None, dec, SOURCE_MANIFEST)
    if len(present_list) == 1:
        return ReleaseScope(None, present_list[0], SOURCE_SOLE)
    if not present_list:
        return ReleaseScope(None, None, SOURCE_NONE)
    raise ReleaseUndeclared(
        f"no current release is declared and {len(present_list)} releases are present "
        f"({', '.join(present_list)}). Pass release='<name>' (or 'all'), or declare the "
        "current release with EMBEDDINGTON_DEFAULT_RELEASE (or update from a producer "
        "manifest that publishes current_release)."
    )
