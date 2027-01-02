"""The Pending queue: preview-first changes waiting for a person, under ``<state>/pending/``.

Anyone may propose a change: Claude Code, an unattended run, the app. Only a person at a
terminal approves one. Each proposal is one JSON file, ``<id>.json``, mode 0600, written
atomically. Resolved proposals stay on disk with their outcome, so ``pending --all`` reads
as a history.

The terminal check is a guardrail against accidents, not a security boundary: it only
asks whether stdin and stdout are terminals. A pending file can be edited by hand, so
nothing read from one reaches the terminal without `installer.engine.display`, and the
approval screen shows the preview rebuilt from the machine, never the stored one.
"""

import contextlib
import dataclasses
import json
import re
import secrets
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path

import installer.handover  # noqa: F401 - first: it ends an older version's update

# isort: split
from installer import background, declined, path_shim, runlog, ui
from installer.engine import (
    appliers,  # noqa: F401 - importing it registers the built-ins
    cards,
    display,
    edits_change,  # noqa: F401 - importing it registers its kind
    reading,
    release_changes,  # noqa: F401 - importing it registers the release kinds
)
from installer.engine.changes import KIND_PATTERN, REGISTRY, Preview, fingerprint
from installer.engine.files import write_private
from installer.engine.levels import actor
from installer.errors import NotAsShown, SetupError

PENDING_DIR = "pending"
ALREADY_DONE = "already done"
REFUSAL = "A person needs to approve this. Run `{command}` in your own terminal."
MOVED = "Things changed since this was proposed. Here is the change as it stands now:"
WHY_LIMIT = 200
# What `pending --json` and the other verbs show of a proposal (the fingerprint is internal).
PUBLIC_KEYS = ("id", "kind", "params", "proposed_by", "proposed_at", "why", "preview", "status")
# "<kind>-<6 hex>": anything else is not an id we made, and never becomes a path.
_ID = re.compile(KIND_PATTERN + r"-[0-9a-f]{6}")
# Fields that must be strings, and those that may also be null, in a stored proposal.
_TEXT_FIELDS = ("id", "kind", "proposed_by", "proposed_at", "why", "fingerprint", "status")
_OPTIONAL_TEXT_FIELDS = ("resolved_at", "result")


class NeedsPerson(Exception):
    """Approval was asked for where no person can answer (no terminal).

    Attributes:
        id: The proposal's id; the message tells a person how to approve it.
    """

    def __init__(self, id, env=None):
        self.id = id
        # The id comes from the command line: shown cleaned, so it can't replay a control
        # sequence or break the one refusal line.
        command = path_shim.approve_command(display.clean(id), env)
        super().__init__(REFUSAL.format(command=command))


@dataclass
class Proposal:
    """One proposed change and what became of it.

    Attributes:
        id: ``<kind>-<6 hex digits>``.
        kind: The change's kind in `REGISTRY`.
        params: The change's parameters.
        proposed_by: Who proposed it ("Claude Code", "you", "an unattended run").
        proposed_at: ISO-8601 UTC time of the proposal.
        why: The proposer's reason, possibly empty.
        preview: The `Preview` as a dict: as proposed, or as approved once applied.
        fingerprint: `fingerprint` of that preview.
        status: "pending", "applied", "rejected", "failed" or "withdrawn" (another change
            that ends this one was applied: see `approve`; or a newer proposal took its
            place: see `propose`).
        resolved_at: ISO-8601 UTC time it left "pending", else None.
        result: The outcome in one line ("already done", the apply result, the error).
    """

    id: str
    kind: str
    params: dict[str, str]
    proposed_by: str
    proposed_at: str
    why: str
    preview: dict
    fingerprint: str
    status: str = "pending"
    resolved_at: str | None = None
    result: str | None = None

    def public(self):
        """Return the `PUBLIC_KEYS` view the verbs print."""
        return {key: getattr(self, key) for key in PUBLIC_KEYS}


def _dir(ctx):
    return Path(ctx.state_dir()) / PENDING_DIR


def _stamp(ctx):
    return ctx.now().isoformat(timespec="seconds")


