"""The release paths of the import: updating held releases, and a fresh install's adds.

``installer.import_step.run_import`` routes here (issue 179): path 1, an install with a release
state, runs `_update_releases`; path 3, a fresh install, runs `_fresh_install`. Each returns
the release result document `run_import` returns. Routing, the single-release (legacy) path,
pruning and the env-file helpers stay in ``import_step``.
"""

import os

import installer.handover  # noqa: F401 - first: it ends an older version's update

# isort: split
from consumer.releases import state as release_state
from installer import declined, import_step, pending_adds, runner
from installer.engine import context
from installer.errors import SetupError


class _AddsWait(Exception):
    """The install can't take an add now: another change holds it, or a migrate is unfinished.

    Raised by `_add_chosen` part way, so it carries what the run did before.

    Attributes:
        card: The SetupError that says which of the two it is.
        outcomes: The outcomes of the releases tried before.
        warnings: The notes so far.
    """

    def __init__(self, card, outcomes, warnings):
        super().__init__(str(card))
        self.card, self.outcomes, self.warnings = card, outcomes, warnings


def _named_card(name, err, *, how):
    """A failed release's card, naming the release (R81): it is journaled and shown alone.

    ``how`` is what failed. ``"update"``: the update of it (some of its diffs may have gone in
    first). ``"refill"``: bringing its data back, which is gone from the stores, and
    ``"finish"``: adding it again, because its data is incomplete; the next run that a person
    starts tries again, so the cause's own fix stands. ``"install"``: its add, in
    a fresh install that added nothing, so the cause's own fix (running the install again)
    stands. ``"add"``: its add, in a run that went on without it, so the release's add command
    is what to run (R88): it is the command to run again when the cause says to (``rerun``),
    and the step after the cause's own fix otherwise. The cause's own fix command (a report
    first, ``embeddington bundle``) is kept when it has one.
    """
    if how != "add":
        words = {
            "update": f"The update of {name} failed",
            "refill": f"The data of {name} is gone from your stores, and getting it back failed",
            "finish": f"{name} is incomplete, and adding it again failed",
            "install": f"{name} wasn't added",
        }[how]
        return SetupError(
            err.code,
            f"{words}: {err.friendly}",
            err.fix,
            fix_command=err.fix_command,
            rerun=err.rerun,
            repair=err.repair,
        )
    command = f"embeddington releases add {name}"
    if err.rerun:
        fix = f"The command to run again is {command}. {err.fix}"
    else:
        fix = f"{err.fix} Then add it with: {command}"
    return SetupError(
        err.code,
        f"{name} wasn't added: {err.friendly}",
        fix,
        fix_command=err.fix_command or command,
        repair=err.repair,
    )


def _release_doc(state_dir, outcomes, proposals, warnings, *, work_dir, modes=None, adds=()):
    """The ``releases`` part of a release path's result (see `import_step.run_import`).

    A failed release in ``adds`` was being added, so its card says so (see `_named_card`), and
    one that was ``emptied`` or ``incomplete`` was being added again, unless its card says just
    that it is gone. Any other failed release was being updated. A release that is incomplete
    and that this run left so has a card too: it isn't whole, and searches it answers may lack
    something.
    """
    from consumer.releases.errors import ReleaseEmptied, StoreNotReady
    from installer.engine import release_cards, release_health

    try:
        current = release_state.load(state_dir)
    except Exception:  # noqa: BLE001 - the outcomes still say what happened
        current = None
    held = current.held if current is not None else {}
    rows = []
    for o in outcomes:
        last = (held[o.release].last_update or {}) if o.release in held else {}
        repeats = last.get("repeats") if o.outcome == "failed" else None
        card = release_cards.release_error(o.error, work_dir=work_dir) if o.error else None
        if card is not None and not isinstance(o.error, ReleaseEmptied):  # it names it itself
            how = "refill" if o.emptied else "finish" if o.incomplete else "update"
            card = _named_card(o.release, card, how="add" if o.release in adds else how)
        elif card is None and o.incomplete:
            card = release_cards.not_whole(
                [
                    release_health.Trouble(
                        o.release,
                        release_state.restoring_op(state_dir, o.release) or "add",
                        offered=o.outcome != "not-offered",
                        only=len(held) == 1,
                    )
                ]
            )
        rows.append(
            {
                "release": o.release,
                "outcome": o.outcome,
                "applied": o.applied,
                "incomplete": o.incomplete,
                "emptied": o.emptied,
                "not_ready": isinstance(o.error, StoreNotReady),
                "mode": (modes or {}).get(o.release)
                or (held[o.release].mode if o.release in held else None),
                "repeats": repeats if isinstance(repeats, int) and repeats > 1 else 1,
                "card": card,
            }
        )
    return {
        "outcomes": rows,
        "proposals": [{"kind": p.kind, "release": p.release, "why": p.why} for p in proposals],
        "warnings": [_warning_words(w) for w in warnings],
        "pruned": [],
    }


