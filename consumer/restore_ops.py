"""Real restore adapters for the consumer baseline import (the heavy IO half of Plan 3b).

These turn a downloaded baseline into a live local stack:
  * ``decompress`` — ``.tar.zst`` -> extracted dir, plain ``.zst`` -> decompressed file
    (uses the ``zstandard`` lib, so no ``zstd`` CLI is required).
  * ``restore_qdrant_snapshot`` — recovers a Qdrant snapshot via the upload API.
  * ``restore_arango_dump`` — ``arangorestore`` into the local Arango (creates the db).
    The dump directory is restored as-is: arangorestore names collections however the
    dump's SOURCE database named them, so a v3 baseline's dump already contains
    ``entities_v3``/``relationships_v3`` -- this function needs no schema parameter.
  * ``ensure_view_analyzers`` — creates the custom ArangoSearch analyzers the dump's
    search views name (arangodump can't carry them), before ``restore_arango_dump``.
  * ``ensure_named_graph`` — creates the baseline's named graph over its resolved
    entities/relationships collections (arangodump can't carry named-graph
    definitions, but embeddington's traversal tools require one).
  * ``drop_old_schema_collections`` — after a successful restore onto a NEW schema
    generation, removes the previous generation's now-orphaned collections/graph so
    an install never carries two full copies of the KG side by side.
  * ``snapshot_qdrant_collection`` / ``dump_arango_database`` — the backup half, the twins
    of the two restores: a Qdrant snapshot downloaded and checked against the checksum
    Qdrant reports, and a one-shot ``arangodump`` run as the calling user.
  * ``drop_search_view`` and ``collection_counts`` — drop one ArangoSearch view, and count
    the documents of the named collections a database holds.
  * ``make_baseline_importer`` — composes the above (plus ``lexical_index``'s warm-up)
    into the ``baseline_importer`` callable that ``consumer.updater.update`` invokes
    on a fresh install, resolving every name from the baseline entry's ``kg_schema``
    field via ``embeddington.apply.schema_names``.

System dependencies (a consumer already has these to run the stack): ``docker`` for
``arangorestore`` and ``arangodump``, and ``curl`` for the streamed (large) Qdrant snapshot
upload.
"""

import hashlib
import json
import os
import re
import subprocess
import tarfile
from pathlib import Path
from urllib.parse import quote

import httpx
import zstandard

from consumer import lexical_index, qdrant_key, writers
from consumer.baseline_import import GRAPH_NAME, import_baseline
from embeddington.apply import schema_names
from embeddington.errors import EmbeddingtonError
from embeddington.format import bundle

# Arango image used for the one-shot arangorestore — pin to the consumer stack's version.
ARANGO_IMAGE = "arangodb/arangodb:3.12.4"


def decompress(path):
    """Decompress a ``.zst`` file or extract a ``.tar.zst`` archive.

    Args:
        path: Path to a ``.zst`` (-> decompressed file) or ``.tar.zst`` (-> dir).

    Returns:
        The path (str) to the decompressed file, or the extracted directory.
    """
    path = Path(path)
    dctx = zstandard.ZstdDecompressor()
    if path.name.endswith(".tar.zst"):
        tar_path = path.with_suffix("")  # drop ".zst" -> ".tar"
        with open(path, "rb") as src, open(tar_path, "wb") as dst:
            dctx.copy_stream(src, dst)
        out_dir = path.parent / (path.name[: -len(".tar.zst")] + "-dump")
        if out_dir.exists():
            subprocess.run(["rm", "-rf", str(out_dir)], check=True)
        out_dir.mkdir(parents=True)
        with tarfile.open(tar_path) as tf:
            tf.extractall(out_dir, filter="data")  # reject unsafe members/paths
        # arangodump output may sit one level down; return the dir that holds the dump.
        inner = [p for p in out_dir.iterdir() if p.is_dir()]
        return str(inner[0] if len(inner) == 1 else out_dir)
    out = path.with_suffix("")  # drop ".zst"
    with open(path, "rb") as src, open(out, "wb") as dst:
        dctx.copy_stream(src, dst)
    return str(out)


