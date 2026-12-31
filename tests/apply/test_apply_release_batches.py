"""The batched apply against the one-by-one apply it replaced (``one_by_one``).

Made-up bundles and stores with very few keys, so that records collide all the time, are
applied by both. The stores, the result and the error have to be the same for every size of a
batch. The comparison is itself checked: it has to catch applies that are wrong on purpose.
"""

import copy
import random

import pytest

from consumer import writers
from embeddington.apply import apply_release
from embeddington.errors import RecordError
from embeddington.format import records
from tests.apply import one_by_one
from tests.conftest import FakeArango, FakeQdrant
from tests.consumer.conftest import FakeArangoDb, FakeQdrantClient

SIZES = [(1, 1), (2, 2), (3, 1), (5, 3), (1000, 256)]  # graph records, points
SEEDS = 600
ENTITIES = ["E1", "E2", "E3"]
EDGES = {"R1": ("E1", "E2"), "R2": ("E2", "E3"), "R3": ("E1", "E1"), "R4": ("E3", "E1")}
FILES = ["f1.md", "f2.md", "f3.md"]
POINTS = ["p1", "p2", "p3", "p4"]


# --- made-up stores and bundles ---


def _eid(key):
    return f"entities_v3/{key}"


def _entry(rng, release):
    entry = {
        "source_document": rng.choice(FILES),
        "confidence": rng.choice([0, 0.3, 0.8, 1.0, None]),
        "extraction_type": rng.choice(["explicit", "inferred"]),
        "source_quote": f"quote {rng.randrange(9)}",
        "origin": rng.choice(["docs", "pdf-legacy"]),
    }
    return entry if release is None else {**entry, "release": release}


def _extras(rng):
    """Top-level keys the merge rules treat each in their own way."""
    out = {}
    if rng.random() < 0.5:
        out["updated_at"] = f"2026-0{rng.randrange(1, 9)}"
    if rng.random() < 0.3:
        out["schema_version"] = rng.randrange(1, 5)
    if rng.random() < 0.3:
        out[rng.choice(["note", "extra"])] = rng.randrange(9)
    return out


def _edge_doc(rng, releases):
    entries = [_entry(rng, r) for r in releases for _ in range(rng.randrange(1, 3))]
    return {"predicate": rng.choice(["USES", "NEEDS"]), "provenance": entries, **_extras(rng)}


def _entity_doc(rng, key, releases):
    return {
        "name": f"{key} {rng.randrange(3)}",
        "type": rng.choice(["Thing", "Feature"]),
        "releases": releases,
        "name_variants": rng.sample(["x", "y", "z"], rng.randrange(3)),
        "source_documents": rng.sample(FILES, rng.randrange(3)),
        **_extras(rng),
    }


def _payload(rng, release):
    return {"filename": rng.choice(FILES), "release": release, "text": str(rng.randrange(99))}


def _seed(rng, qdrant, arango):
    """Fill the stores with what releases a and b (and an entry of no release) left there."""
    for key in ENTITIES:
        if rng.random() < 0.7:
            releases = rng.choice([[], ["a"], ["a"], ["b"], ["a", "b"]])
            arango.put_entity(key, _entity_doc(rng, key, releases))
    for key, (from_, to) in EDGES.items():
        if rng.random() < 0.3:
            holders = rng.choice([["a"], ["a"], ["b"], ["a", "b"], ["a", None]])
            arango.put_edge(key, _eid(from_), _eid(to), _edge_doc(rng, holders))
    if rng.random() < 0.03:  # nothing can be merged into this one
        arango.put_edge("R1", _eid("E1"), _eid("E2"), {"predicate": "USES"})
    if rng.random() < 0.03:
        arango.put_entity("E1", {"name": "E1", "releases": "a"})
    for pid in POINTS:
        if rng.random() < 0.6:
            qdrant.upsert_point(pid, [rng.random()], _payload(rng, rng.choice(["a", "b"])))


def _record(rng):
    """One good record of release a, of any of the six kinds."""
    kind = rng.choice(["point", "entity", "entity", "edge", "edge"])
    delete = rng.random() < 0.5
    if kind == "point":
        if delete:
            return records.point_delete_in_release("a", rng.choice(FILES))
        rec = records.point_upsert(rng.choice(POINTS), [rng.random()], _payload(rng, "a"))
    elif kind == "entity":
        key = rng.choice(ENTITIES)
        if delete:
            return records.entity_delete_in_release("a", key)
        rec = records.entity_upsert(key, _entity_doc(rng, key, ["a"]))
    else:
        key = rng.choice(list(EDGES))
        if delete:
            return records.edge_delete_in_release("a", key)
        from_, to = EDGES[key]
        rec = records.edge_upsert(key, _eid(from_), _eid(to), "USES", _edge_doc(rng, ["a"]))
    return records.in_release(rec, "a")


