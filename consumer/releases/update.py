"""Update every release an install holds, each on its own chain, without asking anything.

This is what the nightly update runs, unattended, so it never surprises the user: nothing is
dropped, and nothing is downloaded in bulk except the current release an install that follows
it has opted into. A run a person asked for (``refill``) also downloads a release again whose
data is gone from the stores, or incomplete because an add of it stopped. The whole run holds
the install lock.

Each held release is handled on its own, in index order and then the ones the index no longer
lists, and a failure stops only that release:

- the index no longer lists it: ``not-offered``; its data is kept and nothing is proposed.
  This is checked first: with no index entry there is nothing to fetch or re-add. If its
  restoring marker is there too, the outcome and ``last_update`` say its data is incomplete;
- its restoring marker is there (an add or re-add of it stopped before its baseline was
  recorded, or a drop of it stopped part way): ``needs-readd``, marked incomplete, and a
  ``release-readd`` proposal; nothing is fetched or applied, so no diff is walked onto
  half-merged or half-removed data. With ``refill``, one with an add's marker is added again
  instead (``refilled``), whatever is left of it, once both stores answer. A drop's marker stays
  a question: somebody wanted the release gone;
- a store holds nothing of it (``stores.emptied``), whatever its cursor says: with ``refill`` it
  is added again in its mode (``refilled``). Without, it is ``failed`` with a `ReleaseEmptied`
  and a ``release-readd`` proposal, and nothing of it is fetched. One the index no longer lists
  can't be filled: ``failed`` in either run, in place of ``not-offered``. A store that can't
  tell makes no release emptied: the release is handled as if it were whole, except that no
  diff is applied to it, because a few records on top of nothing would hide that it is empty;
- its feed's plan is ``up_to_date``: ``up-to-date``; ``diffs``: they are applied with
  ``apply_chain``, which saves the release's cursor after each (``updated``);
- the plan is ``baseline`` (a refreshed baseline, or a cursor the retained chain no longer
  reaches): ``needs-readd`` and a ``release-readd`` proposal; nothing is applied;
- the fetch, the plan or a diff fails: ``failed``, with the error.

Then follow-current: when the index's current release is not held and the install holds a
``follow-current`` release, the current release is added as ``follow-current``. Only once the
current release is complete (held, no restoring marker, and ``added``, ``updated`` or
``up-to-date`` in this run) is every other ``follow-current`` release the index still offers
proposed for drop. A ``pinned`` release and the named default never are. A release with both a
drop and a re-add proposal gets the drop first: they are its two choices. Every offered release
the install neither holds nor tried to add this run is proposed for add, so a new release is
never silent. When an add of such a release did not finish (its restoring marker is an add's),
its proposal says part of its data may be in the stores and that adding it clears that first. A
drop's marker on it gets the usual proposal: a drop leaves the state without the release only
once the release is gone from both stores, so nothing of it is left (R67).

Each held release's ``last_update`` is recorded as soon as it is handled, and the search
defaults are published once at the end. A named default is never touched. Proposals are
returned, not queued: the caller queues them.

The indexes: when the install holds a release, the ``release`` and ``filename`` payload
indexes are ensured once, before any release is handled, and the ``chunk_text`` lexical lane is
filled once at the end of every run. The fill touches only points that still lack the field,
so a run that changed nothing costs one empty scroll page, and a fill an earlier run left
unfinished is finished by the next run whatever it changes. Both only affect performance: a
store failure in either (a ``LexicalIndexError``) is a warning on the run
(``UpdateRun.warnings``), and every release's diffs, records and proposals carry on. The same
holds inside the add of a new current release: its index warnings join the run's, and the
release is ``added``, so the older ones are still proposed for drop (R68).
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from consumer.fetcher import discard
from consumer.releases import add as add_mod
from consumer.releases import state as state_mod
from consumer.releases import stores
from consumer.releases.add import AddOps, AddResult, add_release
from consumer.releases.chain import apply_chain
from consumer.releases.errors import (
    ReleaseEmptied,
    ReleaseStateError,
    StoreNotReady,
    error_text,
)
from consumer.releases.index import ReleaseEntry, ReleaseIndex, fetch_feed_manifest, human_size
from consumer.releases.lock import install_lock
from consumer.releases.stores import StoreEndpoints
from embeddington.apply.cursor import UpdatePlan, plan_release_update

FOLLOW_CURRENT = "follow-current"
# A current release that is whole.
_COMPLETE = frozenset({"added", "refilled", "updated", "up-to-date"})
_ALSO_DROP = " It is no longer the current release, so dropping it is the other choice."


@dataclass(frozen=True)
class ReleaseOutcome:
    """What an update did to one release.

    Attributes:
        release: The release.
        outcome: ``"up-to-date"``, ``"updated"``, ``"added"``, ``"refilled"`` (its data was
            gone from the stores, or incomplete, and was downloaded again), ``"failed"``,
            ``"needs-readd"`` or ``"not-offered"``.
        applied: How many diffs were applied to it in this run (before a failure, for
            ``"failed"``).
        error: What failed, for ``"failed"``; None otherwise. Usually an ``EmbeddingtonError``;
            a download that is not there is the fetcher's ``FileNotFoundError``, and a network
            or store failure keeps its own type, so the caller can tell them apart.
        incomplete: The release's restoring marker is there: an add or re-add of it stopped
            before its baseline was recorded, or a drop of it stopped part way, so its data is
            incomplete (``state.restoring_op`` says which). Set with ``"needs-readd"``, with
            ``"not-offered"``, where no re-add can be proposed, and with ``"failed"`` when adding
            it again failed: ``error`` says why.
        emptied: Its data is gone from the stores, it has no marker, and this run didn't bring it
            back. Set only with ``"failed"``: ``error`` is a `ReleaseEmptied`, or why filling it
            failed.
    """

    release: str
    outcome: str
    applied: int = 0
    error: Exception | None = None
    incomplete: bool = False
    emptied: bool = False


@dataclass(frozen=True)
class Proposal:
    """A change the update suggests and never makes itself.

    Attributes:
        kind: ``"release-add"``, ``"release-drop"`` or ``"release-readd"``.
        release: The release it is about.
        why: One sentence for the user.
    """

    kind: str
    release: str
    why: str


class UpdateRun(tuple[list[ReleaseOutcome], list[Proposal]]):
    """What ``update_releases`` returns: the pair ``(outcomes, proposals)``, plus ``warnings``.

    It is that pair, so ``outcomes, proposals = update_releases(...)`` reads it as before; the
    run's warnings ride beside it.

    Attributes:
        outcomes: What the run did to each release (also ``run[0]``).
        proposals: The changes it suggests (also ``run[1]``).
        warnings: One plain sentence for each step of the run that failed without stopping
            it: the payload indexes or the lexical fill, which only affect performance, the
            ones of an add this run started included (R68). Empty when every step went
            through. They belong to the run, not to any one release.
    """

    warnings: list[str]

    def __new__(
        cls,
        outcomes: list[ReleaseOutcome],
        proposals: list[Proposal],
        warnings: list[str] | None = None,
    ) -> UpdateRun:
        """Build the pair and attach ``warnings`` (none when None)."""
        run = super().__new__(cls, (outcomes, proposals))
        run.warnings = list(warnings or [])
        return run

    def __getnewargs__(self) -> tuple[list[ReleaseOutcome], list[Proposal], list[str]]:  # type: ignore[override]
        """What ``copy`` and ``pickle`` rebuild the run from: the pair and its warnings."""
        return (self[0], self[1], self.warnings)

    def __repr__(self) -> str:
        return f"UpdateRun(outcomes={self[0]!r}, proposals={self[1]!r}, warnings={self.warnings!r})"

    def __eq__(self, other: object) -> bool:
        """Two runs are equal when their pairs and warnings are; against a plain pair, the pair."""
        if isinstance(other, UpdateRun):
            return tuple.__eq__(self, other) and self.warnings == other.warnings
        return tuple.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        equal = self.__eq__(other)
        return equal if equal is NotImplemented else not equal

    __hash__ = None  # type: ignore[assignment]  # its lists are not hashable either

    @property
    def outcomes(self) -> list[ReleaseOutcome]:
        """What the run did to each release."""
        return self[0]

    @property
    def proposals(self) -> list[Proposal]:
        """The changes the run suggests."""
        return self[1]


def update_releases(
    *,
    index_loader: Callable[[], ReleaseIndex],
    client_for: Callable[[ReleaseEntry], Any],
    endpoints: StoreEndpoints,
    qdrant,
    arango,
    state_dir: Path,
    work_dir: Path,
    now: Callable[[], str],
    add: Callable[..., AddResult] = add_release,
    ops: AddOps | None = None,
    refill: bool = False,
    second_try: bool = False,
) -> UpdateRun:
    """Update every held release, follow the current one where asked, and propose the rest.

    The install lock is held for the whole run; the nested add takes it again re-entrantly.

    Args:
        index_loader: Returns the published release index.
        client_for: Returns a release's ``ReleaseClient`` (``feed_client``) for an index entry.
        endpoints: The live stores and the KG schema, passed on to ``add``.
        qdrant: The live Qdrant writer.
        arango: The live Arango writer.
        state_dir: The install's state directory.
        work_dir: Scratch space for downloads; each release's are removed once it is handled.
        now: Returns the current time as an ISO string.
        add: Adds a release (``add_release``'s signature); replaced in tests.
        ops: The index ops (``ensure_payload_indexes``, ``ensure_lexical_index``); None wires
            the real ones to ``endpoints``. The nested add gets its own from ``add``.
        refill: Download a held release again whose data is gone from the stores, or incomplete
            because an add of it didn't finish. Only for a run a person asked for: it can be
            gigabytes.
        second_try: This run already tried once and recorded how that went, so a release that
            fails the same way again hasn't failed in one more run.

    Returns:
        An ``UpdateRun``: the pair ``(outcomes, proposals)``, with the run's ``warnings``.
        Outcomes are in the order the releases were handled: the held ones in index order,
        then the held ones the index no longer lists (by name), then the current release if
        this run added it. Proposals follow the same order of releases: for each, its
        ``release-drop`` and then its ``release-readd``; then the ``release-add`` ones in index
        order. ``warnings`` has one sentence per index step that failed (the payload indexes,
        the lexical fill), the started add's included; a release whose add only had an index
        step fail is ``"added"``. With no release state and empty stores, all three are empty
        and nothing is written.

    Raises:
        InstallBusy: Another change is running on this install; nothing was read or written.
        MigrateUnfinished: An earlier migrate of this install did not finish (or, as
            ``UndoUnfinished``, an earlier undo); nothing beyond the state was read, and
            nothing was written.
        LegacyInstall: There is no release state and the stores hold data from the
            single-release feed. Nothing was written.
        UnfinishedAdd: There is no release state and the stores hold the data of an add that
            did not finish. Nothing was written.
        ReleaseStateError: The release state is unreadable or invalid (a ``ManifestError``).
        Exception: Whatever ``index_loader`` raises; nothing was written. A failure inside one
            release is never raised: it is that release's ``failed`` outcome; nor is an index
            step's ``LexicalIndexError``: it is one of the run's ``warnings``.
    """
    with install_lock(state_dir):
        return _update_locked(
            index_loader=index_loader,
            client_for=client_for,
            endpoints=endpoints,
            qdrant=qdrant,
            arango=arango,
            state_dir=state_dir,
            work_dir=work_dir,
            now=now,
            add=add,
            ops=ops if ops is not None else AddOps.real(endpoints),
            refill=refill,
            second_try=second_try,
        )


def _update_locked(
    *,
    index_loader,
    client_for,
    endpoints,
    qdrant,
    arango,
    state_dir,
    work_dir,
    now,
    add,
    ops,
    refill,
    second_try,
) -> UpdateRun:
    """``update_releases``' run, with the install lock held."""
    start = state_mod.load(state_dir)
    state_mod.refuse_unfinished(start)
    if start is None:
        # The add's own step-1 check, with no release being added: only empty stores pass.
        add_mod.refuse_foreign_data(qdrant, arango, None, state_dir)
        return UpdateRun([], [])
    index = index_loader()  # without the index there are no feeds: a failure here propagates
    warnings: list[str] = []
    if start.held:
        # Heals an add whose index step failed (R54). It only affects performance, so a
        # failure is a warning and every release is still handled (R62).
        add_mod.run_index_step(ops.ensure_payload_indexes, add_mod.PAYLOAD_INDEX_WARNING, warnings)

    outcomes: list[ReleaseOutcome] = []
    readds: dict[str, Proposal] = {}
    handled = _held_order(start, index)
    notes: list[str] = []  # the warnings of the releases filled again

    def fill(entry: ReleaseEntry, mode: str) -> AddResult:
        result = add(
            entry,
            client=client_for(entry),
            endpoints=endpoints,
            qdrant=qdrant,
            arango=arango,
            state_dir=state_dir,
            work_dir=work_dir,
            mode=mode,
            now=now,
            index=index,
            readd=True,  # what ``drop.readd_release`` passes
        )
        notes.extend(w for w in result.warnings if w not in notes)
        return result

    for name in handled:
        outcome, proposal = _update_one(
            name,
            index.get(name),
            start.held[name].cursor,
            fill=functools.partial(fill, mode=start.held[name].mode) if refill else None,
            client_for=client_for,
            qdrant=qdrant,
            arango=arango,
            state_dir=state_dir,
            work_dir=work_dir,
        )
        _record(state_dir, outcome, now, second_try)
        outcomes.append(outcome)
        if proposal is not None:
            readds[name] = proposal
    if warnings and any(o.outcome == "refilled" for o in outcomes):
        # The step above had no collection to index when all of it was gone. Now there is one.
        warnings.clear()
        add_mod.run_index_step(ops.ensure_payload_indexes, add_mod.PAYLOAD_INDEX_WARNING, warnings)
    warnings.extend(w for w in notes if w not in warnings)

    tried = None
    current = index.get(index.current)  # parse_index guarantees it is listed
    if (
        current is not None
        and current.name not in start.held
        and any(held.mode == FOLLOW_CURRENT for held in start.held.values())
    ):
        tried = _add_current(
            current,
            add=add,
            client_for=client_for,
            endpoints=endpoints,
            qdrant=qdrant,
            arango=arango,
            state_dir=state_dir,
            work_dir=work_dir,
            now=now,
            index=index,
            warnings=warnings,
        )
        _record(state_dir, tried, now, second_try)
        outcomes.append(tried)

    final = state_mod.load(state_dir)
    if final is None:  # the state was there at the start and only this run writes it
        raise ReleaseStateError("the release state disappeared during the update")
    for outcome in outcomes:
        if isinstance(outcome.error, ReleaseEmptied):  # as it is now, with the new current one
            outcome.error.only = len(final.held) == 1
    drops: dict[str, Proposal] = {}
    if _current_is_complete(index.current, outcomes, final, state_dir):
        named_default = None if final.default_release == "current" else final.default_release
        for entry in index.releases:
            held = final.held.get(entry.name)
            if (
                held
                and held.mode == FOLLOW_CURRENT
                and entry.name != index.current
                and entry.name != named_default
            ):
                drops[entry.name] = Proposal(
                    "release-drop", entry.name, f"{entry.label} is no longer the current release"
                )
    proposals: list[Proposal] = []
    for name in handled:  # drops are only for offered, held releases, so all are here
        if name in drops:
            proposals.append(drops[name])
        if name in readds:
            readd = readds[name]
            if name in drops:  # keeping it and dropping it are its two choices
                readd = Proposal(readd.kind, readd.release, readd.why + _ALSO_DROP)
            proposals.append(readd)
    partial = set(state_mod.partial_releases_not_held(state_dir, final))
    for entry in index.releases:
        if entry.name not in final.held and (tried is None or entry.name != tried.release):
            proposals.append(_add_proposal(entry, partial=entry.name in partial))

    if final.held:
        state_mod.publish_search_defaults(state_dir, final, index)
        # Every run: it touches only points still lacking chunk_text, so a complete fill costs
        # one empty scroll page, and one an earlier run left unfinished is finished (R61).
        add_mod.run_index_step(ops.ensure_lexical_index, add_mod.LEXICAL_INDEX_WARNING, warnings)
    return UpdateRun(outcomes, proposals, warnings)


def _add_proposal(entry: ReleaseEntry, *, partial: bool) -> Proposal:
    """Propose adding an offered release the install does not hold.

    Args:
        entry: The release, from the index.
        partial: An add of it left its restoring marker (``partial_releases_not_held``): part
            of its data may be in the stores, and the add removes that first. "May": an add
            stopped during its download has a marker and stored nothing.

    Returns:
        The ``release-add`` proposal.
    """
    size = human_size(entry.baseline_size_bytes)
    head = f"{entry.label} ({entry.status}) is available and this install doesn't hold it"
    if partial:
        head += (
            ", but a change to it that did not finish may have left some of its data in the "
            "stores; adding it clears that first"
        )
    return Proposal("release-add", entry.name, f"{head}: about {size} to download.")


def _current_is_complete(
    current: str, outcomes: list[ReleaseOutcome], final: state_mod.ReleaseState, state_dir: Path
) -> bool:
    """Whether the current release is whole tonight, so an older one may be offered for drop.

    It must be held, have no restoring marker, and have been added, updated or found up to date
    in this run: a failed diff or a needed re-add waits for a later run.
    """
    outcome = next((o.outcome for o in outcomes if o.release == current), None)
    return (
        current in final.held
        and not state_mod.restoring_path(state_dir, current).exists()
        and outcome in _COMPLETE
    )


def _held_order(state: state_mod.ReleaseState, index: ReleaseIndex) -> list[str]:
    """The held releases in index order, then the ones the index no longer lists, by name."""
    listed = [name for name in index.names() if name in state.held]
    return listed + sorted(name for name in state.held if index.get(name) is None)


def _update_one(
    name: str,
    entry: ReleaseEntry | None,
    cursor: str | None,
    *,
    fill: Callable[[ReleaseEntry], AddResult] | None,
    client_for,
    qdrant,
    arango,
    state_dir: Path,
    work_dir: Path,
) -> tuple[ReleaseOutcome, Proposal | None]:
    """Handle one held release. Never raises: a failure is the release's ``failed`` outcome.

    Not-offered is checked before the marker: with no index entry there is no label, no feed and
    no re-add to propose, only data to keep and report. A marker goes before what the stores
    hold: an add or a drop that stopped can leave nothing of the release, or a part of it.
    """
    op = state_mod.restoring_op(state_dir, name)
    unfinished = op is not None
    again = op == "add" and entry is not None and fill is not None
    gone, unknown = _is_emptied(qdrant, arango, name) if again or not unfinished else (False, None)
    if again and unknown is not None:  # a store that can't answer can't take the download
        return ReleaseOutcome(name, "failed", 0, StoreNotReady(unknown), incomplete=True), None
    if again or gone:
        if entry is None or fill is None:
            missing = ReleaseEmptied(name, offered=entry is not None)
            return ReleaseOutcome(name, "failed", 0, missing, emptied=True), (
                _readd(entry, f"The data of {entry.label} is gone from the stores")
                if entry is not None
                else None
            )
        try:
            return ReleaseOutcome(name, "refilled", fill(entry).diffs_applied), None
        except Exception as err:  # each release fails on its own
            # The add can fail after the data is back, in one of the updates that follow it.
            left = state_mod.restoring_path(state_dir, name).exists()
            still = not left and _is_emptied(qdrant, arango, name) != (False, None)
            return ReleaseOutcome(name, "failed", 0, err, incomplete=left, emptied=still), None
    if entry is None:
        return ReleaseOutcome(name, "not-offered", incomplete=unfinished), None
    if unfinished:
        return ReleaseOutcome(name, "needs-readd", incomplete=True), _readd(
            entry, f"{entry.label}'s last {op} did not finish"
        )
    scratch = Path(work_dir) / f"update-{name}"
    plan: UpdatePlan | None = None
    try:
        client = client_for(entry)
        plan = plan_release_update(cursor, fetch_feed_manifest(client, entry))
        if plan.mode == "baseline":
            return ReleaseOutcome(name, "needs-readd"), _readd(
                entry,
                f"{entry.label} has a new baseline that this install's updates cannot reach",
            )
        if plan.mode == "up_to_date":
            return ReleaseOutcome(name, "up-to-date"), None
        if unknown is not None:
            raise StoreNotReady(unknown)
        applied = apply_chain(
            name,
            plan.diffs,
            client=client,
            qdrant=qdrant,
            arango=arango,
            state_dir=state_dir,
            work_dir=scratch,
        )
        return ReleaseOutcome(name, "updated", applied), None
    except Exception as err:  # each release fails on its own
        return ReleaseOutcome(name, "failed", _applied_before(state_dir, name, plan), err), None
    finally:
        discard(scratch)


def _is_emptied(qdrant, arango, name: str) -> tuple[bool, Exception | None]:
    """Whether a release is gone from the stores, and what went wrong when they can't tell."""
    try:
        return stores.emptied(qdrant, arango, name), None
    except Exception as err:  # still starting, down, or it refuses the login: not known
        return False, err


def _readd(entry: ReleaseEntry, reason: str) -> Proposal:
    return Proposal(
        "release-readd",
        entry.name,
        f"{reason}: adding it again replaces its data, about "
        f"{human_size(entry.baseline_size_bytes)} to download.",
    )


def _applied_before(state_dir: Path, name: str, plan: UpdatePlan | None) -> int:
    """How many of the plan's diffs were applied before a failure, read from the saved cursor."""
    if plan is None or plan.mode != "diffs":
        return 0
    latest = state_mod.load(state_dir)
    held = latest.held.get(name) if latest else None
    cursor = held.cursor if held else None
    return next((i + 1 for i, d in enumerate(plan.diffs) if d["head_sha"] == cursor), 0)


def _add_current(
    entry: ReleaseEntry,
    *,
    add,
    client_for,
    endpoints,
    qdrant,
    arango,
    state_dir: Path,
    work_dir: Path,
    now,
    index: ReleaseIndex,
    warnings: list[str],
) -> ReleaseOutcome:
    """Add the index's current release as ``follow-current``. Never raises.

    An add whose index step failed after it recorded the release returns normally: the release
    is ``"added"`` (whole and published), and the add's warnings go onto the run's ``warnings``
    (R68). Any error the add raises makes it ``"failed"``.
    """
    try:
        result = add(
            entry,
            client=client_for(entry),
            endpoints=endpoints,
            qdrant=qdrant,
            arango=arango,
            state_dir=state_dir,
            work_dir=work_dir,
            mode=FOLLOW_CURRENT,
            now=now,
            index=index,
        )
    except Exception as err:  # a failed add fails that release only
        return ReleaseOutcome(entry.name, "failed", 0, err)
    warnings.extend(w for w in result.warnings if w not in warnings)
    return ReleaseOutcome(entry.name, "added", result.diffs_applied)


def _record(
    state_dir: Path, outcome: ReleaseOutcome, now: Callable[[], str], second_try: bool = False
) -> None:
    """Save ``outcome`` as its release's ``last_update``, if the state holds the release.

    A failure adds ``error_code`` (the exception's class name), ``error_module`` (the module
    the class comes from, unless it is a builtin, whose name alone says which class it is: a
    store client's ``ConnectionError`` is not the standard one) and ``message`` (its text, one
    short line with any URL credentials hidden: ``errors.error_text``). When the release's
    previous ``last_update`` failed the same way (same class, module and message), it adds
    ``repeats``: how many runs in a row have now failed so (2 on the second). A run's
    ``second_try`` leaves that count as its first try had it. Incomplete data adds
    ``incomplete: true`` and, unless a failure has said why, a ``message`` saying so.
    """
    latest = state_mod.load(state_dir)
    if latest is None or outcome.release not in latest.held:
        return  # an add that failed before it recorded the release
    record: dict[str, Any] = {"at": now(), "outcome": outcome.outcome, "applied": outcome.applied}
    if outcome.error is not None:
        cls = type(outcome.error)
        record["error_code"] = cls.__name__
        if cls.__module__ != "builtins":
            record["error_module"] = cls.__module__
        record["message"] = error_text(outcome.error)
        previous = latest.held[outcome.release].last_update or {}
        if _same_failure(previous, record):
            runs = _repeats(previous) + (0 if second_try else 1)
            if runs > 1:
                record["repeats"] = runs
    if outcome.incomplete:
        record["incomplete"] = True
        if outcome.error is None:
            record["message"] = _incomplete_message(
                outcome, state_mod.restoring_op(state_dir, outcome.release)
            )
    latest.held[outcome.release].last_update = record
    state_mod.save(state_dir, latest)


_FAILURE_KEYS = ("error_code", "error_module", "message")


def _same_failure(previous: dict, record: dict) -> bool:
    """Whether ``previous`` (a release's last ``last_update``) failed as ``record`` does (R34)."""
    return previous.get("outcome") == "failed" and all(
        previous.get(key) == record.get(key) for key in _FAILURE_KEYS
    )


def _repeats(record: dict) -> int:
    """How many runs in a row a failed ``last_update`` stands for (1 when it says nothing)."""
    count = record.get("repeats")
    return count if isinstance(count, int) and not isinstance(count, bool) and count > 1 else 1


def _incomplete_message(outcome: ReleaseOutcome, op: str | None) -> str:
    """Say why a release's data is incomplete, and what finishes it.

    Args:
        outcome: The release's outcome, with ``incomplete`` set.
        op: What left its restoring marker (``state.restoring_op``): ``"drop"``, or an add.

    Returns:
        One sentence for ``last_update["message"]``.
    """
    name, retired = outcome.release, outcome.outcome == "not-offered"
    if op == "drop":
        if retired:
            return (
                f"the last drop of {name} did not finish and this release is no longer offered; "
                "its data is incomplete until it is dropped again"
            )
        return (
            f"the last drop of {name} did not finish; its data is incomplete until it is "
            "dropped or added again"
        )
    if retired:
        return (
            f"the last add or re-add of {name} did not finish and this release is no longer "
            "offered; its data is incomplete"
        )
    return (
        f"the last add or re-add of {name} did not finish; its data is incomplete until it is "
        "added again"
    )