def _save(ctx, proposal):
    """Write a proposal to ``<id>.json`` under the pending directory, and nowhere else."""
    if not _ID.fullmatch(proposal.id):
        raise ValueError(f"not a proposal id: {proposal.id!r}")
    write_private(_dir(ctx) / f"{proposal.id}.json", json.dumps(asdict(proposal), indent=2) + "\n")


def _well_formed(data, path):
    """True when ``data`` is a proposal stored under its own id, with the right types."""
    if not isinstance(data, dict) or any(f.name not in data for f in fields(Proposal)):
        return False
    if not (isinstance(data["id"], str) and _ID.fullmatch(data["id"])):
        return False
    if data["id"] != path.stem:  # the file is bound to its id: no writes elsewhere
        return False
    if not all(isinstance(data[name], str) for name in _TEXT_FIELDS):
        return False
    if not all(data[name] is None or isinstance(data[name], str) for name in _OPTIONAL_TEXT_FIELDS):
        return False
    params = data["params"]
    if not isinstance(params, dict):
        return False
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in params.items()):
        return False
    return isinstance(data["preview"], dict)


def _load(path):
    """Read one proposal file; None when it is missing, unreadable or malformed.

    Malformed covers a file whose ``id`` isn't its own file name (it would otherwise be
    saved over another entry, or outside the pending directory) and any field of the
    wrong type, so one bad file never breaks the listing or a proposal.
    """
    path = Path(path)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not _well_formed(data, path):
        return None
    return Proposal(**{f.name: data[f.name] for f in fields(Proposal)})


def _change(kind):
    """The registered change for ``kind``; EMB-72 when there is none."""
    change = REGISTRY.get(kind)
    if change is None:
        raise SetupError(
            "EMB-72",
            f"There's no change called {kind!r}.",
            f"Changes embeddington can propose: {', '.join(sorted(REGISTRY))}. "
            "Check the spelling and try again.",
        )
    return change


def _new_id(ctx, kind):
    while True:
        candidate = f"{kind}-{secrets.token_hex(3)}"
        if not (_dir(ctx) / f"{candidate}.json").exists():
            return candidate


def _journal(ctx, text):
    """Add a line to the run journal; never raises."""
    log = runlog.open_log(ctx.state_dir())
    runlog.note(log, text)
    try:
        if log.handle is not None:
            log.handle.close()
    except OSError:
        pass


def _resolve(ctx, proposal, status, result):
    """Record a proposal's outcome on disk and in the run journal."""
    proposal.status = status
    proposal.resolved_at = _stamp(ctx)
    proposal.result = result
    _save(ctx, proposal)
    who = actor(ctx.env, interactive=ctx.interactive)
    note = f"pending {proposal.id} ({proposal.kind}) {status} by {who}: {result}"
    if status == "applied" and result != ALREADY_DONE:
        note += f" Undo: {proposal.preview.get('undo')}"
    _journal(ctx, display.clean(note))


def propose(ctx, kind, params, *, why, skip_if_rejected=False):
    """Record a change that needs a person's OK. Changes nothing on the machine.

    One entry per kind and params: proposing the same change again (the nightly run does)
    returns the entry already waiting, with the preview of the machine as it is now. A kind
    that says ``one_waiting`` has one entry in all: the others are withdrawn, naming the one
    that replaced them. A change that is already in place is reported as applied ("already
    done") without writing anything.

    Args:
        ctx: The EngineContext.
        kind: A kind in `REGISTRY`.
        params: The change's parameters.
        why: The proposer's reason (may be empty).
        skip_if_rejected: When True and a person already rejected this same change (same
            kind and fingerprint), return that rejected entry unchanged, and withdraw one
            that waits and has become the same. Unattended runs pass it so a "no" stands; a
            person asking again leaves it False.

    Returns:
        The Proposal: the new or existing pending one, an unsaved "already done" one, or
        (with ``skip_if_rejected``) the rejected one.

    Raises:
        SetupError: EMB-72 for an unknown kind, or when the change doesn't fit this
            machine or these params.
    """
    change = _change(kind)
    params = {str(key): str(value) for key, value in params.items()}
    why = display.one_line(why, limit=WHY_LIMIT)
    who = actor(ctx.env, interactive=ctx.interactive)
    now = _stamp(ctx)
    if change.is_done(ctx, params):
        return Proposal(
            id=_new_id(ctx, kind),
            kind=kind,
            params=params,
            proposed_by=who,
            proposed_at=now,
            why=why,
            preview={},
            fingerprint="",
            status="applied",
            resolved_at=now,
            result=ALREADY_DONE,
        )
    preview, proposal, refused = _standing(ctx, change, params, skip_if_rejected)
    if refused is not None:
        if proposal is not None:
            _resolve(ctx, proposal, "withdrawn", f"withdrawn: {refused.id} was rejected")
        return refused
    if preview is not None:
        if proposal is None:
            proposal = Proposal(
                id=_new_id(ctx, kind),
                kind=kind,
                params=params,
                proposed_by=who,
                proposed_at=now,
                why=why,
                preview={},
                fingerprint="",
            )
        proposal.preview, proposal.fingerprint = preview.to_dict(), fingerprint(preview)
        _save(ctx, proposal)
    _withdraw_older(ctx, proposal)
    return proposal


