"""``embeddington releases``: see, add, drop, choose and pin releases, and migrate an install.

``list`` (the default) reads only, and works without the release index: offline it shows the
offered releases the last update saved. ``add``, ``drop`` and ``migrate`` are preview-first
changes (`installer.engine.release_changes`): ``--dry-run`` prints the preview and changes
nothing; at a terminal the person sees the preview and answers yes or no; an unattended run, a
run inside Claude Code, and ``--yes`` leave the change waiting in Pending for ``embeddington
approve`` (exit 3). ``drop`` of a release an interrupted install still has to add takes it off
that record instead (``release-cancel-add``): at once for a person at a terminal, through
Pending for anyone else. ``default`` and ``pin`` change only the release state, so they just
happen, and the search defaults are published after each.

Under ``--json`` everything the steps print goes to stderr and exactly one document goes to
stdout: ``kind: "releases"`` for ``list``, ``kind: "release-change"`` for the rest, or the same
kind with an ``error`` card.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
from pathlib import Path

import installer.handover  # noqa: F401 - first: it ends an older version's update

# isort: split
from consumer.releases import errors as rel
from consumer.releases import state as state_mod
from consumer.releases.index import human_size
from consumer.releases.lock import install_lock
from installer import path_shim
from installer.engine import display, jsonout, levels, pending, release_cards, release_health
from installer.engine import release_changes as rc
from installer.engine.changes import REGISTRY
from installer.engine.levels import Level, Route
from installer.errors import SetupError

CHANGE_KIND = "release-change"
LIST_KIND = "releases"


def releases_verb(args, ctx):
    """Run ``embeddington releases <action>``.

    Args:
        args: Parsed arguments: ``releases_action`` (None means ``list``), its own arguments,
            ``json`` and ``yes``.
        ctx: The EngineContext.

    Returns:
        0 when shown, previewed or done; 3 when a change waits for a person; 1 on an error card.
    """
    from installer.engine import verbs

    action = getattr(args, "releases_action", None) or "list"
    kind = LIST_KIND if action == "list" else CHANGE_KIND
    as_json = getattr(args, "json", False)
    quiet = jsonout.stdout_to_stderr() if as_json else contextlib.nullcontext()
    try:
        with quiet:
            doc, code = _ACTIONS[action](args, ctx)
    except SetupError as err:
        return verbs._fail(ctx, args, err, kind)
    if as_json:
        jsonout.emit(doc)
    return code


def _say(ctx, text):
    display.say(ctx.console, text)


# --- list ---


# The feed's cards (a download that failed, a feed that couldn't be used): `list` falls back
# to what the last update saved, so it works offline.
_FEED_CODES = frozenset({"EMB-41", "EMB-45"})


def install_kind(ctx, current) -> str:
    """What kind of install this is: one rule, for ``releases list`` and for the app.

    Args:
        ctx: The EngineContext.
        current: The install's release state, or None when it has none.

    Returns:
        ``"releases"`` with a release state, ``"single-release"`` with none but the legacy
        cursor, else ``"none"``.
    """
    if current is not None:
        return "releases"
    return "single-release" if rc.legacy_cursor(ctx).exists() else "none"


def _list(args, ctx):
    """Show what the install holds and what the index offers; changes nothing.

    It reads the release index, but a list works without it (I6): when the index can't be
    read (offline, say), the offered releases are the ones the last update published
    (``<state>/releases/offered.json``), without their sizes, and a note says so. A store
    that doesn't answer leaves the counts unknown (``counts_unknown``), not the whole list,
    and so do stores that may be somebody else's (EMB-24).
    The releases an interrupted install still has to add are listed (``pending_adds``).
    """
    from installer import pending_adds, port_owner

    unsure = None
    try:
        port_owner.require_ours(ctx.run, ctx.http_get, ctx.repo_root)
    except SetupError as err:  # nothing is written here, so only the counts are left out
        unsure = err
    try:
        with release_cards.as_cards():
            wiring = rc.connect(ctx)
    except SetupError as err:
        if err.code not in _FEED_CODES:
            raise
        wiring, feed_card = None, err
        with release_cards.as_cards():
            _endpoints, qdrant, arango = rc.connect_stores(ctx)
    else:
        feed_card, qdrant, arango = None, wiring.qdrant, wiring.arango
    current = rc.load_state(ctx)
    state_dir = Path(ctx.state_dir())
    holds = set(current.held) if current is not None else set()
    if wiring is not None:
        offered = [
            {
                "name": e.name,
                "label": e.label,
                "status": e.status,
                "frozen_on": e.frozen_on,
                "held": e.name in holds,
                "download_bytes": e.baseline_size_bytes,
                "disk_estimate_bytes": e.disk_estimate_bytes,
                "download": human_size(e.baseline_size_bytes),
                "disk": human_size(e.disk_estimate_bytes),
            }
            for e in wiring.index.releases
        ]
        newest, offered_from, offered_note = wiring.index.current, "index", None
    else:
        offered = _saved_offered(state_dir, holds)
        newest, offered_from = _read_line(state_dir / "newest_release"), "last-update"
        offered_note = (
            f"The release index couldn't be read just now ({feed_card.code}), so this list is "
            + ("from the last update." if offered else "empty: no update has saved one yet.")
        )
    # Offline with no saved list, what is offered is unknown: never advise dropping on that.
    offering = {o["name"] for o in offered} if wiring is not None or offered else None
    held, counts_note = _held_rows(state_dir, current, qdrant, arango, offering, unsure)
    searches = note = None
    if current is not None and current.held:
        if wiring is not None:
            searches, note = state_mod.resolve_default(current, wiring.index)
        else:  # what the last update or release change published
            searches = _read_line(state_dir / "current_release")
    with release_cards.as_cards():
        partial = state_mod.partial_releases_not_held(state_dir, current)
    from consumer.releases import drop

    folder = drop.backups_dir(state_dir)
    doc = {
        "schema": 1,
        "kind": LIST_KIND,
        "install": install_kind(ctx, current),
        "default": current.default_release if current is not None else None,
        "searches": searches,
        "searches_note": note,
        "newest": newest,
        "held": held,
        "counts_note": counts_note,
        "offered": offered,
        "offered_from": offered_from,
        "offered_note": offered_note,
        "partial": partial,
        "pending_adds": [n for n in pending_adds.read(state_dir) if n not in holds],
        "migrated_at": current.migrated_at if current is not None else None,
        "migrate_unfinished": state_mod.migrate_unfinished(current),
        "undo_unfinished": state_mod.undo_unfinished(current),
        "backups": str(folder),
        "kept": kept_backups(folder),
    }
    _show_list(ctx, doc)
    return doc, jsonout.EXIT_OK


def _held_rows(state_dir, current, qdrant, arango, offering, unsure=None):
    """One row per held release, and the note when the stores' counts are unknown.

    ``offering`` is the set of names on offer, or None when that is unknown (offline, and no
    update has saved the list): an incomplete release is then advised to be added again,
    never dropped. Before an unfinished migrate or undo is finished every other change is
    refused, so no release has a fix of its own then.

    Each release is counted in the stores. Once a store doesn't answer, the counts of that
    release and every later one are unknown (None, with ``counts_unknown``): the stores
    aren't asked again for each release, since each ask could wait out a timeout. ``unsure``
    is the EMB-24 error when the stores may not be this install's: they aren't asked at all.
    """
    from consumer.releases import stores

    rows, failed = [], unsure
    health = release_health.read(state_dir, current)
    if offering is not None:
        gone = frozenset(n for n in health.held if n not in offering)
        health = dataclasses.replace(health, not_offered=gone)
    for name in sorted(current.held) if current is not None else []:
        h = current.held[name]
        counts = None
        if failed is None:
            try:
                found = stores.count_release(qdrant, arango, name)
                counts = {"points": found.points, "entities": found.entities, "edges": found.edges}
            except Exception as exc:  # noqa: BLE001 - a store that doesn't answer hides its counts
                failed = exc
        last = h.last_update or {}
        code = None
        if last.get("outcome") == "failed" and last.get("error_code"):
            module = last.get("error_module")
            code = release_cards.outcome_code(
                str(last["error_code"]), str(module) if module else None
            )
        incomplete = _incomplete(health, name, last)
        emptied = None  # not known
        if counts is not None and health.change is None:
            nothing = not (counts["points"] and counts["entities"])
            # an add or a drop that stopped has words of its own
            emptied = nothing and not incomplete["incomplete"]
        trouble = _trouble(health, name, emptied=bool(emptied))
        rows.append(
            {
                "name": name,
                "mode": h.mode,
                "cursor": h.cursor,
                "last_update": h.last_update,
                "last_update_code": code,
                **incomplete,
                "emptied": emptied,
                "emptied_note": trouble.line if emptied and trouble else None,
                "counts": counts or {"points": None, "entities": None, "edges": None},
                "counts_unknown": counts is None,
            }
        )
    note = None
    if unsure is not None:
        note = (
            "What answers on the stores' ports may not be this install's, so the counts are "
            f"unknown ({unsure.code}). {unsure.fix}"
        )
    elif failed is not None:
        note = (
            f"The stores didn't answer ({type(failed).__name__}), so the counts are unknown. "
            "Is the stack up? embeddington start"
        )
    return rows, note


def _saved_offered(state_dir: Path, holds: set) -> list[dict]:
    """The offered releases the last update published (``releases/offered.json``), no sizes.

    Returns:
        One row per release, shaped as the index's rows, sizes None; empty when the file is
        missing or can't be read.
    """
    try:
        saved = json.loads((state_dir / "releases" / "offered.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = []
    for item in saved if isinstance(saved, list) else []:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not release_cards.is_release_name(name):
            continue
        rows.append(
            {
                "name": name,
                "label": str(item.get("label") or name),
                "status": str(item.get("status") or "?"),
                "frozen_on": item.get("frozen_on"),
                "held": name in holds,
                "download_bytes": None,
                "disk_estimate_bytes": None,
                "download": None,
                "disk": None,
            }
        )
    return rows


def _read_line(path: Path) -> str | None:
    """The first line of a small published file, or None when it is missing or empty."""
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _trouble(health, name: str, *, emptied: bool = False):
    """What is wrong with ``name``, or None: as every other place says it."""
    found = health.troubles((name,) if emptied else ())
    return next((t for t in found if t.release == name), None)


_WAITS = {
    "running": release_health.RUNNING,
    "migrate": "a migrate didn't finish",
    "undo": "an undo didn't finish",
}


def _incomplete(health, name: str, last: dict) -> dict:
    """``incomplete`` and ``incomplete_note`` for one held release.

    The note follows the restoring marker and the index: a drop finishes either kind of marker,
    and an add only a release still offered (R75). With no marker any more, it is what the last
    update said (``last_update["message"]``).
    """
    if name not in dict(health.marked):
        said = last.get("message") if last.get("incomplete") else None
        return {"incomplete": bool(last.get("incomplete")), "incomplete_note": said}
    found = _trouble(health, name)
    return {
        "incomplete": True,
        "incomplete_note": found.note if found else _WAITS[health.change],
    }


def kept_backups(folder: Path) -> list[dict]:
    """Every migrate backup and drop journal kept in ``folder``, with its path and size."""
    if not folder.is_dir():
        return []
    found = []
    for path in sorted(folder.iterdir()):
        name = path.name
        if name.endswith(".part"):
            continue  # a backup or journal being written (or one a kill left, deleted next run)
        if path.is_dir() and name.startswith("migrate-"):
            what = "migrate backup"
            size = sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
        elif path.is_file() and name.startswith("drop-") and name.endswith(".jsonl.zst"):
            what = "rolled-back drop journal" if "-rolled-back." in name else "drop journal"
            size = path.stat().st_size
        else:
            continue
        found.append({"path": str(path), "kind": what, "bytes": size, "size": human_size(size)})
    return found


def _show_list(ctx, doc):
    """The list, for a person."""
    if doc["install"] == "single-release":
        _say(
            ctx,
            "This install holds the single-release corpus. To choose releases, move it to "
            "per-release feeds first: embeddington releases migrate",
        )
    elif doc["install"] == "none" or not doc["held"]:
        _say(ctx, "No release is held yet.")
    else:
        default = doc["default"]
        why = " (it follows the current release)" if default == "current" else ""
        _say(ctx, f"Searches use {doc['searches']}{why}.")
        if doc["searches_note"]:
            _say(ctx, f"  Note: {doc['searches_note']}")
    if doc["migrate_unfinished"]:
        _say(
            ctx,
            release_health.UNFINISHED["migrate"],
        )
    if doc["undo_unfinished"]:
        _say(ctx, release_health.UNFINISHED["undo"])
    if doc["held"]:
        _say(ctx, "Held:")
    for h in doc["held"]:
        c = h["counts"]
        badge = f"  [incomplete: {h['incomplete_note']}]" if h["incomplete"] else ""
        counted = (
            "counts unknown"
            if h["counts_unknown"]
            else f"{c['points']} points, {c['entities']} entities, {c['edges']} edges"
        )
        _say(ctx, f"  {h['name']}  {h['mode']}  {counted}{badge}")
        if h["emptied"]:
            _say(ctx, f"    {h['emptied_note']}")
        last = h["last_update"] or {}
        if last:
            line = f"    last updated {last.get('at', '?')}: {last.get('outcome', '?')}"
            if h["last_update_code"]:
                line += f" ({h['last_update_code']}, {last.get('error_code')})"
            _say(ctx, line)
        if h["cursor"]:
            _say(ctx, f"    at {h['cursor']}")
    if doc["counts_note"]:
        _say(ctx, f"  Note: {doc['counts_note']}")
    _say(ctx, "Offered:")
    if doc["offered_note"]:
        _say(ctx, f"  Note: {doc['offered_note']}")
    for o in doc["offered"]:
        frozen = f", frozen since {o['frozen_on']}" if o["frozen_on"] else ""
        mark = "  (held)" if o["held"] else ""
        sizes = (
            f": {o['download']} download, about {o['disk']} on disk"
            if o["download"] is not None
            else ""
        )
        _say(ctx, f"  {o['name']}  {o['label']}  {o['status']}{frozen}{sizes}{mark}")
    if doc["partial"] and not (doc["migrate_unfinished"] or doc["undo_unfinished"]):
        names = ", ".join(doc["partial"])
        _say(
            ctx,
            f"Not held, but an add of it stopped part way and may have left partial data: "
            f"{names}. Add it again to finish it (embeddington releases add <name>).",
        )
    if doc["pending_adds"]:
        names = ", ".join(doc["pending_adds"])
        _say(
            ctx,
            f"Still to add: {names} (an install stopped part way; the next run adds them; to "
            "cancel one: embeddington releases drop <name>).",
        )
    if doc["kept"]:
        _say(ctx, "Kept on disk:")
    for k in doc["kept"]:
        _say(ctx, f"  {k['path']}  ({k['kind']}, {k['size']})")


# --- the preview-first changes ---


def _release_name(name, *, offered=False):
    """``name``, refused as not offered (or not held) when it can't name a release at all."""
    if not release_cards.is_release_name(name):
        error = rel.ReleaseNotOffered(name) if offered else rel.ReleaseNotHeld(name)
        raise release_cards.release_error(error)
    return name


