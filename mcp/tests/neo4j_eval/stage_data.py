"""Stage datasets P and C into the local battery stack for the Neo4j eval (#149).

Dataset P is last night's restic backup (Qdrant ``technology`` snapshot plus the
``knowledge_graph`` Arango dump, v3 collections only). Dataset C is the public
``baseline-2026-09c`` release. Both are restored into the battery Qdrant
(``localhost:19411``) and Arango (``localhost:19412``) by reusing the consumer's
own restore functions with explicit endpoints; later tasks load Neo4j from there.

Safety: the live path calls :func:`preflight` first and passes every URL through
:func:`assert_test_endpoint`. Restic is used read-only and only restores into the
scratch directory (``$NEO4J_EVAL_SCRATCH``, see the README).

Dataset P needs two settings with no default (staging P fails with a clear
message when either is unset): ``NEO4J_EVAL_RESTIC_REPO`` (the restic repository)
and ``NEO4J_EVAL_STAGE_ROOT`` (the absolute path the backup job staged the
Qdrant snapshot and Arango dump under, as recorded in the snapshot).

CLI::

    python -m tests.neo4j_eval.stage_data {P|C} [--restic-snapshot latest]
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from tests.neo4j_eval.safety import (
    SCRATCH_ROOT,
    assert_test_endpoint,
    preflight,
    secure_scratch_root,
)

RESTIC_REPO_ENV = "NEO4J_EVAL_RESTIC_REPO"
STAGE_ROOT_ENV = "NEO4J_EVAL_STAGE_ROOT"

QDRANT_URL = "http://localhost:19411"
ARANGO_URL = "http://localhost:19412"
ARANGO_USER = "root"
TEST_ENV = Path.home() / ".config" / "embeddington-neo4j-eval" / "test.env"
RELEASE_REPO = "whiffernet/embeddington"
C_TAG = "baseline-2026-09c"

REPO_ROOT = Path(__file__).resolve().parents[3]

# Per-dataset store layout. C uses its own Qdrant collection so P and C can
# coexist in one battery stack (both would otherwise be "technology").
DATASETS = {
    "P": {"arango_database": "knowledge_graph", "qdrant_collection": "technology"},
    "C": {"arango_database": "technology_kg", "qdrant_collection": "technology_c"},
}


def _required_env(name: str, what: str) -> str:
    """Return a required setting from the environment.

    Raises:
        StageError: If ``name`` is unset or blank.
    """
    value = os.environ.get(name, "").strip()
    if not value:
        raise StageError(f"{name} is not set: export {what} (see tests/neo4j_eval/README.md)")
    return value


def restic_repo() -> str:
    """The restic repository dataset P is restored from (``$NEO4J_EVAL_RESTIC_REPO``).

    Raises:
        StageError: If it is unset.
    """
    return _required_env(RESTIC_REPO_ENV, "the restic repository (restic -r value)")


def stage_root() -> str:
    """Absolute staged-backup path inside the snapshot (``$NEO4J_EVAL_STAGE_ROOT``).

    Raises:
        StageError: If it is unset or not absolute.
    """
    root = _required_env(STAGE_ROOT_ENV, "the staged-backup path recorded in the snapshot")
    if not root.startswith("/"):
        raise StageError(f"{STAGE_ROOT_ENV}={root!r} must be an absolute path")
    return root.rstrip("/")


def p_includes() -> list[str]:
    """The only two snapshot paths dataset P restores (Qdrant snapshot, KG dump).

    Raises:
        StageError: If ``$NEO4J_EVAL_STAGE_ROOT`` is unset.
    """
    root = stage_root()
    return [f"{root}/qdrant/technology.snapshot", f"{root}/arango/knowledge_graph"]


def restic_restore_cmd(snapshot: str, include: list[str], target: Path) -> list[str]:
    """Build a read-only ``restic restore`` argv into a scratch directory.

    Args:
        snapshot: Restic snapshot id or ``latest``.
        include: Absolute in-snapshot paths to restore (``--include`` each).
        target: Restore destination; must live under ``SCRATCH_ROOT``.

    Returns:
        The argv list (no shell involved).

    Raises:
        ValueError: If ``target`` resolves outside ``SCRATCH_ROOT``.
    """
    resolved = Path(os.path.abspath(target))
    root = Path(os.path.abspath(SCRATCH_ROOT))
    if resolved == root or root not in resolved.parents:
        raise ValueError(f"restore target {target} must be under {SCRATCH_ROOT}")
    cmd = ["restic", "-r", restic_repo(), "restore", snapshot, "--target", str(resolved)]
    for path in include:
        cmd += ["--include", path]
    return cmd


def load_test_env(path: Path = TEST_ENV) -> dict[str, str]:
    """Parse the ``KEY=VALUE`` test credentials file (values never printed).

    Args:
        path: Env file location.

    Returns:
        Mapping of variable names to values.
    """
    env: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.removeprefix("export ").strip()] = value.strip().strip("'\"")
    return env


def filter_kg_dump(src: Path, dst: Path, schema: str = "v3") -> list[str]:
    """Copy only one schema generation's files out of an arangodump directory.

    Keeps ``dump.json``, ``ENCRYPTION`` and the data/structure/view files of the
    ``entities_<schema>`` / ``relationships_<schema>`` collections, so that
    ``arangorestore`` of ``dst`` brings in just those (plus their search view).

    Args:
        src: A single database's arangodump directory.
        dst: Empty destination directory (created).
        schema: Schema tag, ``v3`` or ``v2``.

    Returns:
        Sorted names of the files copied.

    Raises:
        FileNotFoundError: If either collection's structure file is missing.
    """
    dst.mkdir(parents=True, exist_ok=True)
    prefixes = (f"entities_{schema}_", f"relationships_{schema}_", f"entities_{schema}_search.")
    copied = []
    for item in sorted(src.iterdir()):
        name = item.name
        if name in ("dump.json", "ENCRYPTION") or name.startswith(prefixes):
            shutil.copy2(item, dst / name)
            copied.append(name)
    for coll in ("entities", "relationships"):
        if not any(
            n.startswith(f"{coll}_{schema}_") and n.endswith(".structure.json") for n in copied
        ):
            raise FileNotFoundError(f"{coll}_{schema} missing from dump {src}")
    return sorted(copied)


class StageError(RuntimeError):
    """Raised when staged data fails a sanity check."""


def read_counts(dataset: str, names: dict, arango_password: str) -> dict:
    """Read point/entity/edge counts and view presence from the battery stores.

    Args:
        dataset: ``P`` or ``C``.
        names: Resolved schema names (``entities``, ``relationships``, ``search_view``).
        arango_password: Battery Arango root password.

    Returns:
        Dict with ``qdrant_points`` (exact), ``entities``, ``edges``, ``view_present``.
    """
    import httpx
    from arango import ArangoClient

    cfg = DATASETS[dataset]
    for url in (QDRANT_URL, ARANGO_URL):
        assert_test_endpoint(url)
    resp = httpx.post(
        f"{QDRANT_URL}/collections/{cfg['qdrant_collection']}/points/count",
        json={"exact": True},
        timeout=300,
    )
    resp.raise_for_status()
    db = ArangoClient(hosts=ARANGO_URL).db(
        cfg["arango_database"], username=ARANGO_USER, password=arango_password
    )
    return {
        "qdrant_points": resp.json()["result"]["count"],
        "entities": db.collection(names["entities"]).count(),
        "edges": db.collection(names["relationships"]).count(),
        "view_present": any(v["name"] == names["search_view"] for v in db.views()),
    }


def stage_manifest(
    dataset: str, source: str, names: dict, arango_password: str = "", reader=read_counts
) -> dict:
    """Read counts back from the battery stores, sanity-check, build the manifest.

    Args:
        dataset: ``P`` or ``C``.
        source: Restic snapshot id or release tag the data came from.
        names: Resolved schema names for the dataset.
        arango_password: Battery Arango root password.
        reader: Callable ``(dataset, names, password) -> counts`` (stub in tests).

    Returns:
        Dict with ``dataset, source, qdrant_points, entities, edges, staged_at``
        plus ``arango_database`` and ``qdrant_collection``.

    Raises:
        StageError: If any count is zero or the search view is absent.
    """
    cfg = DATASETS[dataset]
    counts = reader(dataset, names, arango_password)
    bad = [k for k in ("qdrant_points", "entities", "edges") if not counts[k]]
    if bad:
        raise StageError(f"dataset {dataset}: zero count for {', '.join(bad)}: {counts}")
    if not counts["view_present"]:
        raise StageError(f"dataset {dataset}: view {names['search_view']} is absent")
    return {
        "dataset": dataset,
        "source": source,
        "qdrant_points": counts["qdrant_points"],
        "entities": counts["entities"],
        "edges": counts["edges"],
        "arango_database": cfg["arango_database"],
        "qdrant_collection": cfg["qdrant_collection"],
        "staged_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }


# Production's DB-scoped analyzer definitions, copied verbatim from
# the KG provisioning script (provision_kg_db.py, ~lines 585-605): analyzer
# ``<db>::norm_en`` is type "norm", properties locale=en / case=lower /
# accent=False, features frequency + norm. arangodump skips system collections
# (``_analyzers``), so the dump's views reference analyzers that must be
# recreated before the view is usable.
ANALYZER_DEFINITIONS: dict[str, dict] = {
    "norm_en": {
        "analyzer_type": "norm",
        "properties": {"locale": "en", "case": "lower", "accent": False},
        "features": ["frequency", "norm"],
    },
}

_VIEW_PROP_KEYS = (
    "links",
    "primarySort",
    "primarySortCompression",
    "storedValues",
    "commitIntervalMsec",
    "consolidationIntervalMsec",
    "consolidationPolicy",
    "writebufferIdle",
    "writebufferActive",
    "writebufferSizeMax",
)


BUILTIN_ANALYZERS = frozenset(
    {"identity"}
    | {
        f"text_{lang}"
        for lang in ("de", "en", "es", "fi", "fr", "it", "nl", "no", "pt", "ru", "sv", "zh")
    }
)


def view_analyzer_refs(view: dict, db_name: str) -> set[str]:
    """Collect the DB-scoped analyzer short names a view definition references.

    Args:
        view: Parsed ``*.view.json`` (any nesting; every ``analyzers`` list is read).
        db_name: Target database; ``<db>::name`` refs yield ``name``. Built-in
            analyzers (no ``::``) are ignored.

    Returns:
        Set of short analyzer names.

    Raises:
        StageError: If a ref is scoped to a different database.
    """
    found: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "analyzers" and isinstance(value, list):
                    for ref in value:
                        if not isinstance(ref, str):
                            continue
                        if "::" in ref:
                            scope, _, short = ref.partition("::")
                            if scope == "":  # "::name" is a system analyzer
                                continue
                            if scope != db_name:
                                raise StageError(f"analyzer {ref!r} not scoped to {db_name!r}")
                        else:
                            short = ref
                        # Dumps carry UNQUALIFIED names; anything that is not a
                        # built-in resolves in the view's own database.
                        if short not in BUILTIN_ANALYZERS:
                            found.add(short)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(view)
    return found


def _short_name(name: str, db_name: str) -> str:
    """Strip a ``<db_name>::`` scope prefix from an analyzer name."""
    return name[len(db_name) + 2 :] if name.startswith(f"{db_name}::") else name


def ensure_analyzers(db, db_name: str, view: dict) -> list[str]:
    """Create the analyzers ``view`` needs in ``db`` (idempotent, drift-strict).

    Args:
        db: python-arango database handle for the battery Arango.
        db_name: Database name (analyzer scope).
        view: Parsed view definition.

    Returns:
        Short names of analyzers created (empty if all already matched).

    Raises:
        StageError: Unknown analyzer referenced, or an existing analyzer differs.
    """
    needed = view_analyzer_refs(view, db_name)
    unknown = needed - ANALYZER_DEFINITIONS.keys()
    if unknown:
        raise StageError(f"view references analyzers with no known definition: {sorted(unknown)}")
    existing = {_short_name(a["name"], db_name): a for a in db.analyzers()}
    created = []
    for short in sorted(needed):
        spec = ANALYZER_DEFINITIONS[short]
        have = existing.get(short)
        if have is None:
            db.create_analyzer(
                name=short,
                analyzer_type=spec["analyzer_type"],
                properties=spec["properties"],
                features=spec["features"],
            )
            created.append(short)
        elif have.get("properties") != spec["properties"] or sorted(
            have.get("features", [])
        ) != sorted(spec["features"]):
            raise StageError(f"analyzer {db_name}::{short} exists with different definition")
    present = {_short_name(a["name"], db_name) for a in db.analyzers()}
    missing = needed - present
    if missing:
        raise StageError(f"analyzers still absent after create in {db_name}: {sorted(missing)}")
    return created


def recreate_view(db, view: dict) -> None:
    """Drop and recreate an ArangoSearch view from its dump definition.

    Needed when the view was restored before its analyzers existed.

    Args:
        db: python-arango database handle.
        view: Parsed ``*.view.json``.
    """
    props = {k: view[k] for k in _VIEW_PROP_KEYS if k in view}
    db.delete_view(view["name"], ignore_missing=True)
    db.create_arangosearch_view(name=view["name"], properties=props)


def ensure_analyzers_and_view(db, db_name: str, view_path: Path) -> list[str]:
    """Create missing analyzers, then (re)create the view from ``view_path``.

    Args:
        db: python-arango database handle.
        db_name: Database name.
        view_path: Path to the dump's ``<entities>_search.view.json``.

    Returns:
        Short names of analyzers created.
    """
    view = json.loads(Path(view_path).read_text())
    created = ensure_analyzers(db, db_name, view)
    recreate_view(db, view)
    return created


def _arango_db(dataset: str, password: str):
    """Open the battery Arango database for ``dataset`` (endpoint-guarded)."""
    from arango import ArangoClient

    assert_test_endpoint(ARANGO_URL)
    return ArangoClient(hosts=ARANGO_URL).db(
        DATASETS[dataset]["arango_database"], username=ARANGO_USER, password=password
    )


def _view_path(dataset: str, dump: Path | None = None) -> Path:
    """Locate the staged dump's search view file for ``dataset``."""
    base = dump or SCRATCH_ROOT / dataset / ("kg_v3_dump" if dataset == "P" else "kg_c_dump")
    found = sorted(Path(base).rglob("entities_*_search.view.json"))
    if not found:
        raise StageError(f"no *_search.view.json under {base}")
    return found[-1]


