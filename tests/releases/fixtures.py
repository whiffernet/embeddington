"""Small v5 release feeds and a fake store stack for the add-release tests.

Releases ``a`` and ``b`` each publish a v5 feed: a Qdrant point bundle, a graph "dump" and a
manifest carrying both sha256s. The dump is compressed JSON rather than a real arangodump; the
fake ``decompress`` and ``restore_arango_dump`` ops here read it into a ``FakeArangoDb``. The two
releases share entities ``E1``/``E2`` and edge ``R1``; each also has an entity and an edge of
its own. Nothing here reaches a network, a container runtime or a real store.
"""

import contextlib
import copy
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import zstandard

from consumer import lexical_index, writers
from consumer.releases import add as add_mod
from consumer.releases.index import feed_client, parse_index
from consumer.releases.stores import StoreEndpoints, count_release
from embeddington import release_ops
from embeddington.format import records
from embeddington.format.manifest import sha256_file
from tests.consumer.conftest import FakeArangoDb, FakeQdrantClient
from tests.releases.conftest import FakeFetcher

REPO = "whiffernet/embeddington"
CANARY = "CANARY-not-a-real-password"
NOW = "2026-12-07T12:00:00+00:00"
SIZE = 4
COLLECTION_CFG = {"size": SIZE, "distance": "Cosine", "hnsw_m": 16, "hnsw_ef_construct": 100}
ENTITIES = "entities_v3"
RELATIONSHIPS = "relationships_v3"
LIVE_DB = "technology_kg"
ENDPOINTS = StoreEndpoints(
    qdrant_url="http://127.0.0.1:9",
    collection="technology",
    arango_url="http://127.0.0.1:9",
    database=LIVE_DB,
    username="root",
    password=CANARY,
    kg_schema="v3",
)
INDEX_DOC = {
    "schema_version": "1.0",
    "current": "a",
    "releases": [
        {
            "name": "a",
            "label": "Alpha",
            "status": "current",
            "feed_tag": "feed-a",
            "baseline_size_bytes": 1000,
            "disk_estimate_bytes": 4000,
        },
        {
            "name": "b",
            "label": "Beta",
            "status": "updated",
            "feed_tag": "feed-b",
            "baseline_size_bytes": 1000,
            "disk_estimate_bytes": 4000,
        },
    ],
}


def eid(key):
    """Full entity handle for ``key``."""
    return f"{ENTITIES}/{key}"


def staging_db(release):
    """The staging database name an add of ``release`` uses."""
    return f"embeddington_stage_{release}"


# --- the graph and points each release publishes ---


def entity(release, key, *, releases=None, updated_at=None):
    """An entity as the release's dump holds it (a real read also carries _id and _rev)."""
    return {
        "_key": key,
        "_id": eid(key),
        "_rev": f"_stage-{release}-{key}",
        "name": key,
        "type": "Thing",
        "releases": [release] if releases is None else releases,
        "name_variants": [key.lower(), f"{key.lower()}-{release}"],
        "source_documents": [f"{release}/{key.lower()}.md"],
        "updated_at": updated_at or ("2026-12-01" if release == "a" else "2026-12-02"),
    }


def prov(release, doc="doc.md", confidence=0.8):
    """One provenance entry asserted by ``release``."""
    return {
        "release": release,
        "source_document": f"{release}/{doc}",
        "confidence": confidence,
        "extraction_type": "explicit",
        "source_quote": f"{release} says so",
        "origin": "docs",
    }


def edge(release, key, from_key, to_key, *, provenance=None):
    """An edge as the release's dump holds it, derived fields included."""
    entries = [prov(release)] if provenance is None else provenance
    doc = {
        "_key": key,
        "_id": f"{RELATIONSHIPS}/{key}",
        "_rev": f"_stage-{release}-{key}",
        "_from": eid(from_key),
        "_to": eid(to_key),
        "predicate": "USES",
        "provenance": entries,
        "updated_at": "2026-12-01" if release == "a" else "2026-12-02",
    }
    if entries and all(isinstance(e, dict) for e in entries):
        doc.update(release_ops.derive_edge_fields(entries))
    return doc


