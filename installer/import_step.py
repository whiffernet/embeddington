"""Run the knowledge-graph import by calling the consumer's own machinery.

This module is a CALLER of consumer.updater.update — all cursor, adoption, and guard
semantics are the consumer's, untouched. Its jobs are wiring (same objects
consumer/cli.py builds), a status spinner, and translating exceptions to EMB codes.

The spec asks for "Rich progress" here; per the non-goal of never modifying the
updater, that is realized as an indeterminate status spinner with elapsed time, not
per-byte progress bars (which would require callbacks the updater doesn't have).

Schema-generation wiring (Task 5's ``kg_schema`` manifest field): the Arango writer
built here for DIFF application must target whichever collections this install's
stores are CURRENTLY named for -- which a baseline restore may have just changed. That
fact is recorded as ``EMBEDDINGTON_KG_SCHEMA``, read here before wiring the writer used
for THIS run, but recorded (both here and for the next run) from inside
``consumer.restore_ops.make_baseline_importer``'s importer, at the moment a restore
lands -- never after ``updater.update()`` returns, since a v3 baseline immediately
followed by trailing diffs (the common case: `cursor.plan_update` returns baseline +
every diff published after it in one shot) applies those diffs, in the SAME call,
before this function ever gets a result back. The importer both retargets the very
writer object that diff-apply loop uses (``ArangoConsumerWriter.retarget``) and
persists the schema, at that same point -- see ``restore_ops.make_baseline_importer``'s
docstring.

The value is written to two files: ``consumer/.env`` (which this module reads back on
the NEXT run) and ``mcp/.env`` (which the installed MCP server itself loads --
``mcp/server.py`` loads only ``mcp/.env`` plus a single hardcoded scan of
``consumer/.env`` for the Arango password specifically, so ``consumer/.env`` alone is
invisible to the server process; a schema-aware ``mcp/config.py`` has nowhere else to
read this from).

Releases (issue 179). ``run_import`` picks one of three paths, in this order:

1. The install has a release state (``<state>/releases/state.json``, beside the legacy
   cursor): every held release is updated by ``consumer.releases.update.update_releases``,
   and never by the single-release updater (which would refuse with EMB-97 anyway).
2. It has the single-release cursor, a legacy cursor it can adopt, or stores holding data
   no unfinished release add accounts for: today's ``updater.update`` path, unchanged, then
   the ``release`` and ``filename`` payload indexes (on every run: both are idempotent).
3. Neither: a fresh install. The chosen releases (every offered one unless the caller
   chose) are added with ``consumer.releases.add.add_release``; the index's current
   release follows the current release, the others are pinned.

Every path then prunes the migrate backups that are past keeping. A release path returns
what each release did, the proposals for the caller to queue, and each failure's card; the
legacy path returns the updater's own result.
"""

import functools
import os
import sys
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

from consumer import (
    env_file,
    lexical_index,
    release_client,
    restore_ops,
    state_paths,
    updater,
    writers,
)
from consumer.cursor_store import read_cursor
from consumer.fetcher import HttpFetcher
from consumer.releases import state as release_state
from embeddington.apply import schema_names
from embeddington.errors import ChecksumError, EmbeddingtonError, SchemaVersionError
from installer import pending_adds
from installer.engine import display
from installer.errors import SetupError, anchor

QDRANT_URL = "http://localhost:6333"
ARANGO_URL = "http://localhost:8529"
COLLECTION = "technology"
ARANGO_DB = "technology_kg"

KG_SCHEMA_ENV_KEY = "EMBEDDINGTON_KG_SCHEMA"
LEGACY_RELEASES_ENV_KEY = "EMBEDDINGTON_LEGACY_RELEASES"
RETIRES_ON_FILE = "legacy_retires_on"  # beside the legacy cursor; consumer.updater writes it


def installed_kg_schema(consumer_dir):
    """The kg_schema this install's local Arango collections are currently named for.

    Args:
        consumer_dir: The clone's ``consumer/`` directory.

    Returns:
        The persisted value from ``consumer/.env``, or ``None`` when absent -- which
        ``schema_names.resolve_schema_names`` treats identically to ``"v2"``.
    """
    return env_file.read_key(Path(consumer_dir) / ".env", KG_SCHEMA_ENV_KEY)