def _spoil(rng, bundle):
    """Break one record of the bundle, in one of the ways pass 1 has to refuse."""
    at = rng.randrange(1, len(bundle))
    rec = copy.deepcopy(bundle[at])
    how = rng.randrange(5)
    if how == 0:
        rec["release"] = "b"
    elif how == 1:
        rec.pop(rng.choice([k for k in rec if k != "release"]))
    elif how == 2:
        rec = {"_hdr": bundle[0]["_hdr"]}
    elif how == 3:
        rec = records.edge_upsert("R1", _eid("E3"), _eid("E3"), "USES", _edge_doc(rng, ["a"]))
        rec = records.in_release(rec, "a")
    else:
        doc = _edge_doc(rng, ["a"])
        doc["provenance"][0]["confidence"] = "high"
        rec = records.edge_upsert("R2", _eid("E2"), _eid("E3"), "USES", doc)
        rec = records.in_release(rec, "a")
    return [*bundle[:at], rec, *bundle[at + 1 :]]


def _bundle(rng):
    bundle = [records.header("5.0.0", None, "head", 1, 2, 1, release="a")]
    bundle += [_record(rng) for _ in range(rng.randrange(1, 13))]
    return bundle


def _case(seed, *, spoiled=True):
    """The made-up bundle and stores of one seed."""
    rng = random.Random(seed)
    qdrant, arango = FakeQdrant(), FakeArango()
    _seed(rng, qdrant, arango)
    bundle = _bundle(rng)
    if spoiled and rng.random() < 0.15:
        bundle = _spoil(rng, bundle)
    return bundle, qdrant, arango


# --- the comparison ---


def _stores(qdrant, arango):
    return copy.deepcopy((qdrant.points, arango.entities, arango.edges))


def _outcome(apply, bundle, qdrant, arango):
    """What an apply gives back or raises, and what it leaves in copies of the stores."""
    qdrant, arango = copy.deepcopy((qdrant, arango))
    bundle = copy.deepcopy(bundle)
    try:
        said = apply(lambda: iter(bundle), "a", qdrant, arango)
    except Exception as exc:
        said = (type(exc), str(exc))
    return said, _stores(qdrant, arango)


def _differing(apply, seeds):
    """The seeds for which ``apply`` doesn't do what the one-by-one apply does."""
    return [
        seed
        for seed in seeds
        if _outcome(apply, *_case(seed)) != _outcome(one_by_one.apply_release_diff, *_case(seed))
    ]


@pytest.fixture(params=SIZES, ids=lambda s: f"graph{s[0]}-points{s[1]}")
def sizes(request, monkeypatch):
    graph, points = request.param
    monkeypatch.setattr(apply_release, "GRAPH_BATCH", graph)
    monkeypatch.setattr(apply_release, "POINT_BATCH", points)
    return request.param


def test_the_batched_apply_does_what_the_one_by_one_apply_did(sizes):
    assert _differing(apply_release.apply_release_diff, range(SEEDS)) == []


def test_the_real_writers_end_up_the_same_too(sizes):
    """Over the real adapters, on fake clients: the bulk methods, not the fake's version."""
    for seed in range(200):
        bundle, qdrant, arango = _case(seed)
        want = _outcome(one_by_one.apply_release_diff, bundle, qdrant, arango)
        client, db = FakeQdrantClient(), FakeArangoDb()
        client.points = copy.deepcopy(qdrant.points)
        db.collections["entities_v3"].update(copy.deepcopy(arango.entities))
        db.collections["relationships_v3"].update(
            {k: copy.deepcopy(e["doc"]) for k, e in arango.edges.items()}
        )
        qw = writers.QdrantConsumerWriter(client, "technology")
        aw = writers.ArangoConsumerWriter(
            db, entities="entities_v3", relationships="relationships_v3"
        )
        try:
            said = apply_release.apply_release_diff(lambda b=bundle: iter(b), "a", qw, aw)
        except Exception as exc:
            said = (type(exc), str(exc))
        points, entities, edges = want[1]
        assert said == want[0], seed
        assert client.points == points, seed
        assert db.collections["entities_v3"] == entities, seed
        assert db.collections["relationships_v3"] == {k: e["doc"] for k, e in edges.items()}, seed