def _add(args, ctx):
    name = _release_name(args.name, offered=True)
    current = rc.load_state(ctx)
    kind = "release-add"
    if current is not None and name in current.held:
        with release_cards.as_cards():
            marked = state_mod.restoring_path(ctx.state_dir(), name).exists()
        if marked:
            kind = "release-readd"  # its last add or drop didn't finish: add it again
    return _change(args, ctx, action="add", kind=kind, params={"release": name})


def _drop(args, ctx):
    name = _release_name(args.name)
    if _still_to_add(ctx, name):
        return _cancel_add(args, ctx, name)
    rc.check_held(ctx, name)  # a release not held is EMB-46, never "already done"
    return _change(args, ctx, action="drop", kind="release-drop", params={"release": name})


def _still_to_add(ctx, name):
    """Whether ``name`` isn't held and an interrupted install still has to add it (R84)."""
    from installer import pending_adds

    current = rc.load_state(ctx)
    if current is not None and name in current.held:
        return False
    return name in pending_adds.read(ctx.state_dir())


def _cancel_add(args, ctx, name):
    """Take a release still to add off the record (``release-cancel-add``, NB1).

    It undoes a person's install-time choice, so only a person at a terminal does it at once,
    as before; with no person present (no terminal, ``--yes``, or inside Claude Code) it waits
    in Pending like every other release change, and ``--dry-run`` only previews it. A release
    an add left part of is refused with the card that says the next run finishes it.

    Returns:
        (the ``release-change`` document, the exit code). At once, its route is
        ``"pending-cleared"``.
    """
    kind, params = rc.CANCEL_ADD, {"release": name}
    interactive = ctx.interactive and ctx.env.get("CLAUDECODE") != "1"
    route = levels.route(REGISTRY[kind].level, interactive=interactive, assume_yes=ctx.assume_yes)
    if getattr(args, "dry_run", False) or route is not Route.CONFIRM:
        return _change(args, ctx, action="drop", kind=kind, params=params)
    line = REGISTRY[kind].apply(ctx, params)
    _say(ctx, line)
    doc = {
        "schema": 1,
        "kind": CHANGE_KIND,
        "action": "drop",
        "change": kind,
        "params": params,
        "route": "pending-cleared",
        "status": "applied",
        "proposal_id": None,
        "preview": None,
        "result": line,
        "warnings": [],
    }
    return doc, jsonout.EXIT_OK