def left_out(ctx, kind, params):
    """What "already done" doesn't cover, for a person to know.

    Args:
        ctx: The EngineContext.
        kind: A kind in `REGISTRY`, whose ``is_done`` is true.
        params: The change's parameters.

    Returns:
        Whole sentences; empty for most changes.
    """
    ask = getattr(_change(kind), "left_out", None)
    return ask(ctx, params) if ask else []


def already_done(kind, left):
    """The answer for a change that is in place.

    Args:
        kind: The change's kind.
        left: What `left_out` returned.

    Returns:
        One line.
    """
    return " ".join([f"Already done: nothing to change for {kind}.", *left])


def would_wait(ctx, kind, params, *, skip_if_rejected=False):
    """Whether `propose` would leave this change waiting for a person now. Writes nothing.

    Args:
        ctx: The EngineContext.
        kind: A kind in `REGISTRY`.
        params: The change's parameters.
        skip_if_rejected: As `propose` takes it.

    Returns:
        True for a change that `propose` would queue or that waits already; False for one that
        is in place or, with ``skip_if_rejected``, was rejected.

    Raises:
        SetupError: As `propose` does.
    """
    change = _change(kind)
    params = {str(key): str(value) for key, value in params.items()}
    if change.is_done(ctx, params):
        return False
    return _standing(ctx, change, params, skip_if_rejected)[2] is None


def _standing(ctx, change, params, skip_if_rejected):
    """How a change that isn't in place stands with the person. Writes nothing.

    Returns:
        ``(preview, waiting, refused)``: the preview to save, or None when the entry that waits
        is good as it is; that entry, or None; and the rejected entry that settles it, or None.

    Raises:
        SetupError: The change doesn't fit this machine or these params, and none waits.
    """
    try:
        preview, unfit = change.preview(ctx, params), None
    except SetupError as err:
        preview, unfit = None, err
    # Read after the preview, which can take a while: a person may have decided meanwhile.
    same = [
        old
        for old in list_proposals(ctx, include_resolved=True)
        if old.kind == change.kind and old.params == params
    ]
    waiting = next((old for old in same if old.status == "pending"), None)
    if unfit is not None:
        if waiting is None:
            raise unfit
        return None, waiting, None
    now = fingerprint(preview)
    if waiting is not None and waiting.fingerprint == now:
        return None, waiting, None
    rejected = (old for old in same if old.status == "rejected" and old.fingerprint == now)
    return preview, waiting, next(rejected, None) if skip_if_rejected else None


def _withdraw_older(ctx, kept):
    """Withdraw every other waiting proposal of a ``one_waiting`` kind, in favour of ``kept``."""
    if not getattr(_change(kept.kind), "one_waiting", False):
        return
    for other in list_proposals(ctx):
        if other.kind == kept.kind and other.id != kept.id:
            _resolve(ctx, other, "withdrawn", f"withdrawn: replaced by {kept.id}")


def withdraw(ctx, kind, reason):
    """Take back what waits of a kind that isn't needed any more.

    This is no person's no: an unattended run may propose the same change again.

    Args:
        ctx: The EngineContext.
        kind: The kind to take back, whatever its params.
        reason: Why it isn't needed, in a few words.
    """
    for waiting in list_proposals(ctx):
        if waiting.kind == kind:
            _resolve(ctx, waiting, "withdrawn", f"withdrawn: {reason}")