def restore_qdrant_snapshot(qdrant_url, collection, snapshot_path):
    """Recover a Qdrant snapshot into ``collection`` via the upload API (creates it).

    Uses ``curl`` to stream the (large) snapshot file as multipart form data, so the
    whole snapshot is never buffered in memory. Qdrant's key goes in on stdin: any user of
    this computer can read a running command's arguments.

    Args:
        qdrant_url: Base URL of the local Qdrant (e.g. http://localhost:6333).
        collection: Target collection name.
        snapshot_path: Path to the decompressed ``.snapshot`` file.
    """
    # curl's config file escapes a quote and a backslash the way JSON does.
    config = "".join(
        f"header = {json.dumps(f'{name}: {value}', ensure_ascii=False)}\n"
        for name, value in qdrant_key.headers(qdrant_url).items()
    )
    subprocess.run(
        [
            "curl",
            "-fsS",
            *(["--config", "-"] if config else []),
            "-X",
            "POST",
            f"{qdrant_url}/collections/{collection}/snapshots/upload?priority=snapshot",
            "-H",
            "Content-Type:multipart/form-data",
            "-F",
            f"snapshot=@{snapshot_path}",
        ],
        input=config.encode() or None,
        check=True,
        capture_output=True,
    )


def restore_qdrant_bundle(qdrant_url, collection, bundle_path, coll_cfg):
    """Restore a full-export baseline: DROP and recreate the collection from the
    manifest's config, then stream-upsert every point record. Never buffers the
    bundle; skips the header and non-point records defensively.

    The drop is what makes this a baseline rather than a bulk upsert. Without
    it a baseline applied to an existing install adds its points beside the
    ones already stored, leaving two generations of every document live.

    Args:
        qdrant_url: Base URL of the local Qdrant (e.g. http://localhost:6333).
        collection: Target collection name.
        bundle_path: Path to the (still-compressed) ``.jsonl.zst`` export bundle.
        coll_cfg: The manifest's ``qdrant_collection`` dict (size/distance/hnsw_*).
    """
    writer = writers.QdrantConsumerWriter.connect(qdrant_url, collection)
    # REPLACE, not merge. A baseline is a complete statement of the corpus, so
    # applying one into a populated install must not leave the previous
    # generation beside it -- create_collection is a no-op when the collection
    # exists, which would do exactly that.
    writer.recreate_collection(
        size=coll_cfg["size"],
        distance=coll_cfg["distance"],
        hnsw_m=coll_cfg["hnsw_m"],
        hnsw_ef_construct=coll_cfg["hnsw_ef_construct"],
    )
    writer.upsert_points(
        (r["id"], r["vector"], r["payload"])
        for r in bundle.read_bundle(bundle_path)
        if r.get("kind") == "point" and r.get("op") == "upsert"
    )


REDACTED = "***"


def _tool_config(password):
    """The configuration an ArangoDB client tool reads its password from.

    It stands in for the one in the image, so it also says where the tool's messages go.

    Args:
        password: The ArangoDB password; may be empty.

    Returns:
        The configuration file's text.

    Raises:
        RuntimeError: The password can't be written in one: spaces at its ends are dropped,
            and a line break ends it.
    """
    if password != password.strip() or any(c in password for c in "\r\n\0"):
        raise RuntimeError(
            "ArangoDB's tools can't be given this password: it starts or ends with a space, or "
            "holds a line break. Change it, in ArangoDB and in consumer/.env."
        )
    # `+` is stderr, and below `warning` are lines of progress, which don't explain a failure.
    # `@NAME@` would be replaced by an environment variable; `@@` is one `@`.
    escaped = password.replace("@", "@@")
    return f"[log]\noutput = +\nlevel = warning\n\n[server]\npassword = {escaped}\n"