def _migrate(args, ctx):
    if args.undo:
        if rc.load_state(ctx) is None:
            raise release_cards.release_error(rel.UndoRefused("this install was never migrated"))
        return _change(args, ctx, action="migrate-undo", kind="release-migrate-undo", params={})
    releases = args.releases.strip()
    if releases != "all":
        releases = ",".join(dict.fromkeys(n.strip() for n in releases.split(",") if n.strip()))
    return _change(
        args, ctx, action="migrate", kind="release-migrate", params={"releases": releases or "all"}
    )


def _change(args, ctx, *, action, kind, params):
    """Dry-run, confirm at a terminal, or queue one preview-first change.

    Returns:
        (the ``release-change`` document, the exit code).
    """
    change = REGISTRY[kind]
    doc = {
        "schema": 1,
        "kind": CHANGE_KIND,
        "action": action,
        "change": kind,
        "params": params,
        "route": None,
        "status": None,
        "proposal_id": None,
        "preview": None,
        "result": None,
        "warnings": [],
    }
    if getattr(args, "dry_run", False):
        if change.is_done(ctx, params):
            return _already(ctx, doc, kind)
        preview = change.preview(ctx, params)
        pending.render(ctx.console, preview)
        _say(ctx, "Dry run: nothing was changed.")
        doc.update(route="dry-run", status="previewed", preview=preview.to_dict())
        return doc, jsonout.EXIT_OK
    # Inside Claude Code a person may be watching, but the answer must be theirs: queue it.
    interactive = ctx.interactive and ctx.env.get("CLAUDECODE") != "1"
    route = levels.route(change.level, interactive=interactive, assume_yes=ctx.assume_yes)
    who = levels.actor(ctx.env, interactive=ctx.interactive)
    proposal = pending.propose(
        ctx, kind, params, why=f"{who} ran embeddington releases {action.replace('-', ' ')}"
    )
    if proposal.status == "applied":
        return _already(ctx, doc, kind)
    if route is Route.CONFIRM:
        change.warnings = []
        proposal = pending.approve(ctx, proposal.id)
    doc.update(
        route=str(route),
        status=proposal.status,
        proposal_id=proposal.id,
        preview=proposal.preview,
        result=proposal.result,
    )
    if proposal.status == "applied":
        doc["warnings"] = list(change.warnings)
        return doc, jsonout.EXIT_OK
    if route is Route.QUEUE:  # after a "no", approve already said how to approve it later
        title = proposal.preview.get("title", kind)
        _say(ctx, f"{title}: this needs a person's yes, so it is waiting in Pending.")
        _say(ctx, f"waiting for you: {path_shim.approve_command(proposal.id, ctx.env)}")
    return doc, jsonout.EXIT_WAITING