def point(release, n, *, payload_release=None, vector=None, filename=None):
    """A point upsert record as a baseline bundle carries it."""
    payload = {
        "filename": filename or ("shared.md" if n == 1 else f"{release}-only.md"),
        "release": release if payload_release is None else payload_release,
        "text": f"{release} chunk {n}",
    }
    vec = vector or [0.1 * n, 0.2, 0.3, 0.4 if release == "a" else 0.5]
    return records.point_upsert(f"{release}-p{n}", vec, payload)


def graph(release):
    """(entities, edges) for ``release``: shared E1, E2, R1 plus one entity and edge of its own."""
    own_entity, own_edge = ("E3", "RA") if release == "a" else ("E4", "RB")
    entities = [entity(release, "E1"), entity(release, "E2"), entity(release, own_entity)]
    own_from = "E1" if release == "a" else "E2"
    edges = [edge(release, "R1", "E1", "E2"), edge(release, own_edge, own_from, own_entity)]
    return entities, edges


def points(release):
    """The release's two points (one on the filename both releases share)."""
    return [point(release, 1), point(release, 2)]


def _zst(data: bytes) -> bytes:
    return zstandard.ZstdCompressor().compress(data)


def bundle_bytes(recs) -> bytes:
    """Encode records as a .jsonl.zst bundle, the way write_bundle lays them out."""
    return _zst("\n".join(records.encode(r) for r in recs).encode("utf-8"))


def dump_bytes(collections: dict) -> bytes:
    """Encode a fake dump: ``{collection: [docs]}``, compressed."""
    return _zst(json.dumps({"collections": collections}).encode("utf-8"))


@dataclass
class Feed:
    """One release's published feed: the manifest and every asset's bytes."""

    release: str
    manifest: dict
    assets: dict[str, bytes] = field(default_factory=dict)

    @property
    def baseline(self):
        return self.manifest["baselines"][-1]


def _sha(data: bytes, scratch: Path, name: str) -> str:
    path = scratch / name
    path.write_bytes(data)
    return sha256_file(path)


def build_feed(
    release,
    scratch: Path,
    *,
    entities=None,
    edges=None,
    pts=None,
    collections=None,
    diffs=(),
    fmt="bundle",
    extra_point_records=(),
    header_points=None,
):
    """Build ``release``'s feed.

    Args:
        release: Release name.
        scratch: A directory for computing sha256s.
        entities/edges/pts: Override the staged graph or the points.
        collections: Override the whole dump (``{name: [docs]}``).
        diffs: Diff bundles, each a list of records; chained from the baseline in order.
        fmt: The baseline's ``format`` field.
        extra_point_records: Records appended to the point bundle after the points.
        header_points: The point count the bundle header claims; the true count when None.

    Returns:
        A Feed.
    """
    scratch.mkdir(parents=True, exist_ok=True)
    base_ents, base_edges = graph(release)
    ents = base_ents if entities is None else entities
    eds = base_edges if edges is None else edges
    pts = points(release) if pts is None else pts
    dump = collections if collections is not None else {ENTITIES: ents, RELATIONSHIPS: eds}
    head = f"{release}-base"
    q_asset, a_asset = f"feed-{release}.qdrant.jsonl.zst", f"feed-{release}.arango.json.zst"
    q_hdr = records.header(
        "5.0.0", None, head, len(pts) if header_points is None else header_points, 0, 0
    )
    q_bytes = bundle_bytes([q_hdr, *pts, *extra_point_records])
    a_bytes = dump_bytes(dump)
    assets = {q_asset: q_bytes, a_asset: a_bytes}
    diff_entries = []
    prev = head
    for i, recs in enumerate(diffs, start=1):
        name = f"{release}-d{i}.jsonl.zst"
        data = bundle_bytes(recs)
        assets[name] = data
        diff_entries.append(
            {
                "prev_sha": prev,
                "head_sha": f"{release}-d{i}",
                "asset": name,
                "sha256": _sha(data, scratch, name),
            }
        )
        prev = f"{release}-d{i}"
    manifest = {
        "schema_version": "5.0.0",
        "release": release,
        "baselines": [
            {
                "tag": f"feed-{release}",
                "head_sha": head,
                "ts": "2026-12-07T00:00:00+00:00",
                "format": fmt,
                "kg_schema": "v3",
                "assets": {"qdrant": q_asset, "arango": a_asset},
                "sha256": {
                    "qdrant": _sha(q_bytes, scratch, q_asset),
                    "arango": _sha(a_bytes, scratch, a_asset),
                },
                "qdrant_collection": dict(COLLECTION_CFG),
                "points": len(pts),
                "entities": len(ents),
                "edges": len(eds),
            }
        ],
        "diffs": diff_entries,
    }
    return Feed(release, manifest, assets)


