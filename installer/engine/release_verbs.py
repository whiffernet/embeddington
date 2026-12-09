"""``embeddington releases``: see, add, drop, choose and pin releases, and migrate an install.

``list`` (the default) reads only. ``add``, ``drop`` and ``migrate`` are preview-first changes
(`installer.engine.release_changes`): ``--dry-run`` prints the preview and changes nothing; at a
terminal the person sees the preview and answers yes or no; an unattended run, a run inside
Claude Code, and ``--yes`` leave the change waiting in Pending for ``embeddington approve``
(exit 3). ``default`` and ``pin`` change only the release state, so they just happen, and the
search defaults are published after each.

Under ``--json`` everything the steps print goes to stderr and exactly one document goes to
stdout: ``kind: "releases"`` for ``list``, ``kind: "release-change"`` for the rest, or the same
kind with an ``error`` card.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

from consumer.releases import errors as rel
from consumer.releases import state as state_mod
from consumer.releases.index import human_size
from consumer.releases.lock import install_lock
from installer.engine import display, jsonout, levels, pending, release_cards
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


def _list(args, ctx):
    """Show what the install holds and what the index offers; changes nothing."""
    wiring = rc.wired(ctx)
    current = rc.load_state(ctx)
    state_dir = Path(ctx.state_dir())
    held = []
    offering = {e.name for e in wiring.index.releases}
    if current is not None:
        from consumer.releases import stores

        for name in sorted(current.held):
            h = current.held[name]
            with release_cards.as_cards():
                counts = stores.count_release(wiring.qdrant, wiring.arango, name)
            last = h.last_update or {}
            code = None
            if last.get("outcome") == "failed" and last.get("error_code"):
                module = last.get("error_module")
                code = release_cards.outcome_code(
                    str(last["error_code"]), str(module) if module else None
                )
            held.append(
                {
                    "name": name,
                    "mode": h.mode,
                    "cursor": h.cursor,
                    "last_update": h.last_update,
                    "last_update_code": code,
                    **_incomplete(state_dir, name, last, offered=name in offering),
                    "counts": {
                        "points": counts.points,
                        "entities": counts.entities,
                        "edges": counts.edges,
                    },
                }
            )
    holds = {h["name"] for h in held}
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
    searches = note = None
    if current is not None and current.held:
        searches, note = state_mod.resolve_default(current, wiring.index)
    if current is not None:
        install = "releases"
    elif rc.legacy_cursor(ctx).exists():
        install = "single-release"
    else:
        install = "none"
    with release_cards.as_cards():
        partial = state_mod.partial_releases_not_held(state_dir, current)
    from consumer.releases import drop

    folder = drop.backups_dir(state_dir)
    doc = {
        "schema": 1,
        "kind": LIST_KIND,
        "install": install,
        "default": current.default_release if current is not None else None,
        "searches": searches,
        "searches_note": note,
        "newest": wiring.index.current,
        "held": held,
        "offered": offered,
        "partial": partial,
        "migrated_at": current.migrated_at if current is not None else None,
        "migrate_unfinished": state_mod.migrate_unfinished(current),
        "undo_unfinished": state_mod.undo_unfinished(current),
        "backups": str(folder),
        "kept": kept_backups(folder),
    }
    _show_list(ctx, doc)
    return doc, jsonout.EXIT_OK


def _incomplete(state_dir: Path, name: str, last: dict, *, offered: bool) -> dict:
    """``incomplete`` and ``incomplete_note`` for one held release.

    The note is the engine's own ``last_update["message"]`` when the release is incomplete and
    the update said why (R75). Otherwise it follows the restoring marker and the index: a drop
    finishes either kind of marker, and an add only a release still offered.
    """
    with release_cards.as_cards():
        op = state_mod.restoring_op(state_dir, name)
    if not (last.get("incomplete") or op):
        return {"incomplete": False, "incomplete_note": None}
    drop, add = f"embeddington releases drop {name}", f"embeddington releases add {name}"
    if last.get("incomplete") and last.get("message"):
        note = str(last["message"])
    elif op == "drop":
        note = "its last drop didn't finish: " + (
            f"drop it again ({drop}) or add it again ({add})"
            if offered
            else f"drop it again ({drop})"
        )
    elif offered:
        note = f"its last add didn't finish: add it again ({add})"
    else:
        note = f"its last add didn't finish and it is no longer offered: drop it ({drop})"
    return {"incomplete": True, "incomplete_note": note}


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
            f"A migrate didn't finish: run {release_cards.SAME_MIGRATE} again to finish it, or "
            f"{release_cards.MIGRATE_UNDO} to go back.",
        )
    if doc["undo_unfinished"]:
        _say(ctx, "An undo didn't finish: run embeddington releases migrate --undo again.")
    if doc["held"]:
        _say(ctx, "Held:")
    for h in doc["held"]:
        c = h["counts"]
        badge = f"  [incomplete: {h['incomplete_note']}]" if h["incomplete"] else ""
        _say(
            ctx,
            f"  {h['name']}  {h['mode']}  {c['points']} points, {c['entities']} entities, "
            f"{c['edges']} edges{badge}",
        )
        last = h["last_update"] or {}
        if last:
            line = f"    last updated {last.get('at', '?')}: {last.get('outcome', '?')}"
            if h["last_update_code"]:
                line += f" ({h['last_update_code']}, {last.get('error_code')})"
            _say(ctx, line)
        if h["cursor"]:
            _say(ctx, f"    at {h['cursor']}")
    _say(ctx, "Offered:")
    for o in doc["offered"]:
        frozen = f", frozen since {o['frozen_on']}" if o["frozen_on"] else ""
        mark = "  (held)" if o["held"] else ""
        _say(
            ctx,
            f"  {o['name']}  {o['label']}  {o['status']}{frozen}: {o['download']} download, "
            f"about {o['disk']} on disk{mark}",
        )
    if doc["partial"]:
        names = ", ".join(doc["partial"])
        _say(
            ctx,
            f"Not held, but an add of it stopped part way and may have left partial data: "
            f"{names}. Add it again to finish it (embeddington releases add <name>).",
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
    forgotten = _forget_still_to_add(args, ctx, name)
    if forgotten is not None:
        return forgotten
    rc.check_held(ctx, name)  # a release not held is EMB-46, never "already done"
    return _change(args, ctx, action="drop", kind="release-drop", params={"release": name})


def _forget_still_to_add(args, ctx, name):
    """Take a release an interrupted install still had to add off its record (R84).

    It is not held, so there is nothing to drop: this only stops the next run adding it.
    Data an add of it left part way stays until it is added or dropped.

    Returns:
        (the ``release-change`` document, route ``"pending-cleared"``, exit 0), or None when
        ``name`` is held or isn't on the record.
    """
    from installer import pending_adds

    current = rc.load_state(ctx)
    if current is not None and name in current.held:
        return None
    if getattr(args, "dry_run", False):
        if name not in pending_adds.read(ctx.state_dir()):
            return None
        line = f"Dry run: {name} would be taken off the releases still to add; nothing changed."
    else:
        try:
            removed = pending_adds.remove(ctx.state_dir(), name)
        except OSError as exc:  # the record can't be rewritten: its card, as any change's
            raise release_cards.release_error(exc) from exc
        if not removed:
            return None
        line = (
            f"{name} won't be added: it was still waiting from an install that stopped part "
            "way, and isn't held, so there was nothing else to drop."
        )
    _say(ctx, line)
    doc = {
        "schema": 1,
        "kind": CHANGE_KIND,
        "action": "drop",
        "change": "release-drop",
        "params": {"release": name},
        "route": "pending-cleared",
        "status": "previewed" if getattr(args, "dry_run", False) else "applied",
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
        _say(ctx, f"waiting for you: embeddington approve {proposal.id}")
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
