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
legacy path returns the updater's own result. Paths 1 and 3 live in
``installer.release_import``; the routing and path 2 live here.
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
from installer.engine import display
from installer.errors import SetupError, anchor

QDRANT_URL = "http://127.0.0.1:6333"
ARANGO_URL = "http://127.0.0.1:8529"
COLLECTION = "technology"
ARANGO_DB = "technology_kg"

KG_SCHEMA_ENV_KEY = "EMBEDDINGTON_KG_SCHEMA"
LEGACY_RELEASES_ENV_KEY = "EMBEDDINGTON_LEGACY_RELEASES"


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
        except (OSError, UnicodeDecodeError) as exc:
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
    except (OSError, UnicodeDecodeError) as exc:
        print(
            f"warning: could not update {LEGACY_RELEASES_ENV_KEY} in {env_path} ({exc}). "
            "Once it is fixed, the Claude tools pick it up on their next search, with no restart.",
            file=sys.stderr,
        )


def legacy_retires_on(env=None, home=None):
    """The date the single-release feed stops updating, or None with no install to tell.

    ``consumer.updater`` saves the manifest's ``retires_on`` beside the legacy cursor (and
    removes the file when the manifest stops saying it). An install that has the cursor but
    no saved date gets ``updater.LEGACY_FEED_RETIRES_ON``. The caller rules out a release
    install, whose files these can outlive.

    Args:
        env: Environment mapping (default: os.environ).
        home: Home directory (default: Path.home()).

    Returns:
        ``"YYYY-MM-DD"``: the saved date, else the built-in one when there is a legacy
        cursor, else None.
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    cursor = state_paths.default_cursor_path(env, home)
    try:
        value = (cursor.parent / updater.RETIRES_ON_FILE).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):  # ValueError: a file that isn't valid UTF-8
        value = ""
    return value or (updater.LEGACY_FEED_RETIRES_ON if cursor.exists() else None)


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
    refill=False,
    second_try=False,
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
        refill: on an install that holds releases, download one again whose data is gone from
            the stores. Only for a run a person asked for; otherwise that release fails with
            EMB-44, and its re-add is proposed.
        second_try: on an install that holds releases, this run already imported once and
            recorded each release's outcome, so the same failure isn't counted as one more run.

    Returns:
        On the legacy path, the updater.update result dict with keys: mode, applied, cursor,
        baseline, adopted_from; with releases wired, also ``retires_on`` (the date the
        single-release feed stops updating, or None; see `legacy_retires_on`). On a release
        path, the same keys (``mode`` is ``"releases"``, ``cursor`` None) plus ``releases``:
        ``outcomes`` (one dict per release: ``release``, ``outcome``, ``applied``,
        ``incomplete``, ``emptied`` (its data is gone, and this run didn't bring it back),
        ``not_ready`` (a store couldn't answer, before anything was done for the release),
        ``mode``, ``repeats`` and ``card``, the SetupError of a failed one,
        which names the release; on a fresh install its fix is the release's add command),
        ``proposals`` (``kind``, ``release``, ``why``, for the caller to queue), ``warnings``
        (sentences), ``pruned`` (one line per migrate backup removed) and, on a fresh
        install, ``chosen`` (the releases it tried, in the order it tried them), on any other
        ``still_to_add`` (the ones a stopped or part-failed install had left to add).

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
        from installer import release_import

        result = release_import._update_releases(
            console, repo_root, state_dir, release_wiring_fn, now, refill, second_try
        )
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
        from installer import release_import

        result = release_import._fresh_install(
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


def emptied_releases(state_dir, qdrant, arango):
    """The held releases whose data is gone from the stores (`consumer.releases.stores.emptied`).

    A release whose add or drop didn't finish isn't among them: it has a card of its own.

    Args:
        state_dir: The install's state directory.
        qdrant: The Qdrant writer.
        arango: The Arango writer.

    Returns:
        Their names, sorted; none when the install holds no release, and none when its state
        can't be read or a migrate or an undo of it didn't finish: those have cards of their own
        too, and go first.

    Raises:
        Exception: What a store raises that can't tell.
    """
    from consumer.releases import stores

    try:
        current = release_state.load(state_dir)
    except release_state.ReleaseStateError:
        return ()
    if release_state.migrate_unfinished(current) or release_state.undo_unfinished(current):
        return ()
    return tuple(
        name
        for name in sorted(current.held if current is not None else ())
        if not release_state.restoring_path(state_dir, name).exists()
        and stores.emptied(qdrant, arango, name)
    )


def release_troubles(state_dir, emptied):
    """What is wrong with each held release, for the proof of life.

    Args:
        state_dir: The install's state directory.
        emptied: A callable that returns the held releases whose data is gone.

    Returns:
        The `release_health.Trouble` of each held release that isn't whole; None for a
        single-release install, which holds none.

    Raises:
        Exception: What a store raises that can't tell.
    """
    from installer.engine import release_health

    if not release_state.state_path(state_dir).exists():
        return None
    try:
        current = release_state.load(state_dir)
    except release_state.ReleaseStateError:
        return ()
    gone = emptied()
    return release_health.read(state_dir, current).troubles(gone)


def proof_of_life(point_count, entity_count, troubles=None, *, reported=()):
    """One real query against each store; EMB-44 if either is empty or unqueryable.

    With several releases held, one of them can be gone while no store is empty, so an install
    that holds releases is asked after each of them too. One whose add or drop stopped is
    incomplete, whatever its stores count.

    Args:
        point_count: A callable that returns the number of vectors in Qdrant.
        entity_count: A callable that returns the number of entities in Arango.
        troubles: A callable that returns what is wrong with the held releases
            (`release_troubles`), or None for an install that holds the single-release corpus.
        reported: The releases that the run already has a card for. They don't fail the
            proof again, nor does a store that is empty because of them.

    Returns:
        A tuple (point_count, entity_count) if every call succeeds and nothing is missing that
        isn't reported.

    Raises:
        SetupError: EMB-44 if either counter is zero, if a release is gone or incomplete, or if a
            store raises an exception. Only a single-release install is told to restore its
            baseline by force: an install that holds releases refuses that.

    Note:
        The counters are called wrapped: the real ``entity_count()`` raises on any
        non-absence Arango failure (401/500/503 — e.g. WAL recovery right after
        compose up), and an unwrapped call would crash the wizard with a traceback
        at its moment of triumph.
    """
    try:
        points, entities = point_count(), entity_count()
        found = troubles() if troubles is not None else None
    except Exception as exc:
        raise SetupError(
            "EMB-44",
            f"Post-import verification could not query the stores: {exc}",
            "Give the containers a few seconds to settle and re-run "
            "`embeddington-setup --check`; if it persists, check "
            "`docker compose logs` in consumer/.",
            repair=True,
        )
    news = [t for t in found or () if t.release not in reported]
    if news:
        from installer.engine import release_cards

        raise release_cards.not_whole(news)
    if (points <= 0 or entities <= 0) and not reported:
        empty = (
            f"Post-import verification found {points} vectors and {entities} entities — "
            "at least one store looks empty."
        )
        if found is None:
            raise SetupError(
                "EMB-44",
                empty,
                "Re-run the installer (imports are idempotent). If it repeats, run "
                "`embeddington-consume update --force-baseline` for a clean restore.",
            )
        raise SetupError(
            "EMB-44",
            empty,
            "See which releases this install holds, and which ones you can add: "
            "embeddington releases list",
            fix_command="embeddington releases list",
        )
    return points, entities