def refreshed_feed(release, scratch: Path):
    """A refreshed baseline for ``release`` that no longer has E1, R1 or point 1.

    Edges that touch E1 go too, so the graph stays whole. Leftovers of an earlier add that
    reached any of those would survive a merge, so only removing them first gives a clean add.
    """
    ents, eds = graph(release)
    ents = [e for e in ents if e["_key"] != "E1"]
    eds = [e for e in eds if eid("E1") not in (e["_from"], e["_to"])]
    return build_feed(release, scratch, entities=ents, edges=eds, pts=points(release)[1:])


def diff_records(release, prev, head, body):
    """A v5 diff bundle: a header for ``release`` then ``body``."""
    return [records.header("5.0.0", prev, head, 0, 0, 0, release=release), *body]


# --- the fake Arango server and the recording ops ---


class FakeArangoServer:
    """Databases by name, each a FakeArangoDb; restore and drop act on them."""

    def __init__(self):
        self.databases: dict[str, FakeArangoDb] = {}

    def db(self, name) -> FakeArangoDb:
        """The database handle for ``name``; a new one does not exist until a restore."""
        if name not in self.databases:
            db = FakeArangoDb()
            db.collections.clear()
            db.db_exists = False
            self.databases[name] = db
        return self.databases[name]

    def exists(self, name) -> bool:
        return name in self.databases and self.databases[name].db_exists

    def restore(self, name, dump_dir, *, import_data=True):
        """Mirror arangorestore --create-database: each dumped collection is recreated."""
        dump = json.loads((Path(dump_dir) / "dump.json").read_text())
        target = self.db(name)
        target.db_exists = True
        for coll, docs in dump["collections"].items():
            target.collections[coll] = {}
            if import_data:
                for doc in docs:
                    target.collections[coll][doc["_key"]] = copy.deepcopy(doc)

    def drop(self, name):
        db = self.databases.pop(name, None)
        if db is not None:
            db.collections.clear()
            db.db_exists = False


def fill_chunk_text(qclient) -> int:
    """Do what the real lexical op does, on a fake Qdrant client.

    Every point missing ``chunk_text`` gets it from its text (the same extraction the real op
    uses), and the payload schema then lists ``chunk_text``. Points that already carry it are
    left alone, as the real op's ``is_empty`` filter leaves them.

    Returns:
        How many points were filled.
    """
    filled = 0
    for stored in qclient.points.values():
        payload = stored["payload"]
        if "chunk_text" not in payload:
            text = lexical_index._extract_payload_text(payload)
            if text:
                payload["chunk_text"] = text
                filled += 1
    qclient.payload_schema["chunk_text"] = {"data_type": "text"}
    return filled


