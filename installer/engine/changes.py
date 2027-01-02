"""Preview-first changes: what one shows a person, the protocol every applier follows, and
the registry the Pending queue looks kinds up in.

A change describes itself with a `Preview` (the exact before and after, the steps, the
backup it will make, how to undo it), says whether it is already in place (`is_done`), and
applies itself (`apply`). Appliers register at import time; `installer.engine.appliers`
holds the built-in ones.
"""

import hashlib
import re
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from installer.engine.levels import Level

# A kind is lowercase words joined by hyphens ("path-entry"). Proposal ids and their file
# names are built from it, so nothing else may register.
KIND_PATTERN = r"[a-z0-9]+(?:-[a-z0-9]+)*"


@dataclass(frozen=True)
class Preview:
    """What a change will do, in words a person can check before saying yes.

    Attributes:
        title: One line naming the change.
        before: How things stand now. These lines are the change's fingerprint, so they
            name what the change depends on and never hold file contents or secrets.
        after: How things will stand once it is applied.
        steps: What applying does, in order.
        backup: The backup it will make, or None when there is nothing to back up.
        undo: How to put things back.
        about: Which scheduler a change to the nightly schedule is about, by `schedule.scheduler`'s
            name, where it isn't the crontab alone. Only the code that applies it asks; it is in
            no document.
        depends: A digest of what the change depends on and ``before`` can't tell, such as the
            settings of an entry it replaces. It is compared between the preview a person saw
            and their yes, in memory only: it is in no document, file or fingerprint.
    """

    title: str
    before: list[str]
    after: list[str]
    steps: list[str]
    backup: str | None
    undo: str
    about: str | None = None
    depends: str | None = None

    def to_dict(self):
        """Return the preview as a JSON-ready dict, without ``about`` and ``depends``."""
        shown = asdict(self)
        del shown["about"], shown["depends"]
        return shown


class Change(Protocol):
    """One kind of change the engine can make once a person approves it.

    Attributes:
        kind: The stable name proposals use (for example "path-entry").
        level: How much confirmation it needs.

    A kind may also name ``rivals``: the kinds that are one choice with it about the same
    thing. Applying it withdraws a waiting rival with the same params (`pending.approve`).
    ``ends`` names the kinds that have nothing left to do once it is applied: those are
    withdrawn whatever their params.
    ``one_waiting = True`` says only the newest proposal of the kind waits: a new one
    withdraws those with other params (`pending.propose`). ``setting`` is the
    ``(key, value)`` the change stands for, or a method that returns it for the params, saved
    once it is applied, so that later runs know what the person chose. ``took(ctx, params)``
    says whether an `apply` that returned did its work, for a kind whose `is_done` can come
    true only later; without it, `is_done` is asked. ``left_out(ctx, params)`` lists, in whole
    sentences, what an `is_done` that is true says nothing about (`pending.left_out`).
    """

    kind: str
    level: Level

    def preview(self, ctx: Any, params: dict[str, str]) -> Preview:
        """Describe the change as it would happen on this machine right now.

        Raises:
            SetupError: EMB-72 when the change or its params don't fit this machine.
        """
        ...

    def is_done(self, ctx: Any, params: dict[str, str]) -> bool:
        """True when the change is already in place, whoever made it."""
        ...

    def apply(self, ctx: Any, params: dict[str, str]) -> str:
        """Make the change.

        During approval, ``ctx.now()`` is pinned to the moment the preview was built, so
        a name stamped from it (a backup) matches the preview the person approved. It does
        not move while this runs: wait with ``ctx.sleep`` and count attempts, never time
        a wait with ``ctx.now()``.

        Returns:
            A one-line result for the person, naming the backup it made, if any.

        Raises:
            SetupError: When the change could not be made.
        """
        ...


REGISTRY: dict[str, Change] = {}


def register(change):
    """Add a change to `REGISTRY` under its kind, replacing any earlier one.

    Args:
        change: An object following the `Change` protocol.

    Returns:
        The same change, so this can wrap an instantiation.

    Raises:
        ValueError: When the kind isn't lowercase words joined by hyphens.
    """
    if not re.fullmatch(KIND_PATTERN, change.kind):
        raise ValueError(f"change kind {change.kind!r} must look like 'path-entry'")
    REGISTRY[change.kind] = change
    return change


def fingerprint(preview):
    """Fingerprint the state a preview was built against.

    Args:
        preview: A Preview.

    Returns:
        The sha256 hex digest of its ``before`` lines joined by newlines.
    """
    return hashlib.sha256("\n".join(preview.before).encode()).hexdigest()