def _already(ctx, doc, kind):
    _say(ctx, f"Already done: nothing to change for {kind}.")
    doc.update(route="already-done", status=pending.ALREADY_DONE, result=pending.ALREADY_DONE)
    return doc, jsonout.EXIT_OK


# --- default and pin: state only, so they just happen ---


def _state_change(ctx, action, name, change_state, in_place, words):
    """Apply a state-only change; ``change_state`` saves it and publishes the search defaults.

    Args:
        ctx: The EngineContext.
        action: ``"default"`` or ``"pin"``.
        name: The release (or ``"current"``).
        change_state: ``(state_dir, index) -> state``, run under the install lock.
        in_place: ``(state) -> bool``: whether the state says what the change sets.
        words: ``(state, index) -> str``, the line that says what changed.

    Returns:
        (the ``release-change`` document, 0).
    """
    with release_cards.as_cards():
        current = state_mod.load(ctx.state_dir())
        if current is None and rc.legacy_cursor(ctx).exists():
            raise rel.LegacyInstall()
    wiring = rc.wired(ctx)
    route = levels.route(Level.JUST_DO_IT, interactive=ctx.interactive, assume_yes=True)

    def done():
        now = state_mod.load(ctx.state_dir())
        return now is not None and in_place(now)

    try:
        with install_lock(ctx.state_dir()):
            saved = change_state(ctx.state_dir(), wiring.index)
    except Exception as exc:  # noqa: BLE001 - every failure becomes its card
        what = f"the {action} of {name}" if action == "pin" else f"setting the default to {name}"
        raise release_cards.failure_card(ctx, wiring, exc, what=what, in_place=done) from exc
    line = words(saved, wiring.index)
    _say(ctx, line)
    doc = {
        "schema": 1,
        "kind": CHANGE_KIND,
        "action": action,
        "change": None,
        "params": {"release": name},
        "route": str(route),
        "status": "applied",
        "proposal_id": None,
        "preview": None,
        "result": line,
        "warnings": [],
    }
    return doc, jsonout.EXIT_OK