def _warning_words(warning):
    """A warning's sentence, with what the error said in brackets when it said anything."""
    detail = getattr(warning, "detail", "")
    return f"{warning} (It said: {detail})" if detail else str(warning)


def _release_result(doc):
    applied = sum(row["applied"] for row in doc["outcomes"])
    return {
        "mode": "releases",
        "applied": applied,
        "cursor": None,
        "baseline": None,
        "adopted_from": None,
        "releases": doc,
    }


def _engine_ops(wiring):
    """The ops of the adds and of the index steps; each add narrates them on its own."""
    from installer.engine import release_changes

    return release_changes.add_ops(
        wiring, run=runner.run, platform=context.this_platform(), env=os.environ
    )


def _update_releases(
    console, repo_root, state_dir, release_wiring_fn, now, refill, second_try=False
):
    """Path 1 (see `_update_held`), with one `waiting.Phases` for every add of the run.

    A pipe that closes during one add then stops the run before the next.
    """
    from installer.engine import release_changes

    with release_changes.add_phases(console) as phases:
        return _update_held(
            console, repo_root, state_dir, release_wiring_fn, now, phases, refill, second_try
        )


def _update_held(console, repo_root, state_dir, release_wiring_fn, now, phases, refill, second_try):
    """Path 1: update every held release; nothing here asks anything.

    With ``refill``, one whose data is gone from the stores, or incomplete because an add of it
    stopped, is downloaded again, and a line says so and how much that is. With
    ``second_try``, a release that fails as it just did isn't counted as one more run.

    Then the releases an interrupted fresh install still had to add (R84) are added as the
    fresh install would have, without a proposal: a release that fails stays on the record
    for the next run, and one the feed no longer offers is taken off it, and said. When
    the install can't take an add (another change took it once the update let go of it, or a
    migrate is unfinished), the ones left wait on the record for the next run, a note says
    why, and the update's own result still stands (NB4), with a row for each release added
    or tried before. Anything else that stops the adds is a failure: each one left is a
    failed release, with the card (#210).
    """
    from consumer.releases.add import add_release
    from consumer.releases.update import ReleaseOutcome, update_releases
    from installer.engine import display, release_cards, release_changes

    with release_cards.as_cards():
        wiring = release_wiring_fn()  # reads the release index: a failure is its feed card
    recorded = pending_adds.read(state_dir)
    ops = _engine_ops(wiring)

    def add(entry, **kwargs):
        size = entry.baseline_size_bytes
        if kwargs.get("readd"):
            phases.begin(estimate=release_changes.add_seconds(size))
            stopped = release_state.restoring_op(state_dir, entry.name) is not None
            why = (
                f"{entry.name} is incomplete: its last add didn't finish"
                if stopped
                else f"The data of {entry.name} is gone from your stores"
            )
            display.say(
                console,
                f"{why}. Downloading it again: {release_changes.download_words(size)}.",
            )
        else:
            phases.begin()  # the update named no estimate
        try:
            narrated = release_changes.narrated_add_ops(phases, ops)
            return add_release(entry, ops=narrated, **kwargs)
        finally:
            phases.now(None)  # the update goes on, with other work

    with release_cards.as_cards(wiring.work_dir):
        with console.status("[cyan]Updating each release this install holds...[/cyan]"):
            run = update_releases(
                index_loader=lambda: wiring.index,
                client_for=wiring.client_for,
                endpoints=wiring.endpoints,
                qdrant=wiring.qdrant,
                arango=wiring.arango,
                state_dir=state_dir,
                work_dir=wiring.work_dir,
                now=now,
                add=add,
                ops=ops,
                refill=refill,
                second_try=second_try,
            )
    outcomes, proposals, warnings = list(run.outcomes), list(run.proposals), list(run.warnings)
    adds, unproposed = [], []
    if recorded:
        try:
            adds, more, notes = _add_still_to_add(
                console, repo_root, state_dir, wiring, now, recorded, phases
            )
            unproposed = adds
        except _AddsWait as wait:
            # Still recorded (the record is rewritten after each add that lands), so the next
            # run adds them unasked: nothing to propose either.
            more, notes, card = wait.outcomes, wait.warnings, wait.card
            adds = [o.release for o in more]
            waiting = [n for n in pending_adds.read(state_dir) or recorded if n not in adds]
            unproposed = adds + waiting
            why = card.friendly.removesuffix(" Nothing was changed.")
            notes.append(_WAITING.format(names=", ".join(waiting), code=card.code, why=why))
        except SetupError as card:
            # A release the update just had a row for is held: its add did land.
            updated = {o.release for o in run.outcomes}
            adds = [n for n in pending_adds.read(state_dir) or recorded if n not in updated]
            unproposed = adds
            more, notes = [ReleaseOutcome(name, "failed", 0, card) for name in adds], []
        outcomes += more
        warnings = notes + warnings
        proposals = [
            p for p in proposals if not (p.kind == "release-add" and p.release in unproposed)
        ]
    doc = _release_doc(
        state_dir, outcomes, proposals, warnings, work_dir=wiring.work_dir, adds=adds
    )
    doc["still_to_add"] = recorded
    if any(row["mode"] for row in doc["outcomes"]):
        import_step.persist_legacy_releases(repo_root, True)
    return _release_result(doc)