class RecordingOps:
    """AddOps doubles that log every call and act on a FakeArangoServer and a fake Qdrant."""

    def __init__(self, server: FakeArangoServer, live_db: str = LIVE_DB, qclient=None):
        self.server = server
        self.live_db = live_db
        self.qclient = qclient  # the lexical op fills this client's points
        self.calls: list[tuple] = []
        self.before_live_write = None  # optional hook(op_name) run before a live-writing op
        self.free = 10**15  # bytes free_space reports: plenty, unless a test lowers it
        self.free_asked: list[Path] = []  # free_space reads only, so it is not in calls

    def _live(self, name):
        if self.before_live_write is not None:
            self.before_live_write(name)

    def download(self, client, tag, asset, dest, sha256):
        self.calls.append(("download", tag, asset))
        return client.download_asset(tag, asset, dest, sha256)

    def decompress(self, path):
        path = Path(path)
        self.calls.append(("decompress", path.name))
        out = path.parent / (path.name + "-dump")
        out.mkdir(parents=True, exist_ok=True)
        raw = zstandard.ZstdDecompressor().decompressobj().decompress(path.read_bytes())
        (out / "dump.json").write_bytes(raw)
        return str(out)

    def restore_arango_dump(self, db, dump_dir, *, import_data=True):
        self.calls.append(("restore", db, import_data))
        if db == self.live_db:
            self._live("restore")
        self.server.restore(db, dump_dir, import_data=import_data)

    def drop_database(self, db):
        self.calls.append(("drop", db))
        self.server.drop(db)

    def ensure_named_graph(self):
        self.calls.append(("graph",))
        self._live("graph")

    def ensure_payload_indexes(self):
        self.calls.append(("indexes",))
        self._live("indexes")
        return {"release": "ensured", "filename": "ensured"}

    def ensure_lexical_index(self):
        self.calls.append(("lexical",))
        self._live("lexical")
        if self.qclient is not None:
            fill_chunk_text(self.qclient)
        return "ready"

    def free_space(self, path):
        self.free_asked.append(Path(path))
        return self.free

    def staging_writer(self, db):
        self.calls.append(("staging_writer", db))
        return writers.ArangoConsumerWriter(
            self.server.db(db), entities=ENTITIES, relationships=RELATIONSHIPS
        )

    def ops(self) -> "add_mod.AddOps":
        return add_mod.AddOps(
            download=self.download,
            decompress=self.decompress,
            restore_arango_dump=self.restore_arango_dump,
            drop_database=self.drop_database,
            ensure_named_graph=self.ensure_named_graph,
            ensure_payload_indexes=self.ensure_payload_indexes,
            staging_writer=self.staging_writer,
            ensure_lexical_index=self.ensure_lexical_index,
            free_space=self.free_space,
        )


class Stack:
    """A fresh install: an absent Qdrant collection, an absent live Arango database."""

    def __init__(self, root: Path):
        self.root = root
        self.server = FakeArangoServer()
        self.live = self.server.db(LIVE_DB)
        self.qclient = FakeQdrantClient()
        self.qclient.exists = False
        self.qdrant = writers.QdrantConsumerWriter(self.qclient, ENDPOINTS.collection)
        self.arango = writers.ArangoConsumerWriter(
            self.live, entities=ENTITIES, relationships=RELATIONSHIPS
        )
        self.state_dir = root / "state"
        self.work_dir = root / "work"
        self.index = parse_index(copy.deepcopy(INDEX_DOC))
        self.feeds: dict[str, Feed] = {}
        for release in ("a", "b"):
            self.set_feed(build_feed(release, root / "sums"))
        self.recorder = RecordingOps(self.server, qclient=self.qclient)

    def set_feed(self, feed: Feed):
        self.feeds[feed.release] = feed

    def fetcher(self):
        urls = {}
        for feed in self.feeds.values():
            base = f"https://github.com/{REPO}/releases/download/feed-{feed.release}"
            urls[f"{base}/manifest.json"] = json.dumps(feed.manifest).encode("utf-8")
            for name, data in feed.assets.items():
                urls[f"{base}/{name}"] = data
        return FakeFetcher(urls)

    def add(self, release, *, fetcher=None, qdrant=None, arango=None, mode="pinned", **kw):
        """Run add_release for ``release`` against this stack and return its AddResult."""
        entry = self.index.get(release)
        self.last_fetcher = fetcher or self.fetcher()
        return add_mod.add_release(
            entry,
            client=feed_client(self.last_fetcher, REPO, entry),
            endpoints=ENDPOINTS,
            qdrant=qdrant or self.qdrant,
            arango=arango or self.arango,
            state_dir=self.state_dir,
            work_dir=self.work_dir,
            mode=mode,
            now=lambda: NOW,
            index=self.index,
            ops=self.recorder.ops(),
            **kw,
        )

    # --- comparable pictures of the stores ---

    def docs(self):
        """Every live point, entity and edge, provenance in canonical order."""
        coll = self.live.collections
        ents = {k: _bare(d) for k, d in coll.get(ENTITIES, {}).items()}
        eds = {}
        for k, d in coll.get(RELATIONSHIPS, {}).items():
            doc = _bare(d)
            doc["provenance"] = release_ops.canonical_provenance(doc.get("provenance", []))
            eds[k] = doc
        return copy.deepcopy((self.qclient.points, ents, eds))

    def tagging(self):
        """Which release holds what: every point, each entity's releases, each edge's entries.

        This is what "equal to a clean add" can promise after leftovers were removed under a
        refreshed baseline. Untagging leaves a shared doc's untagged unions (name_variants,
        source_documents) and its newest updated_at in place, by the release_ops rules, so a
        shared doc's other fields can differ from a clean add's.
        """
        points, ents, eds = self.docs()
        return (
            points,
            {k: d["releases"] for k, d in ents.items()},
            {k: (d["_from"], d["_to"], d["provenance"]) for k, d in eds.items()},
            {r: count_release(self.qdrant, self.arango, r) for r in ("a", "b")},
        )

    def snapshot(self):
        """Every live store byte plus every file under the state dir."""
        files = {}
        if self.state_dir.exists():
            files = {
                str(p.relative_to(self.state_dir)): p.read_bytes()
                for p in sorted(self.state_dir.rglob("*"))
                if p.is_file() and p.name != "install.lock"  # the lock file is not state
            }
        return copy.deepcopy(
            (
                self.qclient.points,
                self.qclient.exists,
                self.qclient.vector_params,
                dict(self.live.collections),
                self.live.db_exists,
                files,
            )
        )