def _run_without_leaking_secrets(cmd, *, password):
    """Run an ArangoDB client tool that reads its password from its input.

    A command line shows in the process list for as long as the tool runs, and what
    `docker run -e` sets shows in `docker inspect`. Its input shows in neither, and leaves no
    file behind.

    `subprocess.run(check=True)` raises CalledProcessError, whose string holds the whole
    command. The installer puts an unexpected exception's text into EMB-45, and the nightly
    job writes that into a log. So a failure raises our own error, with the tool's reason in
    it and any password it repeats taken out.

    Args:
        cmd: argv list to execute; its tool has to be run with ``_CONFIG_FROM_INPUT``.
        password: The ArangoDB password.

    Raises:
        RuntimeError: on a non-zero exit, or for a password the tool would misread.
    """
    config = _tool_config(password)
    result = subprocess.run(cmd, input=config.encode(), capture_output=True)
    if result.returncode == 0:
        return result

    reason = (result.stderr or b"").decode("utf-8", errors="replace").strip()
    if password:
        for secret in (password.replace("@", "@@"), password):  # the longer one first
            reason = reason.replace(secret, REDACTED)
    detail = f": {reason}" if reason else ""
    raise RuntimeError(f"{cmd[0]} exited {result.returncode} running {' '.join(cmd)}{detail}")


# What `docker run` and the tool in it need for `_run_without_leaking_secrets`.
_PASS_INPUT = "-i"
_CONFIG_FROM_INPUT = ("--configuration", "/dev/stdin")


def restore_arango_dump(
    arango_url, db, username, password, dump_dir, image=ARANGO_IMAGE, import_data=True
):
    """arangorestore a dump into the local Arango database (creating it if needed).

    Runs a one-shot ``arangorestore`` from the pinned Arango image on the host network,
    so it works against the published 8529 port without a persistent helper container.

    It replaces: a collection the dump holds is dropped and made again. A baseline is the
    whole graph, so what an older one left must not stay beside it. ``--overwrite true`` is
    the tool's default too, and is passed so that this doesn't hang on a default.

    Args:
        arango_url: Base URL of the local Arango (e.g. http://localhost:8529).
        db: Target database name (created via ``--create-database``).
        username/password: Arango credentials (the stack root user).
        dump_dir: Host path to the arangodump output directory.
        image: Arango image providing ``arangorestore`` (pinned to the stack version).
        import_data: When False, restore structure only (collections, views, analyzers)
            and no documents (``--import-data false``).

    Raises:
        RuntimeError: arangorestore exited non-zero, or it can't be given this password; the
            message carries no password.
    """
    host = arango_url.replace("http://", "").replace("https://", "")
    data_flags = [] if import_data else ["--import-data", "false"]
    _run_without_leaking_secrets(
        [
            "docker",
            "run",
            "--rm",
            _PASS_INPUT,
            "--network",
            "host",
            "-v",
            f"{Path(dump_dir).resolve()}:/dump:ro",
            image,
            "arangorestore",
            *_CONFIG_FROM_INPUT,
            "--server.endpoint",
            f"tcp://{host}",
            "--server.username",
            username,
            "--server.database",
            db,
            "--create-database",
            "true",
            "--overwrite",
            "true",
            *data_flags,
            "--input-directory",
            "/dump",
        ],
        password=password,
    )