def test_the_made_up_cases_cover_what_matters():
    """Refusals and all six kinds occur, and an entity's fate does hang on relationships."""
    refused = kept = gone = 0
    kinds = set()
    for seed in range(SEEDS):
        bundle, qdrant, arango = _case(seed)
        said, (_, entities, _) = _outcome(one_by_one.apply_release_diff, bundle, qdrant, arango)
        if isinstance(said, tuple):
            refused += 1
            continue
        kinds |= {(r["op"], r["kind"]) for r in bundle[1:]}
        kept += any(e["releases"] == [] for e in entities.values())
        gone += bool(set(arango.entities) - set(entities))
    assert len(kinds) == 6
    assert min(refused, kept, gone) > 20


# --- applies that are wrong on purpose ---


def _reordered(key):
    """An apply that takes the records of a batch of five in the order of ``key``."""

    def apply(open_records, release, qdrant, arango):
        def sorted_records():
            header, *rest = list(open_records())
            yield header
            for i in range(0, len(rest), 5):
                yield from sorted(rest[i : i + 5], key=key)

        return one_by_one.apply_release_diff(sorted_records, release, qdrant, arango)

    return apply


def _judging_by_edges_before(open_records, release, qdrant, arango):
    """Judges every entity by the relationships there were before the bundle."""
    arango.entity_has_edges = copy.deepcopy(arango).entity_has_edges
    return one_by_one.apply_release_diff(open_records, release, qdrant, arango)


def _judging_by_edges_after(open_records, release, qdrant, arango):
    """Judges every entity by the relationships there are after the bundle."""
    after = copy.deepcopy(arango)
    one_by_one.apply_release_diff(open_records, release, copy.deepcopy(qdrant), after)
    arango.entity_has_edges = after.entity_has_edges
    return one_by_one.apply_release_diff(open_records, release, qdrant, arango)


def _forgetting(field, read):
    """An apply that doesn't see what other releases have in ``field`` of a stored document."""

    def apply(open_records, release, qdrant, arango):
        real = getattr(arango, read)

        def mine_only(key):
            doc = real(key)
            if doc and isinstance(doc.get(field), list):
                doc[field] = [e for e in doc[field] if release in (e, _release_of(e))]
            return doc

        setattr(arango, read, mine_only)
        return one_by_one.apply_release_diff(open_records, release, qdrant, arango)

    return apply


def _release_of(entry):
    return entry.get("release") if isinstance(entry, dict) else None


def _is(kind):
    return lambda rec: rec.get("kind") == kind


@pytest.mark.parametrize(
    "wrong",
    [
        pytest.param(_reordered(lambda r: r.get("op") == "delete"), id="upserts-first"),
        pytest.param(_reordered(lambda r: r.get("op") != "delete"), id="deletes-first"),
        pytest.param(
            _reordered(lambda r: _is("point")(r) and r.get("op") == "delete"), id="files-last"
        ),
        pytest.param(
            _reordered(lambda r: not (_is("point")(r) and r.get("op") == "delete")),
            id="files-first",
        ),
        pytest.param(_judging_by_edges_before, id="relationships-too-early"),
        pytest.param(_judging_by_edges_after, id="relationships-too-late"),
        pytest.param(_forgetting("provenance", "get_edge"), id="other-releases-entries"),
        pytest.param(_forgetting("releases", "get_entity"), id="other-releases-tags"),
    ],
)
def test_the_comparison_catches_a_wrong_apply(wrong):
    assert len(_differing(wrong, range(SEEDS))) >= 5


# --- the number of requests ---

_REQUESTS = {
    FakeQdrantClient: ("upsert", "delete", "scroll", "count"),
    type(FakeArangoDb().aql): ("execute",),
    type(FakeArangoDb().collection("entities_v3")): (
        "insert",
        "delete",
        "get",
        "find",
        "import_bulk",
        "delete_many",
    ),
}


@pytest.fixture
def requests(monkeypatch):
    """The name of every request the real writers send to the fake databases."""
    sent = []
    for cls, names in _REQUESTS.items():
        for name in names:
            real = getattr(cls, name)

            def counted(self, *args, _real=real, _name=name, **kwargs):
                sent.append(_name)
                return _real(self, *args, **kwargs)

            monkeypatch.setattr(cls, name, counted)
    return sent


def _changes(kind, op, n):
    """``n`` records of one sort, each with a key of its own."""
    rng = random.Random(0)
    if (kind, op) == ("point", "delete"):
        return [records.point_delete_in_release("a", f"f{i}.md") for i in range(n)]
    if kind == "point":
        recs = [records.point_upsert(f"p{i}", [0.1], _payload(rng, "a")) for i in range(n)]
    elif op == "delete":
        make = getattr(records, f"{kind}_delete_in_release")
        return [make("a", f"K{i}") for i in range(n)]
    elif kind == "entity":
        recs = [records.entity_upsert(f"K{i}", _entity_doc(rng, "K", ["a"])) for i in range(n)]
    else:
        ends = (_eid("X"), _eid("Y"))
        recs = [
            records.edge_upsert(f"K{i}", *ends, "USES", _edge_doc(rng, ["a"])) for i in range(n)
        ]
    return [records.in_release(r, "a") for r in recs]


