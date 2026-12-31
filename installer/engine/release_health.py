"""What is wrong with each held release, in one place, and the words and the fix for it.

A held release's data can be gone from the stores, or incomplete because an add or a drop of it
stopped part way (its restoring marker says which). The doctor, the status, the release list, the
proof of life and the cards all ask here, so they say the same and name a fix that works: a
release that the feed no longer offers can't be added again, and the only release of an install
can't be dropped.

An unfinished migrate or undo goes before all that: until it is finished, any other change is
refused. And while a change is running, a marker means that it is at work, not that it stopped.

No store is asked here: who has asked them hands in the releases that are gone.
"""

import json
from dataclasses import dataclass
from pathlib import Path

from consumer.releases import state as state_mod
from consumer.releases.lock import install_lock_taken
from embeddington.errors import ManifestError

GET_IT_BACK = "embeddington update"
MIGRATE_UNDO = "embeddington releases migrate --undo"
# What is said when it can't be known which --releases the migrate began with; the cards built
# where that is known (`release_cards.for_migrate`) put the exact command in its place.
SAME_MIGRATE = (
    "the same embeddington releases migrate command that began it (with the same --releases, "
    "if you gave one)"
)
UNFINISHED = {
    "migrate": f"A migrate didn't finish: run {SAME_MIGRATE} again to finish it, or "
    f"{MIGRATE_UNDO} to go back.",
    "undo": f"An undo didn't finish: run {MIGRATE_UNDO} again.",
}
RUNNING = "a change to your releases is running"


@dataclass(frozen=True)
class Trouble:
    """One held release that isn't whole.

    Attributes:
        release: The release.
        kind: ``"emptied"`` (its data is gone), ``"add"`` or ``"drop"`` (that stopped part way,
            so its data is incomplete).
        offered: The feed still offers it, as far as this install knows.
        only: It is the only release the install holds.
    """

    release: str
    kind: str
    offered: bool = True
    only: bool = False

    @property
    def repair_helps(self) -> bool:
        """Whether a repair, or an update that a person starts, makes it whole."""
        return self.offered and self.kind != "drop"

    @property
    def what(self) -> str:
        """What is wrong, without a full stop: "its last add didn't finish"."""
        words = {
            "emptied": "its data is gone",
            "add": "its last add didn't finish",
            "drop": "its last drop didn't finish",
        }[self.kind]
        return words if self.offered else f"{words} and it is no longer offered"

    @property
    def way_out(self) -> str:
        """What to do in a terminal, with the commands: "drop it (embeddington ...)"."""
        add = f"embeddington releases add {self.release}"
        drop = f"embeddington releases drop {self.release}"
        if not self.offered:
            if self.only:  # it can't be dropped before another one is there
                return (
                    f"add another release first (embeddington releases add NAME), then drop "
                    f"{self.release}"
                )
            return f"drop it again ({drop})" if self.kind == "drop" else f"drop it ({drop})"
        if self.kind == "emptied":
            return f"download it again ({GET_IT_BACK})"
        if self.kind == "drop" and not self.only:
            return f"drop it again ({drop}) or add it again ({add})"
        return f"add it again ({add})"

    @property
    def note(self) -> str:
        """What is wrong and what to do about it, for a place that has named the release."""
        return f"{self.what}: {self.way_out}"

    @property
    def line(self) -> str:
        """The whole of it in one line, for the status, the doctor and the release list."""
        if self.kind != "emptied":
            return f"{self.release} is incomplete: {self.note}"
        gone = f"The data of {self.release} is gone from your stores"
        if self.offered:
            return lines([self])[0]
        return f"{gone} and it is no longer offered: {self.way_out}"


def lines(troubles) -> list[str]:
    """What the status and the doctor say about ``troubles``, with one line per thing to do.

    Args:
        troubles: What is wrong with each release.

    Returns:
        The lines: one for all the releases that one update brings back, then one for each other.
    """
    back = [t.release for t in troubles if t.kind == "emptied" and t.offered]
    first = [f"The data of {', '.join(back)} is gone from your stores. Run: {GET_IT_BACK}"]
    rest = [t.line for t in troubles if t.release not in back]
    return (first if back else []) + rest


@dataclass(frozen=True)
class Health:
    """What the release state and its folder say about the held releases.

    Attributes:
        held: The held releases, sorted.
        marked: ``(release, "add" or "drop")`` for each one whose add or drop stopped.
        not_offered: The held ones that the feed no longer offers, as the last update or
            release change saved it. Empty when that isn't known.
        change: ``"migrate"`` or ``"undo"`` when that didn't finish, ``"running"`` while a
            change is at work on what would else be unfinished, or None.
    """

    held: tuple[str, ...] = ()
    marked: tuple[tuple[str, str], ...] = ()
    not_offered: frozenset[str] = frozenset()
    change: str | None = None

    def troubles(self, emptied=()) -> tuple[Trouble, ...]:
        """Each held release that isn't whole, sorted by name.

        Args:
            emptied: The held releases whose data the stores say is gone. One whose add or drop
                stopped keeps that as its trouble: it says more about what to do.

        Returns:
            The troubles; none while a change is running or before an unfinished one is
            finished, when none of their fixes would be let in.
        """
        if self.change is not None:
            return ()
        kinds = {**dict.fromkeys(emptied, "emptied"), **dict(self.marked)}
        only = len(self.held) == 1
        return tuple(
            Trouble(name, kinds[name], offered=name not in self.not_offered, only=only)
            for name in sorted(kinds)
        )


def read(state_dir: Path, current) -> Health:
    """Read the health of the releases that ``current`` holds.

    Args:
        state_dir: The install's state directory.
        current: The loaded release state, or None when the install has none.

    Returns:
        The health. The install lock is looked at only when something is unfinished: looking
        takes it for an instant, and could turn away a change that starts just then.
    """
    held = tuple(sorted(current.held)) if current is not None else ()
    ops = ((name, _op(state_dir, name)) for name in held)
    marked = tuple((name, op) for name, op in ops if op is not None)
    change = None
    if state_mod.undo_unfinished(current):
        change = "undo"
    elif state_mod.migrate_unfinished(current):
        change = "migrate"
    if (marked or change) and _running(state_dir):
        change = "running"
    offered = _offered(state_dir)
    gone = frozenset(n for n in held if n not in offered) if offered else frozenset()
    return Health(held, marked, gone, change)


def _op(state_dir: Path, name: str) -> str | None:
    try:
        return state_mod.restoring_op(state_dir, name)
    except ManifestError:  # a name in a damaged state that no file can have
        return None


def _running(state_dir: Path) -> bool:
    try:
        return install_lock_taken(state_dir, here=True)
    except OSError:  # it can't be told: what is on the disk still stands
        return False


def _offered(state_dir: Path) -> set[str]:
    """The names in ``releases/offered.json``; empty when it is missing or can't be read."""
    try:
        saved = json.loads(
            (Path(state_dir) / "releases" / "offered.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return set()
    rows = saved if isinstance(saved, list) else []
    return {
        row["name"] for row in rows if isinstance(row, dict) and isinstance(row.get("name"), str)
    }