def dump_arango_database(arango_url, db, username, password, dest_dir, image=ARANGO_IMAGE):
    """arangodump one database into ``dest_dir``: the twin of ``restore_arango_dump``.

    Runs a one-shot ``arangodump`` from the pinned Arango image on the host network. The
    container runs as the calling user, so the dump's files are that user's to read and later
    delete (the image's default user is root). ``dest_dir`` is made here before the container
    starts, for the same reason. arangodump 3.12 gzips each collection's data file.

    Args:
        arango_url: Base URL of the local Arango (e.g. http://localhost:8529).
        db: The database to dump.
        username/password: Arango credentials (the stack root user).
        dest_dir: Host directory the dump is written into; created if missing, and
            overwritten if it already holds a dump.
        image: Arango image providing ``arangodump`` (pinned to the stack version).

    Returns:
        ``dest_dir``, as a Path.

    Raises:
        RuntimeError: arangodump exited non-zero, or it can't be given this password; the
            message carries no password.
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    host = arango_url.replace("http://", "").replace("https://", "")
    _run_without_leaking_secrets(
        [
            "docker",
            "run",
            "--rm",
            _PASS_INPUT,
            "--network",
            "host",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "-v",
            f"{dest.resolve()}:/dump",
            image,
            "arangodump",
            *_CONFIG_FROM_INPUT,
            "--server.endpoint",
            f"tcp://{host}",
            "--server.username",
            username,
            "--server.database",
            db,
            "--output-directory",
            "/dump",
            "--overwrite",
            "true",
        ],
        password=password,
    )
    return dest


def ensure_view_analyzers(arango_url, db, username, password, dump_dir):
    """Create the custom ArangoSearch analyzers the dump's views need (issue #162).

    Custom analyzers live in Arango's ``_analyzers`` system collection, which
    ``arangodump`` does not export, and ``arangorestore`` does not create the ones a
    view's links name. A view restored without them rejects every query ("Unable to
    look up analyzer 'technology_kg::norm_en'"). Each dumped ``*.view.json`` lists the
    definitions its links use under ``links.<collection>.analyzerDefinitions``, so this
    creates every one the target database lacks. Built-ins (``identity``, ``text_en``)
    are always present and so are skipped. Run it BEFORE ``restore_arango_dump``.

    Args:
        arango_url: Base URL of the local Arango.
        db: Target database; created here if missing (the analyzers must exist
            before arangorestore builds the view's links).
        username/password: Arango credentials (the stack root user).
        dump_dir: The extracted arangodump directory.

    Returns:
        The names of the analyzers created (empty when the dump has no views or the
        database already has them all).
    """
    import json

    definitions = {}
    for view_file in sorted(Path(dump_dir).glob("*.view.json")):
        view = json.loads(view_file.read_text())
        for link in (view.get("links") or {}).values():
            for d in link.get("analyzerDefinitions") or []:
                # A "db::name" or "_system::name" reference is not ours to recreate.
                if "::" not in d["name"]:
                    definitions.setdefault(d["name"], d)
    if not definitions:
        return []

    client = writers.arango_client(arango_url)
    sys_db = client.db("_system", username=username, password=password)
    if not sys_db.has_database(db):
        sys_db.create_database(db)
    database = client.db(db, username=username, password=password)
    present = {a["name"].split("::")[-1] for a in database.analyzers()}
    created = []
    for name, d in definitions.items():
        if name in present:
            continue
        database.create_analyzer(
            name, d["type"], properties=d.get("properties"), features=d.get("features")
        )
        created.append(name)
    return created


def ensure_named_graph(
    arango_url,
    db,
    username,
    password,
    *,
    graph_name=GRAPH_NAME,
    entities="entities_v2",
    relationships="relationships_v2",
):
    """Create the named graph over the resolved collections, if absent (idempotent).

    arangodump does not carry named-graph definitions, but embeddington's traversal
    tools (kg_neighbors / kg_path) require one over the entities/relationships pair.

    Args:
        arango_url: Base URL of the local Arango.
        db: Database holding the entities/relationships collections.
        username/password: Arango credentials.
        graph_name: Name of the named graph to create (default: the pre-cutover v2
            graph name, byte-identical to today's behavior).
        entities: Name of the vertex collection (default: the pre-cutover v2 name).
        relationships: Name of the edge collection (default: the pre-cutover v2 name).
    """
    database = writers.arango_client(arango_url).db(db, username=username, password=password)
    if database.has_graph(graph_name):
        return
    graph = database.create_graph(graph_name)
    graph.create_edge_definition(
        edge_collection=relationships,
        from_vertex_collections=[entities],
        to_vertex_collections=[entities],
    )


def drop_old_schema_collections(arango_url, db, username, password, names):
    """Remove a previous KG schema generation's graph + collections (idempotent).

    Called once a restore has landed a NEW schema generation's collections and named
    graph successfully, so an install never carries two full copies of the KG side by
    side. Dropping in place -- rather than restoring into a fresh database and
    swapping -- is the simpler of the two options the existing restore code supports:
    ``restore_arango_dump`` always targets the SAME database by name, and every other
    ArangoDB-touching piece of the consumer/installer (writers, uninstall, doctor
    checks) already assumes one database, so a rename-and-swap would mean re-pointing
    all of them instead of one drop step here.

    Every deletion uses ``ignore_missing=True``: a second v3 restore in a row (a
    re-baseline after compaction, or ``--force-baseline``) finds nothing left of the
    old generation to drop, and that must be a silent no-op, not a failure.

    Args:
        arango_url: Base URL of the local Arango.
        db: Database holding the KG collections.
        username/password: Arango credentials.
        names: A resolved names dict (``schema_names.resolve_schema_names``'s shape)
            for the generation to REMOVE -- not the one just restored.
    """
    database = writers.arango_client(arango_url).db(db, username=username, password=password)
    # drop_collections=False: the collections are dropped explicitly below, by name
    # from `names`, rather than by whatever the graph definition happens to reference.
    database.delete_graph(names["graph"], ignore_missing=True, drop_collections=False)
    database.delete_collection(names["entities"], ignore_missing=True)
    database.delete_collection(names["relationships"], ignore_missing=True)


def drop_search_view(arango_url, db, username, password, view):
    """Drop one ArangoSearch view (idempotent; an absent view is a no-op).

    ``drop_old_schema_collections`` leaves a generation's search view in place. A view whose
    collections are gone indexes nothing, and a later structure restore of a dump that
    carries the same view must find its name free.

    Args:
        arango_url: Base URL of the local Arango.
        db: Database holding the view.
        username/password: Arango credentials.
        view: The view's name (``schema_names.resolve_schema_names(...)["search_view"]``).
    """
    database = writers.arango_client(arango_url).db(db, username=username, password=password)
    database.delete_view(view, ignore_missing=True)


def collection_counts(arango_url, db, username, password, names):
    """Count the documents of each named collection the database holds.

    Args:
        arango_url: Base URL of the local Arango.
        db: The database.
        username/password: Arango credentials.
        names: Collection names to look for; the ones the database lacks are left out.

    Returns:
        ``{name: document count}`` for every name in ``names`` the database holds, in the
        order of ``names``; empty when the database itself does not exist.

    Raises:
        ArangoServerError: Any failure that is not a genuine "not found".
    """
    from arango.exceptions import CollectionListError

    database = writers.arango_client(arango_url).db(db, username=username, password=password)
    try:
        present = {c["name"] for c in database.collections()}
    except CollectionListError as exc:
        if writers._is_absence(exc):
            return {}
        raise
    return {name: database.collection(name).count() for name in names if name in present}


def drop_database(arango_url, db, username, password):
    """Drop one whole Arango database (idempotent; an absent database is a no-op).

    A database is dropped through ``_system``, never through itself. Dropping ``_system`` is
    refused outright.

    Args:
        arango_url: Base URL of the local Arango.
        db: Name of the database to drop.
        username/password: Arango credentials (must be allowed to drop databases).

    Raises:
        ValueError: ``db`` is empty or ``_system``.
    """
    if not db or db == "_system":
        raise ValueError(f"refusing to drop database {db!r}")
    system = writers.arango_client(arango_url).db("_system", username=username, password=password)
    system.delete_database(db, ignore_missing=True)


def _restore_arango_with_analyzers(arango_url, db, username, password, dump_dir):
    """Create the views' custom analyzers, then arangorestore the dump."""
    created = ensure_view_analyzers(arango_url, db, username, password, dump_dir)
    if created:
        print(f"search analyzers created: {', '.join(created)}")
    restore_arango_dump(arango_url, db, username, password, dump_dir)


def make_baseline_importer(
    release_client,
    work_dir,
    qdrant_url,
    collection,
    arango_url,
    db,
    username,
    password,
    *,
    arango_writer=None,
    persist_kg_schema=None,
):
    """Build the ``baseline_importer`` callable that ``updater.update`` calls on first run.

    Composes download (checksum-verified by the release client) + decompress + restore +
    named-graph creation + the lexical-index warm-up into a single
    ``callable(baseline_entry) -> {"head_sha", "chunk_text_status"}`` via
    ``consumer.baseline_import.import_baseline``.

    ``updater.update`` calls this importer, then -- in the SAME call, without
    returning in between -- applies any diffs published after the restored baseline
    using the writers it was given up front (spec: ``consumer/updater.py``'s
    baseline-then-diffs fallthrough; this project does not modify that file). When a
    restore lands a NEW kg_schema generation, those trailing diffs must land in the
    NEW collections, not the ones the writer was originally constructed against --
    hence ``arango_writer``: if given, it is retargeted (``ArangoConsumerWriter.retarget``)
    to the resolved names the moment the restore succeeds, before anything else
    (including the old-schema drop) runs. ``persist_kg_schema``, if given, is called
    with the resolved kg_schema string (``"v2"``/``"v3"``) at that same point, so a
    later failure in the diff-apply loop can never leave the on-disk record behind
    what the stores actually hold.

    Args:
        release_client: See the other positional args below (unchanged).
        work_dir: Scratch directory for downloads.
        qdrant_url: Base URL of the local Qdrant.
        collection: Qdrant collection name.
        arango_url: Base URL of the local Arango.
        db: Arango database name.
        username: Arango username.
        password: Arango password.
        arango_writer: Optional ``ArangoConsumerWriter`` (or anything exposing
            ``.retarget(entities=, relationships=)``) to re-point at the resolved
            collections immediately after a successful restore -- the SAME instance
            ``updater.update``'s subsequent diff-apply loop uses. ``None`` (e.g. in a
            test that doesn't thread one through) skips this step.
        persist_kg_schema: Optional ``callable(kg_schema: str)`` invoked with the
            resolved kg_schema right after retargeting, before the old-schema drop.
            ``None`` skips this step.

    Returns:
        A callable taking one manifest baseline entry, restoring it locally, and
        returning the import result dict (see ``import_baseline``).
    """

    def _import(baseline_entry):
        # Per-format Qdrant restore (Task 5's manifest `format` field): a snapshot-format
        # entry decompresses then uploads via the snapshot API (transition-window default,
        # collection created implicitly); a bundle-format entry streams the compressed
        # export directly, creating the collection explicitly from its manifest config.
        if baseline_entry.get("format") == "bundle":
            restore_q = lambda p: restore_qdrant_bundle(  # noqa: E731
                qdrant_url, collection, p, baseline_entry["qdrant_collection"]
            )
        else:
            restore_q = lambda p: restore_qdrant_snapshot(  # noqa: E731
                qdrant_url, collection, decompress(p)
            )

        # kg_schema (Task 5's manifest field): absent -> v2, byte-identical to today.
        # `restore_arango_dump` needs no name of its own (the dump's own collection
        # names win, unconditionally); only the NAMED GRAPH must be told which
        # collections to define itself over, since arangodump can't carry it.
        names = schema_names.resolve_schema_names(baseline_entry.get("kg_schema"))

        result = import_baseline(
            baseline_entry,
            work_dir,
            download_asset=lambda tag, asset, dest, sha: release_client.download_asset(
                tag, asset, dest, sha
            ),
            decompress=decompress,
            restore_qdrant=restore_q,
            restore_arango=lambda dump: _restore_arango_with_analyzers(
                arango_url, db, username, password, dump
            ),
            ensure_graph=lambda: ensure_named_graph(
                arango_url,
                db,
                username,
                password,
                graph_name=names["graph"],
                entities=names["entities"],
                relationships=names["relationships"],
            ),
            ensure_lexical_index=lambda: lexical_index.ensure_chunk_text_index(
                qdrant_url, collection
            ),
        )

        # Retarget the writer `updater.update`'s own diff-apply loop is about to use
        # -- in this SAME call, right after this function returns -- BEFORE anything
        # else, including the old-schema drop below. Without this, a v3 baseline
        # followed by trailing diffs in one update() applies them through the
        # writer's ORIGINAL (pre-restore) collections, which the drop is about to
        # remove out from under it.
        if arango_writer is not None:
            arango_writer.retarget(entities=names["entities"], relationships=names["relationships"])
        # Persisted HERE, not after updater.update() returns: a failure anywhere in
        # the diff-apply loop that follows this function (in the same update() call)
        # would otherwise leave the on-disk record behind what the stores actually
        # hold, or -- because the diff loop is what would fail -- never record it at
        # all.
        if persist_kg_schema is not None:
            persist_kg_schema(baseline_entry.get("kg_schema") or "v2")

        # A successful restore onto anything other than v2 orphans the v2 collections
        # (the dump this run just restored never touches them) -- drop them so the
        # install doesn't carry two full copies of the KG. A same-generation restore
        # (kg_schema absent/"v2", the overwhelming common case pre-cutover) resolves
        # identically to `old_names` and this is skipped entirely.
        old_names = schema_names.resolve_schema_names("v2")
        if names != old_names:
            drop_old_schema_collections(arango_url, db, username, password, old_names)

        # import_baseline() stays a pure orchestrator (its own docstring's promise);
        # this is the IO layer, so the one visible trace an ordinary `update` run
        # leaves for the warm-up lives here, not threaded into updater.update's
        # structured receipt -- deliberately deferred (team-lead-confirmed):
        # updater.py is ~20 tightly-scenario-tested behaviors, not worth the
        # blast radius for a status ordinary callers can already see via this print.
        print(f"chunk_text index: {result['chunk_text_status']}")
        return result

    return _import


# --- the Qdrant snapshot taken before a migrate ---

SNAPSHOT_FILE = "qdrant.snapshot"  # the file name a snapshot is downloaded to
_SNAPSHOT_TIMEOUT = httpx.Timeout(3600.0, connect=30.0)  # a large collection snapshots slowly
_DOWNLOAD_CHUNK = 1 << 20
_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")


class SnapshotError(EmbeddingtonError):
    """A Qdrant snapshot could not be taken, downloaded or removed from the server.

    The message names the collection and the HTTP status, never the URL.
    """


class SnapshotChecksumError(SnapshotError):
    """A downloaded snapshot is not the file Qdrant says it wrote, or Qdrant gave no checksum."""


def _http_client(timeout):
    """Build the httpx client every snapshot request goes through.

    The sole seam: tests swap it for one over an ``httpx.MockTransport``.

    Args:
        timeout: The client's timeout.

    Returns:
        A fresh ``httpx.Client``.
    """
    return httpx.Client(timeout=timeout, auth=qdrant_key.sign)


def snapshot_qdrant_collection(qdrant_url, collection, dest_dir):
    """Snapshot a Qdrant collection, download it, check it, and delete it on the server.

    ``POST /collections/{collection}/snapshots?wait=true`` answers with the snapshot's
    ``{name, size, checksum, ...}``, where ``checksum`` is the sha256 of the snapshot file.
    The file is streamed to ``dest_dir/qdrant.snapshot`` (mode 0600, synced to disk) while
    its sha256 is worked out, and that must equal ``checksum``. The server's copy is deleted
    whether the download worked or not. The twin of ``restore_qdrant_snapshot``.

    Args:
        qdrant_url: Base URL of the local Qdrant (e.g. http://localhost:6333).
        collection: The collection to snapshot.
        dest_dir: Directory the snapshot is written into; created if missing.

    Returns:
        The path of the downloaded snapshot, ``dest_dir / SNAPSHOT_FILE``.

    Raises:
        SnapshotChecksumError: Qdrant reported no sha256, or the download does not match it.
            No file is left behind.
        SnapshotError: Qdrant refused the snapshot, the download, or the delete of its copy.
            No file is left behind.
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / SNAPSHOT_FILE
    base = f"{str(qdrant_url).rstrip('/')}/collections/{quote(collection, safe='')}/snapshots"
    with _http_client(_SNAPSHOT_TIMEOUT) as http:
        resp = http.post(base, params={"wait": "true"})
        if resp.status_code != 200:
            raise SnapshotError(
                f"Qdrant could not snapshot the collection {collection!r} (HTTP {resp.status_code})"
            )
        description = _snapshot_description(resp, collection)
        url = f"{base}/{quote(description['name'], safe='')}"
        try:
            _download_checked(http, url, out, description.get("checksum"), collection)
        except BaseException as exc:
            problem = _delete_server_snapshot(http, url, collection)
            if problem:
                exc.add_note(problem)
            raise
        problem = _delete_server_snapshot(http, url, collection)
        if problem:
            out.unlink(missing_ok=True)
            raise SnapshotError(problem)
    return out


def _snapshot_description(resp, collection) -> dict:
    """The ``result`` of a snapshot POST, which must name the snapshot."""
    try:
        description = resp.json()["result"]
        name = description["name"]
    except (ValueError, KeyError, TypeError):
        name = None
    if not isinstance(name, str) or not name:
        raise SnapshotError(f"Qdrant's answer to the snapshot of {collection!r} names no snapshot")
    return description


def _download_checked(http, url, out: Path, checksum, collection) -> None:
    """Stream the snapshot to ``out`` and check its sha256; remove ``out`` on any failure."""
    if not isinstance(checksum, str) or not _SHA256.match(checksum):
        raise SnapshotChecksumError(
            f"Qdrant reported no sha256 checksum for the snapshot of {collection!r}, so the "
            "download cannot be checked"
        )
    digest = hashlib.sha256()
    try:
        with http.stream("GET", url) as resp:
            if resp.status_code != 200:
                raise SnapshotError(
                    f"downloading the snapshot of {collection!r} failed (HTTP {resp.status_code})"
                )
            fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                os.fchmod(fh.fileno(), 0o600)
                for chunk in resp.iter_bytes(_DOWNLOAD_CHUNK):
                    fh.write(chunk)
                    digest.update(chunk)
                fh.flush()
                os.fsync(fh.fileno())
        if digest.hexdigest() != checksum.lower():
            raise SnapshotChecksumError(
                f"the snapshot of {collection!r} does not match the checksum Qdrant reported"
            )
    except BaseException:
        out.unlink(missing_ok=True)
        raise


def _delete_server_snapshot(http, url, collection) -> str | None:
    """Delete the snapshot on the server; return what went wrong, or None."""
    try:
        resp = http.delete(url)
    except httpx.HTTPError as exc:
        return f"the snapshot of {collection!r} was not removed from Qdrant ({type(exc).__name__})"
    if resp.status_code != 200:
        return (
            f"the snapshot of {collection!r} was not removed from Qdrant (HTTP {resp.status_code})"
        )
    return None