def _persist_kg_schema(repo_root, kg_schema):
    """Best-effort: record the now-active schema where the NEXT run and the MCP see it.

    Writes ``EMBEDDINGTON_KG_SCHEMA`` to both ``consumer/.env`` (read back by
    ``installed_kg_schema`` before the next run's writer is built) and ``mcp/.env``
    (the installed MCP server's only general-purpose env source -- see the module
    docstring). Each file is attempted independently, so one failing does not stop
    the other. Never fatal -- a successful data update must not fail (or look like it
    failed) over a bookkeeping write.

    Called from inside ``restore_ops.make_baseline_importer``'s importer, at the
    moment a restore lands -- not after ``updater.update()`` returns (see the module
    docstring for why that was too late).

    Args:
        repo_root: The clone root (``consumer/`` and ``mcp/`` live beneath it).
        kg_schema: The value to persist (a baseline entry's ``kg_schema``, or "v2").
    """
    repo_root = Path(repo_root)
    for env_path in (repo_root / "consumer" / ".env", repo_root / "mcp" / ".env"):
        try:
            env_file.set_key(env_path, KG_SCHEMA_ENV_KEY, kg_schema)
        except OSError as exc:
            print(
                f"warning: could not record {KG_SCHEMA_ENV_KEY}={kg_schema} in "
                f"{env_path} ({exc}). The next update run re-derives it from the "
                "manifest, so this is not itself a failure.",
                file=sys.stderr,
            )


def persist_legacy_releases(repo_root, held):
    """Best-effort: tell the MCP whether this install holds per-release data.

    Once an install holds releases, every release's data carries its own release tag, so no
    release is legacy: ``EMBEDDINGTON_LEGACY_RELEASES=`` (empty, which the MCP reads as "none")
    goes into ``mcp/.env``. A single-release install again (after an undo) has the key
    removed, so the MCP's default (``zurich``) applies. Never fatal, like
    ``_persist_kg_schema``.

    Args:
        repo_root: The clone root.
        held: True when the install now holds releases.
    """
    env_path = Path(repo_root) / "mcp" / ".env"
    try:
        if held:
            env_file.set_key(env_path, LEGACY_RELEASES_ENV_KEY, "")
        else:
            env_file.remove_key(env_path, LEGACY_RELEASES_ENV_KEY)
    except OSError as exc:
        print(
            f"warning: could not update {LEGACY_RELEASES_ENV_KEY} in {env_path} ({exc}). "
            "Restart the Claude tools after fixing it so searches scope releases right.",
            file=sys.stderr,
        )