def _bare(doc):
    return {k: v for k, v in doc.items() if k not in ("_id", "_rev")}


class GuardedWriter:
    """Wrap a live writer: run ``hook(method)`` before every write, then delegate."""

    WRITES = frozenset(
        {
            "put_entities",
            "put_edges",
            "put_entity",
            "put_edge",
            "upsert_entity",
            "upsert_edge",
            "delete_entities",
            "delete_edges",
            "delete_entity",
            "delete_edge",
            "upsert_points",
            "upsert_point",
            "ensure_collection",
            "create_collection",
            "recreate_collection",
            "delete_collection",
            "delete_points_in_release",
            "delete_point",
            "delete_points_by_filename",
            "delete_points_by_filename_in_release",
        }
    )

    def __init__(self, inner, hook):
        self._inner = inner
        self._hook = hook

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name not in self.WRITES:
            return attr

        def write(*args, **kwargs):
            self._hook(name)
            return attr(*args, **kwargs)

        return write


_LOCK_HOLDER = """
import os
import sys
import threading
from pathlib import Path
from consumer.releases.lock import install_lock
with install_lock(Path(sys.argv[1])):
    print("ready", flush=True)
    # Watchdog, started only once the lock is held and "ready" is out: if the parent is stuck
    # waiting on this lock (a regression to a blocking acquire), exit anyway, so the parent's
    # wait ends and its assertions fail instead of hanging.
    watchdog = threading.Timer(float(sys.argv[2]), lambda: os._exit(0))
    watchdog.daemon = True  # must not keep a normally finished child alive
    watchdog.start()
    sys.stdin.read()
"""

LOCK_HOLDER_DEADLINE = 30.0  # seconds the child holds the lock at most, once it has it


@contextlib.contextmanager
def lock_held_by_another_process(state_dir: Path):
    """Run a child process that holds the install lock until the block exits.

    A child is needed because the lock is re-entrant within one process. The child gives up
    the lock after ``LOCK_HOLDER_DEADLINE`` seconds even if never told to, so a regressed,
    blocking acquire ends in a failed assertion, not a hang. It is always killed if it outlives
    the block.
    """
    root = Path(__file__).resolve().parents[2]
    child = subprocess.Popen(
        [sys.executable, "-c", _LOCK_HOLDER, str(state_dir), str(LOCK_HOLDER_DEADLINE)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=dict(os.environ, PYTHONPATH=str(root)),
        cwd=root,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        yield child
    finally:
        if child.poll() is None:
            child.stdin.close()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