def _add_still_to_add(console, repo_root, state_dir, wiring, now, recorded, phases):
    """Add the recorded releases an interrupted fresh install did not hold yet (R84).

    Returns:
        (the releases tried, their outcomes, the notes to put first).

    Raises:
        _AddsWait: The install can't take an add now.
        SetupError: The release state can't be read.
    """
    from installer.engine import release_cards

    index = wiring.index
    with release_cards.as_cards():
        current = release_state.load(state_dir)
        held = current.held if current is not None else {}
        partial = release_state.partial_releases_not_held(state_dir, current)
    offered = index.names()
    gone = [n for n in recorded if n not in offered and n not in held]
    notes = [_NO_LONGER_OFFERED.format(name=n) for n in gone]
    chosen = [n for n in recorded if n in offered and n not in held]
    if not chosen:
        _record_still_to_add(state_dir, [], notes)
        return [], [], notes
    partial = [n for n in partial if n in offered]
    try:
        order, outcomes, warnings, _modes = _add_chosen(
            console, repo_root, state_dir, wiring, now, chosen, partial, phases
        )
    except _AddsWait as wait:
        wait.warnings[:0] = notes
        raise
    return order, outcomes, notes + warnings


_NO_LONGER_OFFERED = (
    "{name} was chosen when this install was set up, but the feed no longer offers it, so it "
    "wasn't added."
)
_WAITING = (
    "The releases still to add ({names}) weren't added this run; the next run adds them "
    "({code}: {why})"
)
_UNRECORDED = (
    "The releases still to add couldn't be recorded ({error}); if this run stops part way, the "
    "next one won't know them."
)


def _record_still_to_add(state_dir, names, warnings):
    """Record the releases still to add (R84); a failure is a note, never a failed run."""
    try:
        pending_adds.write(state_dir, names)
    except OSError as exc:
        note = _UNRECORDED.format(error=type(exc).__name__)
        if note not in warnings:
            warnings.append(note)


_HALF_ADDED = (
    "{name} was half added by an earlier run; finished it first; drop it with "
    "`embeddington releases drop {name}` if you don't want it."
)


def _fresh_install(console, repo_root, state_dir, release_wiring_fn, now, releases, choose):
    """Path 3: add the chosen releases to empty stores, the current one following.

    The choice is ``releases`` when given; otherwise the one an interrupted earlier run
    recorded (R84); otherwise the picker's (or every offered release).
    """
    from installer.engine import release_cards, release_changes

    with release_cards.as_cards():
        wiring = release_wiring_fn()  # reads the release index
        index = wiring.index
        names = release_changes.choose(releases, index) if releases is not None else None
        partial = release_state.partial_releases_not_held(state_dir, None)
        partial = [n for n in partial if n in index.names()]
    resumed = None
    if names is None:  # an earlier run's choice stands (R84): nobody is asked again
        names = resumed = [n for n in pending_adds.read(state_dir) if n in index.names()] or None
    if names is None:  # the picker asks a person: what it raises is theirs, not a card
        names = list(choose(index)) if choose is not None else index.names()
    names = names or index.names()
    if resumed is None:
        _remember_choice(state_dir, names, index)
    try:
        with release_changes.add_phases(console) as phases:
            order, outcomes, warnings, modes = _add_chosen(
                console, repo_root, state_dir, wiring, now, names, partial, phases
            )
    except _AddsWait as wait:
        raise wait.card from wait.__cause__
    if not modes:
        # Nothing was added: the first release's card stops the run, and carries every other
        # release's card for the caller to show and journal (R83).
        named = [
            _named_card(
                o.release,
                release_cards.release_error(o.error, work_dir=wiring.work_dir),
                how="install",
            )
            for o in outcomes
        ]
        named[0].other_cards = named[1:]
        raise named[0] from outcomes[0].error
    left_out = [
        n
        for n in index.names()
        if n not in order and declined.stands(state_dir, "release-add", {"release": n})
    ]
    if left_out:
        warnings.append(_LEFT_OUT.format(names=", ".join(left_out)))
    doc = _release_doc(
        state_dir, outcomes, [], warnings, work_dir=wiring.work_dir, modes=modes, adds=order
    )
    doc["chosen"] = order
    return _release_result(doc)