def ensure_analyzers_cli(dataset: str) -> list[str]:
    """Apply the analyzer step to an already-staged dataset (battery Arango only).

    Args:
        dataset: ``P`` or ``C``.

    Returns:
        Short names of analyzers created.
    """
    password = load_test_env()["ARANGO_ROOT_PASSWORD"]
    return ensure_analyzers_and_view(
        _arango_db(dataset, password), DATASETS[dataset]["arango_database"], _view_path(dataset)
    )


def _consumer():
    """Import the consumer restore modules lazily.

    The repo root is appended (not prepended) to ``sys.path`` so the top-level
    ``mcp/`` directory cannot shadow the official ``mcp`` SDK.

    Returns:
        Tuple ``(restore_ops, lexical_index, schema_names)``.
    """
    for p in (str(REPO_ROOT), str(REPO_ROOT / "src")):
        if p not in sys.path:
            sys.path.append(p)
    from consumer import lexical_index, restore_ops
    from embeddington.apply import schema_names

    return restore_ops, lexical_index, schema_names


def ensure_restic_password_file() -> Path:
    """Point ``RESTIC_PASSWORD_FILE`` at an existing file so restic never prompts.

    Returns:
        The password file path (env value, else ``~/.restic-password``).

    Raises:
        StageError: If the file does not exist.
    """
    path = Path(os.environ.get("RESTIC_PASSWORD_FILE") or Path.home() / ".restic-password")
    if not path.is_file():
        raise StageError(f"restic password file {path} not found")
    os.environ["RESTIC_PASSWORD_FILE"] = str(path)
    return path