def _default(args, ctx):
    name = args.name if args.name == state_mod._CURRENT else _release_name(args.name)

    def change_state(state_dir, index):
        return state_mod.set_default(state_dir, name, index=index)  # it publishes

    def words(saved, index):
        searches, note = state_mod.resolve_default(saved, index)
        if name == state_mod._CURRENT:
            line = f"Searches now follow the current release: they use {searches}."
        else:
            line = f"Searches now default to {searches}."
        return line + (f" Note: {note}" if note else "")

    return _state_change(
        ctx, "default", name, change_state, lambda s: s.default_release == name, words
    )


def _pin(args, ctx):
    name = _release_name(args.name)
    mode = rc.FOLLOW_CURRENT if args.off else rc.PINNED

    def change_state(state_dir, index):
        saved = state_mod.set_mode(state_dir, name, mode)
        state_mod.publish_search_defaults(state_dir, saved, index)
        return saved

    def in_place(saved):
        return name in saved.held and saved.held[name].mode == mode

    def words(_saved, _index):
        if args.off:
            return f"{name} follows the current release: updates move it to each new one."
        return f"{name} is pinned: it stays on this release."

    return _state_change(ctx, "pin", name, change_state, in_place, words)


_ACTIONS = {
    "list": _list,
    "add": _add,
    "drop": _drop,
    "migrate": _migrate,
    "default": _default,
    "pin": _pin,
}