def _real_writers():
    client, db = FakeQdrantClient(), FakeArangoDb()
    names = {"entities": "entities_v3", "relationships": "relationships_v3"}
    return writers.QdrantConsumerWriter(client, "technology"), writers.ArangoConsumerWriter(
        db, **names
    )


@pytest.mark.parametrize("op", ["upsert", "delete"])
@pytest.mark.parametrize("kind", ["point", "entity", "edge"])
def test_requests_grow_with_the_batches_and_not_with_the_records(monkeypatch, requests, kind, op):
    monkeypatch.setattr(apply_release, "GRAPH_BATCH", 50)
    monkeypatch.setattr(apply_release, "POINT_BATCH", 50)
    header = records.header("5.0.0", None, "head", 1, 2, 1, release="a")
    qdrant, arango = _real_writers()
    if op == "delete":  # so that there is something to delete
        there = [header, *_changes(kind, "upsert", 300)]
        apply_release.apply_release_diff(lambda: iter(there), "a", qdrant, arango)
    bundle = [header, *_changes(kind, op, 300)]
    requests.clear()

    passes = []

    def open_records():
        passes.append(len(requests))
        return iter(bundle)

    result = apply_release.apply_release_diff(open_records, "a", qdrant, arango)
    assert sum(result["counts"].values()) == 300
    first, second = passes[1], len(requests) - passes[1]
    assert first == (0 if kind == "point" else 6)  # 300 / 50: one read for each batch
    # A read, a write, and for a deleted entity the question whether anything touches it.
    most = 6 if kind == "point" else 18 if (kind, op) == ("entity", "delete") else 12
    assert second == most


def test_no_read_asks_for_more_than_a_batch(monkeypatch):
    monkeypatch.setattr(apply_release, "GRAPH_BATCH", 7)
    asked = []

    class Watching(FakeArango):
        def get_edges(self, keys):
            asked.append(len(keys))
            return super().get_edges(keys)

        def get_entities(self, keys):
            asked.append(len(keys))
            return super().get_entities(keys)

    header = records.header("5.0.0", None, "head", 1, 2, 1, release="a")
    bundle = [header, *_changes("edge", "upsert", 30), *_changes("entity", "delete", 30)]
    apply_release.apply_release_diff(lambda: iter(bundle), "a", FakeQdrant(), Watching())
    assert asked and max(asked) <= 7


class _WatchedQdrant(FakeQdrant):
    """Notes the ids each upsert hands over; the real writer would split a longer list."""

    def __init__(self):
        super().__init__()
        self.upserts = []

    def upsert_points(self, points, batch=256):
        points = list(points)
        self.upserts.append([p[0] for p in points])
        super().upsert_points(points, batch)


def test_no_more_points_wait_than_a_batch(monkeypatch):
    monkeypatch.setattr(apply_release, "POINT_BATCH", 7)
    header = records.header("5.0.0", None, "head", 1, 2, 1, release="a")
    qdrant = _WatchedQdrant()
    bundle = [header, *_changes("point", "upsert", 30)]
    apply_release.apply_release_diff(lambda: iter(bundle), "a", qdrant, FakeArango())
    assert [len(ids) for ids in qdrant.upserts] == [7, 7, 7, 7, 2]


def test_a_point_upserted_twice_goes_out_once_in_its_last_place():
    """Its last place, because one UUID can be spelled in two ways, and the last one counts."""
    header = records.header("5.0.0", None, "head", 1, 2, 1, release="a")
    first, other = _changes("point", "upsert", 2)
    last = {**first, "vector": [0.9]}
    qdrant = _WatchedQdrant()
    bundle = [header, first, other, last]
    apply_release.apply_release_diff(lambda: iter(bundle), "a", qdrant, FakeArango())
    assert qdrant.upserts == [["p1", "p0"]]
    assert qdrant.points["p0"]["vector"] == [0.9]


# --- a stop at every write, then the bundle again ---


class _Stopped(BaseException):
    """The computer went off."""


_BULK_WRITES = (
    "upsert_points",
    "delete_points_by_filenames_in_release",
    "put_edges",
    "put_entities",
    "delete_edges",
    "delete_entities",
)
_SINGLE_WRITES = (
    "upsert_point",
    "delete_points_by_filename_in_release",
    "put_edge",
    "put_entity",
    "delete_edge",
    "delete_entity",
)