_LEFT_OUT = (
    "Left out: {names}, as chosen. Updates won't offer what you left out; to add one: "
    "embeddington releases add NAME."
)


def _remember_choice(state_dir, chosen, index):
    """Keep which releases were left out, so that no update offers them again (#246).

    Only someone who picked can leave one out: an install nobody was asked about takes every
    release. A release the index starts to offer later was never turned down.
    """
    kind = "release-add"
    declined.said_yes(state_dir, kind, *({"release": n} for n in chosen))
    left_out = [n for n in index.names() if n not in chosen]
    declined.said_no(state_dir, kind, *({"release": n} for n in left_out))


def _add_chosen(console, repo_root, state_dir, wiring, now, chosen, partial, phases):
    """Add ``chosen``, as a fresh install does, recording what is still to add as it goes.

    A release an earlier add left part of (``partial``) goes first, chosen or not (R85):
    until it is finished, no other release may be added beside its data, and a note says
    why it was added. The names still to add are recorded before the first add and after
    each one (R84), so an interrupted run's choice survives it. Each add that lands records
    the KG schema and that releases are held, where the next run and the MCP read them.

    Returns:
        (the order tried, the outcomes, the warnings, each added release's mode).

    Raises:
        _AddsWait: Another change holds the install, or a migrate is unfinished.
    """
    from consumer.releases import errors as rel
    from consumer.releases.add import add_release
    from consumer.releases.update import FOLLOW_CURRENT, ReleaseOutcome
    from installer.engine import display, release_cards, release_changes

    index = wiring.index
    unchosen = [n for n in partial if n not in chosen]
    order = partial + [n for n in chosen if n not in partial]
    ops = _engine_ops(wiring)
    outcomes, warnings, modes = [], [], {}
    _record_still_to_add(state_dir, order, warnings)
    for name in order:
        entry = index.get(name)
        mode = FOLLOW_CURRENT if name == index.current else release_changes.PINNED
        phases.begin(estimate=release_changes.add_seconds(entry.baseline_size_bytes))
        display.say(
            console,
            f"Adding {entry.label} ({name}): "
            f"{release_changes.download_words(entry.baseline_size_bytes)}.",
        )
        try:
            result = add_release(
                entry,
                client=wiring.client_for(entry),
                endpoints=wiring.endpoints,
                qdrant=wiring.qdrant,
                arango=wiring.arango,
                state_dir=state_dir,
                work_dir=wiring.work_dir,
                mode=mode,
                now=now,
                index=index,
                ops=release_changes.narrated_add_ops(phases, ops),
            )
        except (rel.InstallBusy, rel.MigrateUnfinished) as exc:  # the whole install waits
            raise _AddsWait(release_cards.release_error(exc), outcomes, warnings) from exc
        except Exception as exc:  # noqa: BLE001 - one release failing stops only that one
            outcomes.append(ReleaseOutcome(name, "failed", 0, exc))
            continue
        finally:
            phases.now(None)  # what follows is records, not the add
        modes[name] = mode
        outcomes.append(ReleaseOutcome(name, "added", result.diffs_applied))
        warnings.extend(w for w in result.warnings if w not in warnings)
        _record_still_to_add(state_dir, [n for n in order if n not in modes], warnings)
        import_step._persist_kg_schema(repo_root, wiring.endpoints.kg_schema)
        import_step.persist_legacy_releases(repo_root, True)
    # Nothing is added beside an unfinished release, so one named here was finished.
    warnings[:0] = [_HALF_ADDED.format(name=n) for n in unchosen if n in modes]
    return order, outcomes, warnings, modes