def list_proposals(ctx, *, include_resolved=False):
    """Return proposals, oldest first; unreadable files are skipped.

    Args:
        ctx: The EngineContext.
        include_resolved: Also return applied, rejected and failed ones.

    Returns:
        A list of Proposals.
    """
    found = [p for p in map(_load, sorted(_dir(ctx).glob("*.json"))) if p is not None]
    if not include_resolved:
        found = [p for p in found if p.status == "pending"]
    return sorted(found, key=lambda p: (p.proposed_at, p.id))


def get(ctx, id):
    """Return one proposal, whatever its status.

    Args:
        ctx: The EngineContext.
        id: The proposal's id.

    Returns:
        The Proposal.

    Raises:
        SetupError: EMB-81 when there is no proposal with that id.
    """
    proposal = _load(_dir(ctx) / f"{id}.json") if _ID.fullmatch(id or "") else None
    if proposal is None:
        raise SetupError(
            "EMB-81",
            f"There's no change waiting with the id {id!r}.",
            "List what's waiting with embeddington pending, then use an id from that list.",
            fix_command="embeddington pending",
        )
    return proposal


def _waiting(ctx, id):
    """`get`, but only a pending proposal will do (EMB-81 otherwise)."""
    proposal = get(ctx, id)
    if proposal.status != "pending":
        raise SetupError(
            "EMB-81",
            f"The change {id} isn't waiting any more: it was {display.clean(proposal.status)}.",
            "List what's waiting with embeddington pending, then use an id from that list.",
            fix_command="embeddington pending",
        )
    return proposal


def reject(ctx, id):
    """Drop a waiting change without applying it.

    An unattended run doesn't propose it again: for the kinds in `declined.LASTING` ever, for
    the others until the state it is about has changed (``propose``'s ``skip_if_rejected``).

    Args:
        ctx: The EngineContext.
        id: The proposal's id.

    Returns:
        The Proposal, now "rejected".

    Raises:
        SetupError: EMB-81 when nothing with that id is waiting.
    """
    proposal = _waiting(ctx, id)
    _resolve(
        ctx, proposal, "rejected", f"rejected by {actor(ctx.env, interactive=ctx.interactive)}"
    )
    if proposal.kind in declined.LASTING:
        declined.said_no(ctx.state_dir(), proposal.kind, proposal.params)
    return proposal


def render(console, preview):
    """Print a preview for a person: title, before, after, steps, backup and undo.

    Args:
        console: A Rich console.
        preview: A Preview.
    """

    def say(text):
        display.say(console, text)

    say(preview.title)
    say("  Before:")
    for line in preview.before:
        say(f"    {line}")
    say("  After:")
    for line in preview.after:
        say(f"    {line}")
    say("  Steps:")
    for number, step in enumerate(preview.steps, 1):
        say(f"    {number}. {step}")
    say(f"  Backup: {preview.backup or 'none needed'}")
    say(f"  Undo: {preview.undo}")


@dataclass(frozen=True)
class PreparedApproval:
    """A waiting change, ready for a person to review and then apply.

    Attributes:
        proposal: The waiting Proposal.
        preview: The `Preview` built from the machine as it is now, under ``pinned_now``.
        fingerprint: `fingerprint` of that preview; `apply_prepared` refuses if the
            machine has moved so that a rebuilt preview no longer matches it.
        pinned_now: The one clock reading the preview and the apply share, so a backup
            name stamped from it is the one the person saw.
    """

    proposal: Proposal
    preview: Preview
    fingerprint: str
    pinned_now: datetime


def _pin(ctx, moment):
    """``ctx`` with its clock fixed at ``moment``."""
    return dataclasses.replace(ctx, now=lambda: moment)