class _StopsAt:
    """A writer that stops at a given write: before it, or when half of it is written."""

    def __init__(self, inner, clock, names):
        self._inner, self._clock, self._names = inner, clock, names

    def __getattr__(self, name):
        real = getattr(self._inner, name)
        if name not in self._names:
            return real

        def write(first, *rest, **kwargs):
            self._clock["left"] -= 1
            if self._clock["left"] >= 0:
                return real(first, *rest, **kwargs)
            if self._clock["half"]:
                items = list(first)
                real(items[: (len(items) + 1) // 2], *rest, **kwargs)
            raise _Stopped

        return write


def _stops(apply, names, bundle, qdrant, arango, *, half=False):
    """The stores after a stop at each write in turn and the whole bundle again."""
    ends = []
    for at in range(1000):
        q, a = copy.deepcopy((qdrant, arango))
        clock = {"left": at, "half": half}
        try:
            apply(lambda: iter(bundle), "a", _StopsAt(q, clock, names), _StopsAt(a, clock, names))
        except _Stopped:
            apply(lambda: iter(bundle), "a", q, a)
            ends.append(_stores(q, a))
        else:
            # The stop after the last write, before the cursor is saved.
            apply(lambda: iter(bundle), "a", q, a)
            return [*ends, _stores(q, a)]
    raise AssertionError("the apply never ended")


@pytest.mark.parametrize("half", [False, True], ids=["before-a-write", "halfway-a-write"])
def test_a_stop_at_any_write_and_the_bundle_again_ends_the_same(sizes, half):
    """Wherever the one-by-one apply could be stopped and run again, the batched one can.

    It couldn't always: with an entity's delete before the delete of the relationship that
    keeps it, the second run no longer finds that relationship. Such a bundle is left out.
    """
    old, new = one_by_one.apply_release_diff, apply_release.apply_release_diff
    tried = 0
    for seed in range(150):
        case = _case(seed, spoiled=False)
        said, want = _outcome(old, *case)
        if isinstance(said, tuple) or any(e != want for e in _stops(old, _SINGLE_WRITES, *case)):
            continue
        tried += 1
        for end in _stops(new, _BULK_WRITES, *case, half=half):
            assert end == want, seed
    assert tried > 90


# --- records a batch must refuse before it writes ---


def _with_key(kind, op, key):
    rec = _changes(kind, op, 1)[0]
    return {**rec, "_key": key}


@pytest.mark.parametrize("key", ["", None, 5, ["x"], {"x": 1}, "a/b", ".", ".."])
@pytest.mark.parametrize("op", ["upsert", "delete"])
@pytest.mark.parametrize("kind", ["entity", "edge"])
def test_a_key_that_names_no_document_refuses_the_bundle(kind, op, key):
    """A read of several keys says "not there" for these, where a read of one key failed."""
    good = _changes("entity", "upsert", 3)
    header = records.header("5.0.0", None, "head", 1, 2, 1, release="a")
    bundle = [header, *good, _with_key(kind, op, key)]
    qdrant, arango = FakeQdrant(), FakeArango()
    with pytest.raises(RecordError, match="_key"):
        apply_release.apply_release_diff(lambda: iter(bundle), "a", qdrant, arango)
    assert _stores(qdrant, arango) == ({}, {}, {})


@pytest.mark.parametrize("end", ["_from", "_to"])
@pytest.mark.parametrize("value", [None, 5, ["x"]])
def test_an_endpoint_that_is_no_text_refuses_the_bundle(end, value):
    header = records.header("5.0.0", None, "head", 1, 2, 1, release="a")
    bad = {**_changes("edge", "upsert", 1)[0], end: value}
    bundle = [header, *_changes("entity", "upsert", 3), bad]
    qdrant, arango = FakeQdrant(), FakeArango()
    with pytest.raises(RecordError, match=f"K0.*{end}"):
        apply_release.apply_release_diff(lambda: iter(bundle), "a", qdrant, arango)
    assert _stores(qdrant, arango) == ({}, {}, {})


def test_a_bundle_that_grows_between_the_passes_is_an_error():
    header = records.header("5.0.0", None, "head", 1, 2, 1, release="a")
    contents = [[header], [header, *_changes("entity", "upsert", 1)]]
    with pytest.raises(RecordError, match="changed between passes"):
        apply_release.apply_release_diff(
            lambda: iter(contents.pop(0)), "a", FakeQdrant(), FakeArango()
        )