def legacy_retires_on(env=None, home=None):
    """The date the single-release feed stops updating, as its last manifest said, or None.

    ``consumer.updater`` saves the manifest's ``retires_on`` beside the legacy cursor (and
    removes the file when the manifest stops saying it).

    Args:
        env: Environment mapping (default: os.environ).
        home: Home directory (default: Path.home()).

    Returns:
        ``"YYYY-MM-DD"``, or None when there is no such file or it can't be read.
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    path = state_paths.default_cursor_path(env, home).parent / RETIRES_ON_FILE
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def _production_wiring(repo_root, password, repo):
    """Build the exact objects consumer/cli.py's _cmd_update builds.

    The Arango writer is schema-aware: its entities/relationships collections are
    resolved from this install's PERSISTED ``kg_schema`` (see ``installed_kg_schema``),
    not hardcoded to v2 -- a diff applied after a v3 re-baseline must land in
    ``entities_v3``/``relationships_v3``, not the (about to be dropped) v2 pair.
    """
    rc = release_client.ReleaseClient(HttpFetcher(), repo=repo)
    qdrant = writers.QdrantConsumerWriter.connect(QDRANT_URL, COLLECTION)
    names = schema_names.resolve_schema_names(installed_kg_schema(Path(repo_root) / "consumer"))
    arango = writers.ArangoConsumerWriter.connect(
        ARANGO_URL,
        ARANGO_DB,
        "root",
        password,
        entities=names["entities"],
        relationships=names["relationships"],
    )
    return rc, qdrant, arango


def run_import(
    console,
    repo_root,
    password,
    *,
    repo="whiffernet/embeddington",
    force_baseline=False,
    env=None,
    home=None,
    cwd=None,
    update_fn=None,
    wiring_fn=None,
    releases=None,
    choose_releases=None,
    release_wiring_fn=None,
    index_fn=None,
    now=None,
):
    """Bring the stores current, by the path this install needs (see the module docstring).

    Args:
        console: rich Console (spinner, and what each release step says).
        repo_root: the clone root (anchors legacy-cursor adoption; its ``consumer/.env`` and
            ``mcp/.env`` record the KG schema and that releases are held).
        password: the local Arango root password (from stack.read_password).
        repo: GitHub owner/name for the single-release feed's Releases.
        force_baseline: forwarded verbatim to updater.update (the legacy path only). On an
            install with a release state it is refused (EMB-97) before anything is done.
        env: environment mapping (default: os.environ).
        home: home directory (default: Path.home()).
        cwd: current working directory (default: Path.cwd()).
        update_fn: test seam for updater.update (default: production updater).
        wiring_fn: test seam for building the legacy stores (default: production wiring).
        releases: a fresh install's releases, ``"all"`` or names joined by commas (the
            install plan's ``releases`` answer); wins over ``choose_releases``.
        choose_releases: called with the release index on a fresh install, before anything
            is added, to return the names to add (the wizard's picker). Default: every
            offered release.
        release_wiring_fn: test seam returning the release engine's wiring
            (``release_changes.Wiring``); default: ``release_changes.connect``, which reads
            the release index. When ``wiring_fn`` replaces the production stores and this
            is not given, only the single-release path runs (no release routing, no
            pruning), exactly as before releases existed.
        index_fn: the legacy path's ``release`` and ``filename`` payload-index step, run
            after every legacy run, up to date or not. Default: the production stores' when
            the production wiring is used, and none when ``wiring_fn`` replaces it.
        now: returns the current time as an ISO string (default: the clock, UTC).

    Returns:
        On the legacy path, the updater.update result dict with keys: mode, applied, cursor,
        baseline, adopted_from; with releases wired, also ``retires_on`` (the date the
        single-release feed stops updating, or None; see `legacy_retires_on`). On a release
        path, the same keys (``mode`` is ``"releases"``, ``cursor`` None) plus ``releases``:
        ``outcomes`` (one dict per release: ``release``, ``outcome``, ``applied``,
        ``incomplete``, ``mode``, ``repeats`` and ``card``, the SetupError of a failed one,
        which names the release; on a fresh install its fix is the release's add command),
        ``proposals`` (``kind``, ``release``, ``why``, for the caller to queue), ``warnings``
        (sentences), ``pruned`` (one line per migrate backup removed) and, on a fresh
        install, ``chosen`` (the releases it tried, in the order it tried them).

    Raises:
        SetupError: Legacy path: EMB-41 network, EMB-42 checksum, EMB-43 guard refusal (the
            guard's own message is preserved), EMB-45 any other updater error. Release
            paths: the card of what stopped the whole run (``force_baseline`` was given, the
            release index couldn't be read, another change holds the install, a migrate is
            unfinished, the state is damaged), or, when a fresh install added none of its
            releases, the card of the first one it tried, naming it, with the others' cards in
            its ``other_cards``.
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    cwd = Path.cwd() if cwd is None else Path(cwd)
    update_fn = updater.update if update_fn is None else update_fn
    now = _utc_now if now is None else now

    cursor = state_paths.default_cursor_path(env, home)
    work_dir = state_paths.default_work_dir(env, home)
    legacy = state_paths.legacy_cursor_candidates(cwd, home)
    state_dir = cursor.parent
    releases_wired = release_wiring_fn is not None or wiring_fn is None
    if release_wiring_fn is None:
        release_wiring_fn = functools.partial(_production_release_wiring, repo_root, env, home)

    if releases_wired and release_state.state_path(state_dir).exists():
        if force_baseline:  # never an ordinary update in its place (R86)
            from installer.engine import release_cards

            raise release_cards.force_baseline_refused()
        result = _update_releases(console, repo_root, state_dir, release_wiring_fn, now)
        result["releases"]["pruned"] = _prune(state_dir, now)
        return result

    if wiring_fn is None:
        rc, qdrant, arango = _production_wiring(repo_root, password, repo)
        importer = restore_ops.make_baseline_importer(
            rc,
            work_dir,
            QDRANT_URL,
            COLLECTION,
            ARANGO_URL,
            ARANGO_DB,
            "root",
            password,
            arango_writer=arango,
            persist_kg_schema=lambda schema: _persist_kg_schema(repo_root, schema),
        )
        if index_fn is None:
            index_fn = _ensure_payload_indexes
    else:
        rc, qdrant, arango, importer = wiring_fn(repo_root, password, repo)

    if (
        releases_wired
        and not (cursor.exists() or _adoptable(legacy))
        and _fresh(qdrant, arango, state_dir)
    ):
        result = _fresh_install(
            console, repo_root, state_dir, release_wiring_fn, now, releases, choose_releases
        )
        result["releases"]["pruned"] = _prune(state_dir, now)
        return result

    result = _legacy_update(
        console, rc, qdrant, arango, cursor, work_dir, importer, legacy, force_baseline, update_fn
    )
    if index_fn is not None:  # every run, up to date or not (R82): both PUTs are idempotent
        try:
            index_fn()
        except lexical_index.LexicalIndexError as exc:
            console.print(
                "[yellow]Ensuring the release and filename search indexes failed "
                f"({type(exc).__name__}); searches still work, perhaps more slowly, and the "
                "next update tries again.[/yellow]"
            )
    if releases_wired:
        for line in _prune(state_dir, now):
            display.say(console, line)
        result = {**result, "retires_on": legacy_retires_on(env, home)}
    return result


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _adoptable(candidates):
    """Whether any pre-v0.2 cursor file holds a cursor the legacy updater would adopt."""
    return any(read_cursor(path) for path in candidates)


def _fresh(qdrant, arango, state_dir):
    """Whether the stores are a fresh install's: empty, or holding an unfinished release add.

    Stores that can't be counted are not called fresh: the single-release updater's own
    guard then decides, as it always has.
    """
    try:
        points, entities = qdrant.point_count(), arango.entity_count()
    except Exception:  # noqa: BLE001 - unreadable stores: today's path decides
        return False
    if not points and not entities:
        return True
    # A fresh install that stopped part way through a release's add: its data is there,
    # with its marker. Adding that release again clears it first.
    return bool(release_state.partial_releases_not_held(state_dir, None))


def _ensure_payload_indexes():
    """The legacy path's ``release`` and ``filename`` payload indexes on the local stores.

    Each is tried even when the other fails (R82).

    Raises:
        LexicalIndexError: After both were tried, when either failed (the first failure).
    """
    failed = []
    for ensure in (lexical_index.ensure_release_index, lexical_index.ensure_filename_index):
        try:
            ensure(QDRANT_URL, COLLECTION)
        except lexical_index.LexicalIndexError as exc:
            failed.append(exc)
    if failed:
        raise failed[0]


def _production_release_wiring(repo_root, env, home):
    """The release engine's wiring for this machine: ``release_changes.connect``."""
    from types import SimpleNamespace

    from installer.engine import release_changes

    return release_changes.connect(SimpleNamespace(repo_root=Path(repo_root), env=env, home=home))


def _prune(state_dir, now):
    """Prune the migrate backups past keeping; never fails the run.

    The backup a finished migrate's state names goes 14 days after the migrate
    (``prune_migrate_backup``); the ones no state names (the one an undo keeps, an orphan of
    a stopped migrate) 14 days after they were taken (``prune_unnamed_backups``).

    Returns:
        One line per backup removed, or one saying the prune couldn't run.
    """
    from consumer.releases import migrate

    lines = []
    try:
        if release_state.state_path(state_dir).exists():
            line = migrate.prune_migrate_backup(state_dir, now)
            if line:
                lines.append(line)
        lines.extend(migrate.prune_unnamed_backups(state_dir, now))
    except Exception as exc:  # noqa: BLE001 - housekeeping never fails an update
        lines.append(
            f"Old migrate backups weren't pruned this time ({type(exc).__name__}); the next "
            "update tries again."
        )
    return lines


def _named_card(name, err, *, how):
    """A failed release's card, naming the release (R81): it is journaled and shown alone.

    ``how`` is what failed. ``"update"``: the update of it (some of its diffs may have gone in
    first). ``"install"``: its add, in a fresh install that added nothing, so the cause's own
    fix (running the install again) stands. ``"add"``: its add, in a run that went on without
    it, so the release's add command is what to run (R88): it is the command to run again when
    the cause says to (``rerun``), and the step after the cause's own fix otherwise. The cause's
    own fix command (a report first, ``embeddington bundle``) is kept when it has one.
    """
    if how != "add":
        words = f"The update of {name} failed" if how == "update" else f"{name} wasn't added"
        return SetupError(
            err.code,
            f"{words}: {err.friendly}",
            err.fix,
            fix_command=err.fix_command,
            rerun=err.rerun,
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
    )


def _release_doc(state_dir, outcomes, proposals, warnings, *, work_dir, modes=None, adds=()):
    """The ``releases`` part of a release path's result (see `run_import`).

    A failed release in ``adds`` was being added, so its card says so (see `_named_card`);
    any other failed release was being updated.
    """
    from installer.engine import release_cards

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
        if card is not None:
            card = _named_card(o.release, card, how="add" if o.release in adds else "update")
        rows.append(
            {
                "release": o.release,
                "outcome": o.outcome,
                "applied": o.applied,
                "incomplete": o.incomplete,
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


def _engine_ops(console, wiring):
    """The adds' ops (narrated, so a long add says what it is doing) and the index ops."""
    from consumer.releases.add import AddOps
    from installer.engine import display, release_changes

    ops = wiring.add_ops or AddOps.real(wiring.endpoints)
    return release_changes.narrated_add_ops(lambda text: display.say(console, text), ops), ops


def _update_releases(console, repo_root, state_dir, release_wiring_fn, now):
    """Path 1: update every held release; nothing here asks anything.

    Then the releases an interrupted fresh install still had to add (R84) are added as the
    fresh install would have, without a proposal: a release that fails stays on the record
    for the next run, and one the feed no longer offers is taken off it, and said.
    """
    from consumer.releases.add import add_release
    from consumer.releases.update import update_releases
    from installer.engine import release_cards

    with release_cards.as_cards():
        wiring = release_wiring_fn()  # reads the release index: a failure is its feed card
    recorded = pending_adds.read(state_dir)
    narrated, ops = _engine_ops(console, wiring)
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
                add=functools.partial(add_release, ops=narrated),
                ops=ops,
            )
    outcomes, proposals, warnings = list(run.outcomes), list(run.proposals), list(run.warnings)
    adds = []
    if recorded:
        adds, more, notes = _add_still_to_add(console, repo_root, state_dir, wiring, now, recorded)
        outcomes += more
        warnings = notes + warnings
        proposals = [p for p in proposals if not (p.kind == "release-add" and p.release in adds)]
    doc = _release_doc(
        state_dir, outcomes, proposals, warnings, work_dir=wiring.work_dir, adds=adds
    )
    if any(row["mode"] for row in doc["outcomes"]):
        persist_legacy_releases(repo_root, True)
    return _release_result(doc)


def _add_still_to_add(console, repo_root, state_dir, wiring, now, recorded):
    """Add the recorded releases an interrupted fresh install did not hold yet (R84).

    Returns:
        (the releases tried, their outcomes, the notes to put first).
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
    order, outcomes, warnings, _modes = _add_chosen(
        console, repo_root, state_dir, wiring, now, chosen, partial
    )
    return order, outcomes, notes + warnings


_NO_LONGER_OFFERED = (
    "{name} was chosen when this install was set up, but the feed no longer offers it, so it "
    "wasn't added."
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
    if names is None:  # an earlier run's choice stands (R84): nobody is asked again
        names = [n for n in pending_adds.read(state_dir) if n in index.names()] or None
    if names is None:  # the picker asks a person: what it raises is theirs, not a card
        names = list(choose(index)) if choose is not None else index.names()
    names = names or index.names()
    order, outcomes, warnings, modes = _add_chosen(
        console, repo_root, state_dir, wiring, now, names, partial
    )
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
    doc = _release_doc(
        state_dir, outcomes, [], warnings, work_dir=wiring.work_dir, modes=modes, adds=order
    )
    doc["chosen"] = order
    return _release_result(doc)


def _add_chosen(console, repo_root, state_dir, wiring, now, chosen, partial):
    """Add ``chosen``, as a fresh install does, recording what is still to add as it goes.

    A release an earlier add left part of (``partial``) goes first, chosen or not (R85):
    until it is finished, no other release may be added beside its data, and a note says
    why it was added. The names still to add are recorded before the first add and after
    each one (R84), so an interrupted run's choice survives it. Each add that lands records
    the KG schema and that releases are held, where the next run and the MCP read them.

    Returns:
        (the order tried, the outcomes, the warnings, each added release's mode).

    Raises:
        SetupError: Another change holds the install, or a migrate is unfinished.
    """
    from consumer.releases import errors as rel
    from consumer.releases.add import add_release
    from consumer.releases.update import FOLLOW_CURRENT, ReleaseOutcome
    from installer.engine import display, release_cards, release_changes

    index = wiring.index
    unchosen = [n for n in partial if n not in chosen]
    order = partial + [n for n in chosen if n not in partial]
    narrated, _ops = _engine_ops(console, wiring)
    outcomes, warnings, modes = [], [], {}
    _record_still_to_add(state_dir, order, warnings)
    for name in order:
        entry = index.get(name)
        mode = FOLLOW_CURRENT if name == index.current else release_changes.PINNED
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
                ops=narrated,
            )
        except (rel.InstallBusy, rel.MigrateUnfinished) as exc:  # the whole install waits
            raise release_cards.release_error(exc) from exc
        except Exception as exc:  # noqa: BLE001 - one release failing stops only that one
            outcomes.append(ReleaseOutcome(name, "failed", 0, exc))
            continue
        modes[name] = mode
        outcomes.append(ReleaseOutcome(name, "added", result.diffs_applied))
        warnings.extend(w for w in result.warnings if w not in warnings)
        _record_still_to_add(state_dir, [n for n in order if n not in modes], warnings)
        _persist_kg_schema(repo_root, wiring.endpoints.kg_schema)
        persist_legacy_releases(repo_root, True)
    # Nothing is added beside an unfinished release, so one named here was finished.
    warnings[:0] = [_HALF_ADDED.format(name=n) for n in unchosen if n in modes]
    return order, outcomes, warnings, modes


def _legacy_update(
    console, rc, qdrant, arango, cursor, work_dir, importer, legacy, force_baseline, update_fn
):
    """Path 2: today's single-release update, its errors mapped to their EMB codes."""
    try:
        with console.status(
            "[cyan]Rolling the graph forward... first run pulls ~1 GB — the Dude abides.[/cyan]"
        ):
            return update_fn(
                rc,
                qdrant,
                arango,
                cursor,
                work_dir,
                importer,
                legacy_cursors=legacy,
                force_baseline=force_baseline,
                ensure_index=lambda: lexical_index.incremental_chunk_text_index(
                    QDRANT_URL, COLLECTION
                ),
            )
    except updater.BaselineRefused as exc:
        raise SetupError(
            "EMB-43",
            str(exc),
            "If this store is healthy, copy your old cursor into the state dir; to "
            "deliberately re-restore everything, re-run with --force-baseline.",
        )
    except ChecksumError as exc:
        raise SetupError(
            "EMB-42",
            f"A downloaded asset failed checksum verification: {exc}",
            "Re-run — a corrupted download re-fetches cleanly. If it repeats, open an issue.",
        )
    except SchemaVersionError as exc:
        raise SetupError(
            "EMB-45",
            f"The published data format is newer than this install understands: {exc}",
            "Run Update from this wizard (or re-run the install one-liner) — it pulls "
            "new code first, then the data update resumes.",
        )
    except (updater.BaselineRequired, EmbeddingtonError) as exc:
        raise SetupError(
            "EMB-45",
            f"The updater could not complete: {exc}",
            "Re-run the installer; if it repeats, run `embeddington-consume update` "
            "directly for the full error; what it means is at "
            f"{anchor('EMB-45')}",
        )
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise SetupError(
            "EMB-41",
            f"A download failed: {exc}",
            "Check your connection and re-run — downloads resume/retry cleanly.",
        )
    except Exception as exc:
        raise SetupError(
            "EMB-45",
            f"The updater could not complete: {exc}",
            "Re-run the installer (imports are idempotent) — if the stores were mid-recovery "
            "after a restart this clears on a second try. If it repeats, run "
            "`embeddington-consume update` directly for the full error.",
        )


def proof_of_life(point_count, entity_count):
    """One real query against each store; EMB-44 if either is empty or unqueryable.

    Args:
        point_count: A callable that returns the number of vectors in Qdrant.
        entity_count: A callable that returns the number of entities in Arango.

    Returns:
        A tuple (point_count, entity_count) if both calls succeed and are nonzero.

    Raises:
        SetupError: EMB-44 if either counter is zero or if either raises an exception.

    Note:
        The counters are called wrapped: the real ``entity_count()`` raises on any
        non-absence Arango failure (401/500/503 — e.g. WAL recovery right after
        compose up), and an unwrapped call would crash the wizard with a traceback
        at its moment of triumph.
    """
    try:
        points, entities = point_count(), entity_count()
    except Exception as exc:
        raise SetupError(
            "EMB-44",
            f"Post-import verification could not query the stores: {exc}",
            "Give the containers a few seconds to settle and re-run "
            "`embeddington-setup --check`; if it persists, check "
            "`docker compose logs` in consumer/.",
        )
    if points <= 0 or entities <= 0:
        raise SetupError(
            "EMB-44",
            f"Post-import verification found {points} vectors and {entities} entities — "
            "at least one store looks empty.",
            "Re-run the installer (imports are idempotent). If it repeats, run "
            "`embeddington-consume update --force-baseline` for a clean restore.",
        )
    return points, entities