def prepare_approval(ctx, id):
    """Build what a person reviews before approving, without applying anything.

    Needs no terminal, so an app can show its own review and call `apply_prepared` after.

    Args:
        ctx: The EngineContext.
        id: The proposal's id.

    Returns:
        A `PreparedApproval`.

    Raises:
        SetupError: EMB-81 when nothing with that id is waiting; EMB-72 when its kind is
            unknown or no longer fits; EMB-82 when the change is already in place (the
            proposal is marked applied, "already done", and its rivals withdrawn).
    """
    proposal = _waiting(ctx, id)
    change = _change(proposal.kind)
    if change.is_done(ctx, proposal.params):
        _settle(ctx, proposal, ALREADY_DONE)
        raise SetupError(
            "EMB-82",
            already_done(proposal.kind, left_out(ctx, proposal.kind, proposal.params)),
            "Nothing to do: the change is already in place.",
        )
    moment = ctx.now()
    preview = change.preview(_pin(ctx, moment), proposal.params)
    return PreparedApproval(proposal, preview, fingerprint(preview), moment)


def apply_prepared(ctx, prepared):
    """Apply a prepared change on a person's yes, if the machine still matches it.

    Args:
        ctx: The EngineContext (``--yes`` never answers for the person).
        prepared: What `prepare_approval` returned.

    Returns:
        The Proposal, "applied".

    Raises:
        NeedsPerson: When ``ctx.interactive`` is false.
        SetupError: EMB-94 while an install or update goes on in the background (nothing is
            applied, and the proposal still waits); EMB-72 when the preview rebuilt now differs
            from the one the person saw, or the applier finds that it would do something else
            (nothing is applied, and the proposal still waits); EMB-81 when the proposal isn't
            waiting any more; the card of what didn't answer in time, when that look at it
            didn't end (nothing is applied, and it still waits);
            EMB-82 (or the applier's own error) when applying failed, after the proposal
            is marked failed. An applier that raises anything else is a bug: the proposal
            is marked failed and EMB-99 is raised.
    """
    proposal = prepared.proposal
    if not ctx.interactive:
        raise NeedsPerson(proposal.id, ctx.env)
    # The app and `approve` both end up here. A person is there, and a release change has its own
    # lock: where it can't be told whether a run is going, the change goes on.
    with contextlib.suppress(OSError):
        background.refuse_beside(ctx.state_dir(), ctx.env, untouched="Nothing was changed.")
    proposal = _waiting(ctx, proposal.id)
    change = _change(proposal.kind)
    with reading.limited(_pin(ctx, prepared.pinned_now)) as pinned:
        preview = change.preview(pinned, proposal.params)
    again = path_shim.approve_command(proposal.id, ctx.env)
    review = f"Review the change as it stands now and approve again: {again}"
    same = fingerprint(preview) == prepared.fingerprint
    if not same or preview.depends != prepared.preview.depends:
        raise SetupError(
            "EMB-72",
            f"{display.clean(proposal.kind)} changed while you were looking at it.",
            f"Nothing was applied. {review}",
            fix_command=again,
        )
    proposal.preview, proposal.fingerprint = preview.to_dict(), fingerprint(preview)
    try:
        # What a yes covers can depend on what the preview said (`ScheduleInstall`).
        seen = getattr(change, "apply_seen", None)
        if seen is not None:
            result = seen(pinned, proposal.params, preview)
        else:
            result = change.apply(pinned, proposal.params)
    except NotAsShown as err:  # it changed after the look above
        raise SetupError(err.code, err.friendly, review, fix_command=again) from err
    except SetupError as err:
        _resolve(ctx, proposal, "failed", f"{err.code} {err.friendly}")
        raise
    except Exception as exc:  # noqa: BLE001 - an applier bug must not leave it "pending"
        err = cards.unexpected_error(exc)
        _resolve(ctx, proposal, "failed", f"{err.code} {err.friendly}")
        raise err from exc
    if not getattr(change, "took", change.is_done)(ctx, proposal.params):
        values = (f"{key}={value}" for key, value in proposal.params.items())
        again = path_shim.person_command("propose", proposal.kind, *values, env=ctx.env)
        shown = f": {again}" if display.copyable(again) else "."
        err = SetupError(
            "EMB-82",
            f"{preview.title}: the change didn't take. It reported: {result}",
            f"Fix what stopped it, then propose the change again{shown}",
            fix_command=again,
        )
        _resolve(ctx, proposal, "failed", f"{err.code} {err.friendly}")
        raise err
    _settle(ctx, proposal, result)
    return proposal