def resolve_snapshot_id(snapshot: str) -> str:
    """Resolve ``latest`` (or an id) to a concrete id of a snapshot of the stage root.

    Args:
        snapshot: ``latest`` or a snapshot id.

    Returns:
        Full snapshot id, pinned for both restore and manifest.

    Raises:
        StageError: If no matching snapshot exists.
    """
    root = stage_root()
    out = subprocess.run(
        ["restic", "-r", restic_repo(), "snapshots", "--json", "--path", root],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    snaps = sorted(json.loads(out), key=lambda x: x["time"])
    if snapshot != "latest":
        snaps = [x for x in snaps if x["id"].startswith(snapshot) or x["short_id"] == snapshot]
    if not snaps:
        raise StageError(f"no restic snapshot of {root} matches {snapshot!r}")
    return snaps[-1]["id"]


def stage_p(snapshot: str = "latest") -> dict:
    """Stage dataset P (restic backup) into the battery stack.

    Args:
        snapshot: Restic snapshot id or ``latest``; pinned to a concrete id first.

    Returns:
        The manifest dict.

    Raises:
        StageError: If the restored tree lacks the expected files or counts fail.
    """
    restore_ops, lexical_index, schema_names = _consumer()
    ensure_restic_password_file()
    password = load_test_env()["ARANGO_ROOT_PASSWORD"]
    cfg = DATASETS["P"]
    snap_id = resolve_snapshot_id(snapshot)
    target = SCRATCH_ROOT / "P" / "restic"
    target.mkdir(parents=True, exist_ok=True)
    subprocess.run(restic_restore_cmd(snap_id, p_includes(), target), check=True)
    root = target / stage_root().lstrip("/")
    snap_file = root / "qdrant" / "technology.snapshot"
    kg_dir = root / "arango" / "knowledge_graph"
    if not snap_file.is_file() or not kg_dir.is_dir():
        raise StageError(
            f"snapshot {snap_id} lacks qdrant/technology.snapshot or arango/knowledge_graph"
        )
    restore_ops.restore_qdrant_snapshot(QDRANT_URL, cfg["qdrant_collection"], str(snap_file))
    dump = SCRATCH_ROOT / "P" / "kg_v3_dump"
    if dump.exists():
        shutil.rmtree(dump)
    filter_kg_dump(kg_dir, dump, "v3")
    restore_ops.restore_arango_dump(ARANGO_URL, cfg["arango_database"], ARANGO_USER, password, dump)
    ensure_analyzers_and_view(
        _arango_db("P", password), cfg["arango_database"], _view_path("P", dump)
    )
    names = schema_names.resolve_schema_names("v3")
    restore_ops.ensure_named_graph(
        ARANGO_URL,
        cfg["arango_database"],
        ARANGO_USER,
        password,
        graph_name=names["graph"],
        entities=names["entities"],
        relationships=names["relationships"],
    )
    lexical_index.ensure_chunk_text_index(QDRANT_URL, cfg["qdrant_collection"])
    return stage_manifest("P", snap_id, names, password)


def _sha256(path: Path) -> str:
    """Return the hex sha256 of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def restore_c_qdrant(restore_ops, entry: dict, asset: Path, collection: str) -> None:
    """Restore C's Qdrant asset, mirroring the consumer's per-format branch.

    Args:
        restore_ops: The consumer ``restore_ops`` module.
        entry: Baseline manifest entry (``format`` and, for bundles, ``qdrant_collection``).
        asset: Downloaded (compressed) Qdrant asset.
        collection: Battery collection name.
    """
    if entry.get("format") == "bundle":
        restore_ops.restore_qdrant_bundle(QDRANT_URL, collection, asset, entry["qdrant_collection"])
    else:
        restore_ops.restore_qdrant_snapshot(QDRANT_URL, collection, restore_ops.decompress(asset))


def drop_stage_collections(db, db_name: str, url: str, names: dict) -> list[str]:
    """Drop (idempotently) the entities/relationships collections and search view.

    Guarded: only ever acts on database ``technology_kg`` at the battery Arango
    endpoint, so dataset P's ``knowledge_graph`` can never be touched. Makes a
    re-run after a partial restore safe.

    Args:
        db: python-arango handle for ``db_name``.
        db_name: Must be ``technology_kg``.
        url: Arango URL in use; must pass ``assert_test_endpoint``.
        names: Resolved schema names.

    Returns:
        Names that were dropped (present beforehand).

    Raises:
        StageError: If ``db_name`` is not ``technology_kg``.
    """
    assert_test_endpoint(url)
    if db_name != DATASETS["C"]["arango_database"] or db_name == DATASETS["P"]["arango_database"]:
        raise StageError(f"refusing to drop collections in database {db_name!r}")
    dropped = []
    for coll in (names["entities"], names["relationships"]):
        if db.has_collection(coll):
            db.delete_collection(coll)
            dropped.append(coll)
    db.delete_view(names["search_view"], ignore_missing=True)
    return dropped


def stage_c() -> dict:
    """Stage dataset C (``baseline-2026-09c`` release) into the battery stack.

    Returns:
        The manifest dict.
    """
    restore_ops, lexical_index, schema_names = _consumer()
    password = load_test_env()["ARANGO_ROOT_PASSWORD"]
    cfg = DATASETS["C"]
    work = SCRATCH_ROOT / "C" / "release"
    work.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["gh", "release", "download", C_TAG, "-R", RELEASE_REPO, "-D", str(work), "--clobber"],
        check=True,
    )
    entry = json.loads((work / "manifest.json").read_text())
    if "baselines" in entry:
        entry = next(b for b in entry["baselines"] if b.get("tag") == C_TAG)
    assets = entry.get("assets", {})
    q_name = assets.get("qdrant") or next(p.name for p in work.glob("technology-*.snapshot.zst"))
    a_name = assets.get("arango") or "arango-dump.tar.zst"
    for kind, name in (("qdrant", q_name), ("arango", a_name)):
        want = entry.get("sha256", {}).get(kind)
        if want and _sha256(work / name) != want:
            raise RuntimeError(f"sha256 mismatch for {name}")
    names = schema_names.resolve_schema_names(entry.get("kg_schema"))
    restore_c_qdrant(restore_ops, entry, work / q_name, cfg["qdrant_collection"])
    raw_dump = Path(restore_ops.decompress(work / a_name))
    # The release dump also carries the other schema generation's view (e.g.
    # entities_v2_search linking to an absent entities_v2), which aborts
    # arangorestore on a fresh DB -- restore only the manifest's schema, like P.
    dump = SCRATCH_ROOT / "C" / "kg_c_dump"
    if dump.exists():
        shutil.rmtree(dump)
    filter_kg_dump(raw_dump, dump, entry.get("kg_schema") or "v2")
    c_db = _arango_db("C", password)
    drop_stage_collections(c_db, cfg["arango_database"], ARANGO_URL, names)
    restore_ops.restore_arango_dump(ARANGO_URL, cfg["arango_database"], ARANGO_USER, password, dump)
    ensure_analyzers_and_view(c_db, cfg["arango_database"], _view_path("C", dump))
    restore_ops.ensure_named_graph(
        ARANGO_URL,
        cfg["arango_database"],
        ARANGO_USER,
        password,
        graph_name=names["graph"],
        entities=names["entities"],
        relationships=names["relationships"],
    )
    lexical_index.ensure_chunk_text_index(QDRANT_URL, cfg["qdrant_collection"])
    return stage_manifest("C", C_TAG, names, password)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: preflight, stage a dataset, write its manifest.

    Args:
        argv: Optional argument list (defaults to ``sys.argv``).

    Returns:
        Process exit code.
    """
    parser = argparse.ArgumentParser(prog="stage_data")
    parser.add_argument("dataset", choices=["P", "C"])
    parser.add_argument("--restic-snapshot", default="latest")
    parser.add_argument(
        "--ensure-analyzers",
        action="store_true",
        help="only create analyzers + recreate the search view on a staged dataset",
    )
    args = parser.parse_args(argv)
    preflight()
    secure_scratch_root(SCRATCH_ROOT)
    for url in (QDRANT_URL, ARANGO_URL):
        assert_test_endpoint(url)
    if args.ensure_analyzers:
        try:
            created = ensure_analyzers_cli(args.dataset)
        except StageError as exc:
            print(f"stage_data: FAILED: {exc}", file=sys.stderr)
            return 1
        print(f"analyzers created: {created}; view recreated")
        return 0
    try:
        manifest = stage_p(args.restic_snapshot) if args.dataset == "P" else stage_c()
    except StageError as exc:
        print(f"stage_data: FAILED: {exc}", file=sys.stderr)
        return 1
    out = SCRATCH_ROOT / args.dataset / "manifest.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