def _settle(ctx, proposal, result):
    """Mark a proposal applied: an earlier no to it and its rivals end, its setting is saved."""
    from installer.engine import settings  # imports this module

    _resolve(ctx, proposal, "applied", result)
    declined.said_yes(ctx.state_dir(), proposal.kind, proposal.params)
    _withdraw_rivals(ctx, proposal)
    setting = getattr(_change(proposal.kind), "setting", None)
    if callable(setting):  # one that depends on what was approved
        setting = setting(proposal.params)
    if setting is not None:
        settings.remember(ctx, *setting)


def approve(ctx, id):
    """Show a waiting change to the person at this terminal and apply it on their yes.

    The change is re-checked against the machine as it is now. If it is already in place
    it is marked applied ("already done") and nothing is edited. If the state it was
    proposed against has changed, the person is told before seeing the current preview.
    A no (the default) leaves it waiting. The preview and the apply share one pinned
    clock reading, so the backup the preview names is the one made. After applying, the
    change is checked again (by its ``took``, if it has one); if it didn't take it is marked
    failed. Once it is applied (or found already done), every waiting rival it ends is
    withdrawn (`_withdraw_rivals`) and the setting it stands for is saved.

    Args:
        ctx: The EngineContext. ``--yes`` / ``EMBEDDINGTON_YES`` never answers for the
            person.
        id: The proposal's id.

    Returns:
        The Proposal: "applied", or still "pending" after a no.

    Raises:
        NeedsPerson: When ``ctx.interactive`` is false.
        SetupError: EMB-81 when nothing with that id is waiting; EMB-72 when its kind is
            unknown or no longer fits; EMB-82 (or the applier's own error) when applying
            failed, after the proposal is marked failed. An applier that raises anything
            else is a bug: the proposal is marked failed and EMB-99 is raised.
    """
    if not ctx.interactive:
        raise NeedsPerson(id, ctx.env)
    proposal = _waiting(ctx, id)

    def say(text):
        display.say(ctx.console, text)

    try:
        prepared = prepare_approval(ctx, id)
    except SetupError as err:
        if err.code == "EMB-82":  # already in place: prepare marked it applied
            say(err.friendly)
            return get(ctx, id)
        raise
    reason = f": {proposal.why}" if proposal.why else "."
    say(f"Proposed by {proposal.proposed_by} at {proposal.proposed_at}{reason}")
    if proposal.params:
        say("With: " + ", ".join(f"{key}={value}" for key, value in proposal.params.items()))
    if prepared.fingerprint != proposal.fingerprint:
        say(MOVED)
    render(ctx.console, prepared.preview)
    if not ui.confirm(ctx.console, "Apply this change?", default=False, input_fn=ctx.input_fn):
        later = path_shim.approve_command(proposal.id, ctx.env)
        say(f"Left waiting. Approve it later with: {later}")
        return proposal
    applied = apply_prepared(ctx, prepared)
    say(applied.result)
    return applied


def _withdraw_rivals(ctx, applied):
    """Withdraw the waiting changes that ``applied`` ends (R36, #213).

    A change kind may name ``rivals``: the other kinds that are one choice with it about the
    same thing (dropping a release, or adding it again). Once one is applied, a waiting rival
    with the same params is marked "withdrawn", saying which change ended it. So is a waiting
    change of a kind in its ``ends``, whatever the params. Withdrawn is not a person's no: an
    unattended run may propose it again (``skip_if_rejected`` passes over only "rejected").

    Args:
        ctx: The EngineContext.
        applied: The proposal just applied.
    """
    change = _change(applied.kind)
    rivals, ends = getattr(change, "rivals", ()), getattr(change, "ends", ())
    if not rivals and not ends:
        return
    about = " of " + ", ".join(applied.params.values()) if applied.params else ""
    why = f"withdrawn: {applied.id} ({applied.kind}{about}) was approved"
    for other in list_proposals(ctx):
        rival = other.kind in rivals and other.params == applied.params
        if other.id != applied.id and (rival or other.kind in ends):
            _resolve(ctx, other, "withdrawn", why)
