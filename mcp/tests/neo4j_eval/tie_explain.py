"""Live tie proofs for the parity sweep: explain a KG diff as a legal tie order, or refuse.

Arango's order among fully tied rows is unspecified while Neo4j's is deterministic, so a
tool-level diff can be a legal tie-swap. A diff is *explained* only when the live parity
comparators of ``tests/test_neo4j_kg_client.py`` (imported, not copied) PASS for the same
call against read-only clients, AND (for edge sets) the returned edges satisfy the exact
one-for-one key-tuple condition of :func:`edge_tuples_match`. Nothing is a tolerance;
anything else stays unexplained.

Every Arango query goes through a ``max_runtime`` / ``memory_limit`` proxy (battery Arango
has OOMed on unbounded path queries). Reads only, on both stores.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import budget as _budget
import config
from arango_client import ArangoKGClient
from neo4j_kg_client import Neo4jKGClient

ARANGO_URL = "http://localhost:19412"
NEO4J_URI = "bolt://localhost:19414"
GENERAL_LIMITS = {"max_runtime": 30.0, "memory_limit": 2 * 1024**3}
ENRICH_SEED_LIMIT = 3  # enrich._kg_fetch seeds with find_entities(hint, limit=3)
ENRICH_PER_PREDICATE = 2
VECTOR_SCORE_TOL = 1e-6  # float32-SIMD vs float64 cosine; anything larger is not precision


def coalesced(conf: Any) -> float:
    """Confidence as the stratified query orders it (null coalesces to 0.5).

    Args:
        conf: Raw confidence value or ``None``.

    Returns:
        The ordering value.
    """
    return 0.5 if conf is None else float(conf)


def edge_tuples_match(removed: dict[str, tuple], added: dict[str, tuple]) -> dict:
    """Exact one-for-one key-tuple condition for a tie-swap.

    Args:
        removed: ``{edge id: key tuple}`` for edges only the baseline returned.
        added: ``{edge id: key tuple}`` for edges only Neo4j returned.

    Returns:
        ``{"ok": bool, "reason": str, "removed": [...], "added": [...]}``; ok only when
        both sides swapped the same NUMBER of edges and the multisets of key tuples are
        identical.
    """
    ra, aa = sorted(removed.values()), sorted(added.values())
    out = {"removed": sorted(removed.items()), "added": sorted(added.items())}
    if len(ra) != len(aa):
        return {**out, "ok": False, "reason": f"edge counts differ ({len(ra)} vs {len(aa)})"}
    if ra != aa:
        return {**out, "ok": False, "reason": "key-tuple multisets differ"}
    return {**out, "ok": True, "reason": "same count, identical key-tuple multiset"}


def chunk_ids(r: dict) -> list:
    """Ordered ``vector_chunks`` id list of an enrich result."""
    return [c["id"] for c in r.get("vector_chunks", [])]


def chunk_replay(out_a: dict, out_n: dict, ra: dict, rn: dict) -> dict:
    """Chunk-id evidence from the SAME two counterfactual replays that judged the edges.

    The KG half and the vector half share one token ceiling (``budget.trim_to_ceiling``
    trims edges to floors, then vector chunks), so tie-equivalent edge sets with different
    quote lengths can leave a different number of chunks. This records, per direction,
    whether the replayed ``vector_chunks`` id list (ordered) equals the other store's
    ACTUAL list exactly. It decides nothing by itself; the sweep consumes it.

    Args:
        out_a: Arango-backed replay output (fed Neo4j's proven inputs).
        out_n: Neo4j-backed replay output (fed Arango's proven inputs).
        ra: Arango's actual enrich result.
        rn: Neo4j's actual enrich result.

    Returns:
        Both actual and both replayed id lists plus one boolean per direction.
    """
    got_a, got_n, act_a, act_n = chunk_ids(out_a), chunk_ids(out_n), chunk_ids(ra), chunk_ids(rn)
    return {
        "arango_actual": act_a,
        "neo4j_actual": act_n,
        "arango_backed_replayed": got_a,
        "neo4j_backed_replayed": got_n,
        "arango_backed_reproduces_neo4j_chunks": got_a == act_n,
        "neo4j_backed_reproduces_arango_chunks": got_n == act_a,
    }


def _payload_mismatch(chunks_a: list, chunks_n: list) -> str | None:
    """Why two chunk lists differ in anything but ``score`` (None when they do not).

    Every key other than ``score`` (``id``, ``text``, ``source``, ``metadata``, ...) must be
    deeply equal, in the same order. The replays swap whole chunk dicts, so a payload
    mapping defect must never hide behind a "score precision" label.
    """
    if len(chunks_a) != len(chunks_n):
        return "chunk counts differ"
    for a, b in zip(chunks_a, chunks_n):
        if a.get("id") != b.get("id"):
            return "chunk ids/order differ"
        if {k: v for k, v in a.items() if k != "score"} != {
            k: v for k, v in b.items() if k != "score"
        }:
            return "chunk payload (text/source/metadata/...) differs beyond score"
    return None


def _raw_vector_mismatch(cap_a: list, cap_n: list) -> str | None:
    """Why two captured raw search sequences are not comparable (None when they are).

    Same number of searches, same ``(limit, match_text)`` keys, identical chunk ids in
    identical order, identical texts, and every score within ``VECTOR_SCORE_TOL``.
    """
    if [(r["limit"], r["match_text"]) for r in cap_a] != [
        (r["limit"], r["match_text"]) for r in cap_n
    ]:
        return "different searches issued"
    for ra_, rn_ in zip(cap_a, cap_n):
        bad = _payload_mismatch(ra_["results"], rn_["results"])
        if bad:
            return f"raw {bad}"
    if _raw_max_diff(cap_a, cap_n) > VECTOR_SCORE_TOL:
        return "raw score difference exceeds the precision bound"
    return None


def _raw_max_diff(cap_a: list, cap_n: list) -> float:
    return max(
        (
            abs(a["score"] - b["score"])
            for x, y in zip(cap_a, cap_n)
            for a, b in zip(x["results"], y["results"])
        ),
        default=0.0,
    )


class _Aql:
    def __init__(self, aql: Any, limits: dict):
        self._aql, self._limits = aql, limits

    def execute(self, query: str, **kw: Any) -> Any:
        return self._aql.execute(query, **{**self._limits, **kw})

    def __getattr__(self, name: str) -> Any:
        return getattr(self._aql, name)


class _BoundedDb:
    """``StandardDatabase`` proxy whose ``aql.execute`` always carries server-side limits."""

    def __init__(self, db: Any, limits: dict):
        self._db = db
        self.aql = _Aql(db.aql, limits)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)


class LiveJudge:
    """Read-only Arango + Neo4j clients plus the imported live comparators.

    Args:
        arango_password: Battery Arango root password (test.env).
        neo4j_password: Test Neo4j password (test.env).
        database: Arango database from the dataset manifest.
        dataset: Dataset name (locates ``dangling_edges.json``).
    """

    def __init__(self, arango_password: str, neo4j_password: str, database: str, dataset: str):
        from tests.neo4j_eval.safety import assert_test_endpoint

        from tests import test_neo4j_kg_client as tk

        for url in (ARANGO_URL, NEO4J_URI):
            assert_test_endpoint(url)
        self.tk = tk
        config.KG_SCHEMA = "v3"
        self.arango = ArangoKGClient(ARANGO_URL, database, "root", arango_password, timeout=120.0)
        self.neo = Neo4jKGClient(NEO4J_URI, "neo4j", neo4j_password, "neo4j", 120.0)
        self._raw_db = self.arango._db
        self.arango._db = _BoundedDb(self._raw_db, GENERAL_LIMITS)
        self.runner = None
        self.dangling = tk._load_dangling(Path(tk.SCRATCH) / dataset / "dangling_edges.json")

    def close(self) -> None:
        """Close the Neo4j driver."""
        self.neo.close()

    # -- helpers ---------------------------------------------------------------------

    def edge_bands(self, keys: list[str]) -> dict[str, tuple]:
        """``{edge key: (confidence, provenance count)}`` read from the Arango edge docs.

        Args:
            keys: Edge ``_key`` values.

        Returns:
            Mapping (keys absent from Arango are omitted).
        """
        coll = config.kg_collections()["relationships"]
        rows = self.tk._aql(
            self.arango,
            "FOR k IN @keys LET e = DOCUMENT(@coll, k) FILTER e != null "
            "RETURN [k, e.confidence, LENGTH(e.provenance || [])]",
            keys=sorted(keys),
            coll=coll,
        )
        return {k: (c, p) for k, c, p in rows}

    def _swap(self, ea: set[str], en: set[str], key_of: Any) -> dict:
        removed_ids, added_ids = sorted(ea - en), sorted(en - ea)
        bands = self.edge_bands(removed_ids + added_ids)
        missing = [k for k in removed_ids + added_ids if k not in bands]
        if missing:
            return {"ok": False, "reason": f"edge(s) not found in Arango: {missing[:5]}"}
        return edge_tuples_match(
            {k: key_of(bands[k]) for k in removed_ids}, {k: key_of(bands[k]) for k in added_ids}
        )

    def _dangling_keys(self) -> set[str]:
        return {i.rsplit("/", 1)[-1] for i in self.dangling.ids}

    # -- explainers (each returns {explained, reason, evidence}) ---------------------

    def explain_find(self, text: str, limit: int, a_rows: list, n_rows: list) -> dict:
        """Run the live find comparator (oracle, tie truncation, BM25 boundary proofs).

        Args:
            text: Hint text.
            limit: Tool limit.
            a_rows: Arango tool rows.
            n_rows: Neo4j tool rows.

        Returns:
            Explanation record; explained only if the comparator passes.
        """
        tk = self.tk
        try:
            if self.arango.find_entities(text, limit) != a_rows:
                return {
                    "explained": False,
                    "reason": "fresh Arango find differs from the sweep row",
                }
            if self.neo.find_entities(text, limit) != n_rows:
                return {"explained": False, "reason": "fresh Neo4j find differs from the sweep row"}
            boundary = tk._boundary_rank(tk._arango_rank_histogram(self.arango, text))
            tk._assert_find_parity(
                tk._adjust_find(a_rows, text, self.dangling),
                n_rows,
                text,
                limit,
                boundary,
                tk._live_oracle(self.arango, self.neo, text, limit, self.dangling),
            )
        except Exception as exc:  # noqa: BLE001 - any failure => not provably a tie
            return {"explained": False, "reason": f"find comparator failed: {exc}"}
        return {
            "explained": True,
            "reason": "find parity holds modulo proven tie truncation / BM25 boundary",
            "evidence": {
                "boundary_rank": boundary,
                "arango": [r["id"] for r in a_rows],
                "neo4j": [r["id"] for r in n_rows],
            },
        }

    def explain_neighbors(self, eid: str, args: dict, ra: dict, rn: dict) -> dict:
        """Run the live neighbors comparator and the one-for-one (confidence, provenance) check.

        Args:
            eid: Entity id.
            args: Tool args (``depth``, ``limit``, optional ``types``, ``coverage_only``).
            ra: Arango tool result.
            rn: Neo4j tool result.

        Returns:
            Explanation record.
        """
        tk = self.tk
        kw = {
            "depth": args.get("depth", 1),
            "limit": args.get("limit", 100),
            "coverage_only": args.get("coverage_only", False),
        }
        if args.get("types"):
            kw["types"] = args["types"]
        try:
            fresh_a = tk._arango_neighbors(self.arango, self.dangling, eid, **kw)
            fresh_n = self.neo.neighbors(eid, **kw)
            dk0 = self._dangling_keys()
            if {e["id"] for e in fresh_n["edges"]} != {e["id"] for e in rn["edges"]}:
                return {
                    "explained": False,
                    "reason": "fresh Neo4j neighbors differ from the sweep row",
                }
            if {e["id"] for e in fresh_a["edges"]} != {e["id"] for e in ra["edges"]} - dk0:
                return {
                    "explained": False,
                    "reason": "fresh Arango neighbors differ from the sweep row",
                }
            tk._assert_neighbors_parity(
                fresh_a,
                fresh_n,
                kw["limit"],
                tk._live_neighbors_oracle(
                    self.arango,
                    eid,
                    kw["depth"],
                    kw.get("types"),
                    kw["coverage_only"],
                    self.dangling,
                ),
                (eid, kw),
            )
        except Exception as exc:  # noqa: BLE001 - any failure => not provably a tie
            return {"explained": False, "reason": f"neighbors comparator failed: {exc}"}
        dk = self._dangling_keys()
        ea = {e["id"] for e in ra["edges"]} - dk
        en = {e["id"] for e in rn["edges"]} - dk
        swap = self._swap(ea, en, lambda b: (tk._ck(b[0]), b[1]))
        return {
            "explained": swap["ok"],
            "reason": swap["reason"],
            "evidence": {"comparator": "passed", "key": "(confidence, provenance count)", **swap},
        }

    def bind_runner(self, runner: Any) -> None:
        """Receive the sweep's per-store subprocess runner (for counterfactual replays)."""
        self.runner = runner

    def _seed(
        self, client: Any, hints: list[str], edge_budget: int, forced: dict | None = None
    ) -> list[tuple]:
        """``[(variant id, n_slots)]`` exactly as ``enrich._kg_fetch`` seeds and allocates.

        Args:
            client: KG client to ask for seeds.
            hints: Entity hints.
            edge_budget: Tool ``edge_budget``.
            forced: Optional ``{hint: find rows}`` used instead of ``client`` for those hints.
        """
        seeded = [
            (i, e)
            for i, h in enumerate(hints)
            for e in (
                forced[h][:ENRICH_SEED_LIMIT]
                if forced and h in forced
                else client.find_entities(h, limit=ENRICH_SEED_LIMIT)
            )
        ]
        concepts = _budget.group_concepts(seeded)
        slots = _budget.allocate_budget(concepts, edge_budget)
        out = []
        for c, n in zip(concepts, slots + [0] * (len(concepts) - len(slots))):
            out += [(v["id"], n) for v in c.variants]
        return out

    def _pool_proof(self, q: dict, forced: dict | None = None) -> dict:
        """Seeds equal + every variant's stratified pool tie-equivalent on both stores.

        The pools handed to ``_assert_strat_parity`` are kept and returned, so a later
        counterfactual replays exactly the pools that were proven (Arango's tie order can
        vary between calls, so they are never refetched).

        Args:
            q: Battery query.
            forced: Optional ``{hint: find rows}`` seeds used for BOTH stores.

        Returns:
            ``{ok, kind, reason, variants, pools_a, pools_n}``; ``kind`` is ``seeds`` when
            the seed sets differ.
        """
        tk = self.tk
        hints = q.get("entity_hints") or _extract_hints(q["query"])
        preds = [p.upper() for p in q["predicates"]] if q.get("predicates") else None
        out: dict = {"ok": False, "kind": "other", "variants": [], "pools_a": {}, "pools_n": {}}
        try:
            seed_a = self._seed(self.arango, hints, q["edge_budget"], forced)
            seed_n = self._seed(self.neo, hints, q["edge_budget"], forced)
            if seed_a != seed_n:
                return {
                    **out,
                    "kind": "seeds",
                    "reason": f"enrich seeds/slot allocation differ: {seed_a} vs {seed_n}",
                }
            for vid, n_slots in seed_a:
                if n_slots <= 0:
                    continue
                kw = dict(
                    per_predicate=ENRICH_PER_PREDICATE,
                    overall=max(2 * n_slots, 20),
                    predicates=preds,
                    coverage_only=True,
                )
                oracle = tk._live_strat_oracle(self.arango, vid, preds, True, self.dangling)
                pa = tk._arango_strat(self.arango, self.dangling, vid, **kw)
                pn = self.neo.neighbors_stratified(vid, **kw)
                tk._assert_strat_parity(pa, pn, ENRICH_PER_PREDICATE, kw["overall"], oracle, vid)
                out["variants"].append((vid, kw))
                out["pools_a"][vid], out["pools_n"][vid] = pa, pn
        except Exception as exc:  # noqa: BLE001 - any failure => not provably a tie
            return {**out, "reason": f"stratified pool comparator failed: {exc}"}
        if not out["variants"]:
            return {**out, "reason": "no stratified variant was checked (empty pool proof)"}
        return {**out, "ok": True, "reason": "pools tie-equivalent"}

    def _pool_swaps(self, pp: dict) -> tuple[list, str | None]:
        """Swapped pool edges with evidence; a reason if a swap leaves its confidence tie group."""
        swapped: list = []
        for vid, _kw in pp["variants"]:
            ia = {e["id"]: e for e in pp["pools_a"][vid]["edges"]}
            inn = {e["id"]: e for e in pp["pools_n"][vid]["edges"]}
            only_a, only_n = sorted(set(ia) - set(inn)), sorted(set(inn) - set(ia))
            # Pool union sizes may legitimately differ under ties (the comparator proved
            # legality); swapped edges must still sit in the same confidence tie group(s).
            if {coalesced(ia[k].get("confidence")) for k in only_a} != {
                coalesced(inn[k].get("confidence")) for k in only_n
            }:
                return swapped, f"pool swap for {vid} is not within confidence ties"
            for side, ids, src in (("arango_only", only_a, ia), ("neo4j_only", only_n, inn)):
                swapped += [
                    {
                        "variant": vid,
                        "side": side,
                        "id": k,
                        "confidence": src[k].get("confidence"),
                        "quote_chars": len(src[k].get("source_quote") or ""),
                        "est_tokens": _budget.estimate_tokens(src[k]),
                    }
                    for k in ids
                ]
        return swapped, None

    def _replay(
        self, q: dict, run_a: tuple, run_n: tuple, ra: dict, rn: dict, swapped: list
    ) -> dict:
        """Two-way counterfactual with exact equality against each store's ACTUAL output.

        Args:
            q: Battery query.
            run_a: ``(pools, seeds)`` for the Arango-backed replay (must reproduce ``rn``).
            run_n: ``(pools, seeds)`` for the Neo4j-backed replay (must reproduce ``ra``).
            ra: Arango's actual enrich result.
            rn: Neo4j's actual enrich result.
            swapped: Pool-swap evidence to attach.
        """
        dk = self._dangling_keys()
        out_a, out_n = self._cf("arango_qdrant", q, *run_a), self._cf("neo4j", q, *run_n)
        got_a, got_n = self._edge_lists(out_a), self._edge_lists(out_n)
        want_n, want_a = self._edge_lists(rn), self._edge_lists(ra, dk)
        ev = {
            "swapped_pool_edges": swapped,
            "arango_actual_returned": sum(len(e) for _, e in want_a),
            "neo4j_actual_returned": sum(len(e) for _, e in want_n),
            "chunk_replay": chunk_replay(out_a, out_n, ra, rn),
        }
        ok_a, ok_n = got_a == want_n, got_n == want_a
        if not (ok_a and ok_n):
            vres = self._vector_precision(
                q, run_a, run_n, ra, rn, (got_a, got_n), (want_a, want_n), swapped
            )
            if vres is not None:
                return vres  # evidence only: where the replays part from the actual output
            ev["replay_vs_actual"] = {
                "arango_backed_extra": [
                    (c, sorted(set(g) - set(w))) for (c, g), (_, w) in zip(got_a, want_n)
                ],
                "arango_backed_missing": [
                    (c, sorted(set(w) - set(g))) for (c, g), (_, w) in zip(got_a, want_n)
                ],
                "neo4j_backed_extra": [
                    (c, sorted(set(g) - set(w))) for (c, g), (_, w) in zip(got_n, want_a)
                ],
                "neo4j_backed_missing": [
                    (c, sorted(set(w) - set(g))) for (c, g), (_, w) in zip(got_n, want_a)
                ],
            }
            ev["vector_half"] = self._vector_half_evidence(ra, rn)
        ev["arango_backed_with_neo4j_pools_reproduces_neo4j"] = ok_a
        ev["neo4j_backed_with_arango_pools_reproduces_arango"] = ok_n
        if ok_a and ok_n:
            return {
                "explained": True,
                "evidence": ev,
                "reason": (
                    "both counterfactual replays reproduce the other store's actual output exactly"
                ),
            }
        which = [
            n
            for n, ok in (
                ("Arango-backed (Neo4j pools) != Neo4j actual", ok_a),
                ("Neo4j-backed (Arango pools) != Arango actual", ok_n),
            )
            if not ok
        ]
        return {
            "explained": False,
            "evidence": ev,
            "reason": "counterfactual mismatch: " + "; ".join(which),
        }

    def _vector_precision(self, q, run_a, run_n, ra, rn, pool_only, wants, swapped) -> dict | None:
        """Second-chance counterfactual: also substitute the other store's vector results.

        Only tried after the pool-only replay failed, and only when both stores' vector
        halves carry identical chunk ids in identical order with identical texts and the
        scores differ by at most ``VECTOR_SCORE_TOL`` (float32 SIMD vs float64 cosine).
        The raw ``search`` results of each store are captured from its own unforced
        enrich run; Arango-backed enrich fed Neo4j's pools AND Neo4j's raw vector
        results must reproduce Neo4j's actual output exactly, and the reverse.

        Returns:
            An explanation record, or ``None`` when the vector halves are not comparable
            (the pool-only refusal then stands).
        """
        (pool_a, pool_n), (want_a, want_n) = pool_only, wants
        check = self._vector_half_evidence(ra, rn)
        if not (
            check["same_chunk_ids"] and check["texts_equal"] and check["payload_equal_except_score"]
        ):
            return None
        if check["max_abs_score_diff"] is None or check["max_abs_score_diff"] > VECTOR_SCORE_TOL:
            return None
        cap_a = self._cf("arango_qdrant", q, capture=True).get("__vector_capture__", [])
        cap_n = self._cf("neo4j", q, capture=True).get("__vector_capture__", [])
        bad = _raw_vector_mismatch(cap_a, cap_n)
        if bad:
            return None
        out_a = self._cf("arango_qdrant", q, *run_a, vector=cap_n)
        out_n = self._cf("neo4j", q, *run_n, vector=cap_a)
        got_a, got_n = self._edge_lists(out_a), self._edge_lists(out_n)
        ok_a, ok_n = got_a == want_n, got_n == want_a
        flipped = {
            "arango_backed_pool_only_extra": [
                (c, sorted(set(g) - set(w))) for (c, g), (_, w) in zip(pool_a, want_n)
            ],
            "arango_backed_pool_only_missing": [
                (c, sorted(set(w) - set(g))) for (c, g), (_, w) in zip(pool_a, want_n)
            ],
            "neo4j_backed_pool_only_extra": [
                (c, sorted(set(g) - set(w))) for (c, g), (_, w) in zip(pool_n, want_a)
            ],
            "neo4j_backed_pool_only_missing": [
                (c, sorted(set(w) - set(g))) for (c, g), (_, w) in zip(pool_n, want_a)
            ],
        }
        ev = {
            "swapped_pool_edges": swapped,
            "vector_half": check,
            "flipped_edges": flipped,
            "max_raw_score_diff": _raw_max_diff(cap_a, cap_n),
            "chunk_replay": chunk_replay(out_a, out_n, ra, rn),
            "arango_backed_with_neo4j_pools_and_vector_reproduces_neo4j": ok_a,
            "neo4j_backed_with_arango_pools_and_vector_reproduces_arango": ok_n,
        }
        if ok_a and ok_n:
            return {
                "explained": True,
                "evidence": ev,
                "reason": (
                    "explained: vector-score precision (both replays with the other store's "
                    "pools and raw vector results reproduce its actual output exactly)"
                ),
            }
        return {
            "explained": False,
            "evidence": ev,
            "reason": (
                "counterfactual mismatch even with the other store's vector results substituted"
            ),
        }

    @staticmethod
    def _vector_half_evidence(ra: dict, rn: dict) -> dict:
        """Does the vector half (which shares the response ceiling with the KG half) differ?"""
        ca, cn = ra.get("vector_chunks", []), rn.get("vector_chunks", [])
        same_ids = [c["id"] for c in ca] == [c["id"] for c in cn]
        text_equal = same_ids and all(a["text"] == b["text"] for a, b in zip(ca, cn))
        payload_equal = _payload_mismatch(ca, cn) is None
        scores = [(a["score"], b["score"]) for a, b in zip(ca, cn)] if same_ids else []
        return {
            "same_chunk_ids": same_ids,
            "texts_equal": text_equal,
            "payload_equal_except_score": payload_equal,
            "est_tokens": {
                "arango": _budget.estimate_tokens(ca),
                "neo4j": _budget.estimate_tokens(cn),
            },
            "scores_serialized_differently": any(repr(a) != repr(b) for a, b in scores),
            "max_abs_score_diff": max((abs(a - b) for a, b in scores), default=None),
        }

    def explain_enrich(self, q: dict, ra: dict, rn: dict) -> dict:
        """Prove an enrich KG-half diff is a tie effect, else refuse.

        EVERY diff goes through the two-way counterfactual replay of the unchanged production
        ``enrich`` (selection is by query relevance, so a confidence multiset proves nothing):
        Arango-backed enrich fed Neo4j's proven pools must equal Neo4j's actual output exactly,
        and Neo4j-backed enrich fed Arango's proven pools must equal Arango's actual output.

        Args:
            q: Battery query.
            ra: Arango enrich result.
            rn: Neo4j enrich result.

        Returns:
            Explanation record.
        """
        try:
            pp = self._pool_proof(q)
            if pp["kind"] == "seeds":
                return self._seed_tie(q, ra, rn)
            if not pp["ok"]:
                return {"explained": False, "reason": pp["reason"]}
            swapped, bad = self._pool_swaps(pp)
            if bad:
                return {"explained": False, "reason": bad}
            return self._replay(q, (pp["pools_n"], None), (pp["pools_a"], None), ra, rn, swapped)
        except Exception as exc:  # noqa: BLE001
            return {
                "explained": False,
                "reason": f"counterfactual raised {type(exc).__name__}: {exc}",
            }

    def _cf(
        self,
        store: str,
        q: dict,
        pools: dict | None = None,
        seeds: dict | None = None,
        vector: list | None = None,
        capture: bool = False,
    ) -> dict:
        """Run production enrich in ``store``'s worker with pools/seeds/vectors substituted."""
        enrich_args = {
            "query": q["query"],
            "entity_hints": q.get("entity_hints"),
            "top_k": q["top_k"],
            "edge_budget": q["edge_budget"],
            "predicates": q.get("predicates"),
        }
        plan = [
            {
                "key": "cf",
                "tool": "__enrich_cf__",
                "args": {
                    "enrich": enrich_args,
                    "pools": pools,
                    "seeds": seeds,
                    "vector": vector,
                    "capture": capture,
                },
            }
        ]
        out = self.runner(store, plan)["cf"]
        if "error" in out:
            raise RuntimeError(f"counterfactual worker ({store}): {out['error']}")
        return out["ok"]

    @staticmethod
    def _edge_lists(r: dict, drop: set[str] = frozenset()) -> list:
        return [
            (m["concept"], [e["id"] for e in m["edges"] if e["id"] not in drop])
            for m in r["kg_matches"]
        ]

    def _seed_tie(self, q: dict, ra: dict, rn: dict) -> dict:
        """Seed difference through a find tie: replay each store with the OTHER store's seeds.

        Requires the live find comparator to pass at the seed limit (3) for every hint whose
        seeds differ. Then, with each seed set proven pool-equivalent on both stores,
        Arango-backed enrich fed Neo4j's seeds AND Neo4j's pools must reproduce Neo4j's
        actual output exactly, and Neo4j-backed enrich fed Arango's seeds AND Arango's pools
        must reproduce Arango's actual output exactly.
        """
        hints = q.get("entity_hints") or _extract_hints(q["query"])
        rows_a = {h: self.arango.find_entities(h, limit=ENRICH_SEED_LIMIT) for h in hints}
        rows_n = {h: self.neo.find_entities(h, limit=ENRICH_SEED_LIMIT) for h in hints}
        differing = [
            h for h in hints if [r["id"] for r in rows_a[h]] != [r["id"] for r in rows_n[h]]
        ]
        finds = {}
        for h in differing:
            f = self.explain_find(h, ENRICH_SEED_LIMIT, rows_a[h], rows_n[h])
            if not f["explained"]:
                return {
                    "explained": False,
                    "reason": f"seed find diff for {h!r} is not a proven tie: {f['reason']}",
                }
            finds[h] = {
                "arango": [r["id"] for r in rows_a[h]],
                "neo4j": [r["id"] for r in rows_n[h]],
            }
        if not differing:
            return {
                "explained": False,
                "reason": "seed difference not reproducible from fresh find results",
            }
        pp_n = self._pool_proof(q, forced=rows_n)
        pp_a = self._pool_proof(q, forced=rows_a)
        for name, pp in (("Neo4j seeds", pp_n), ("Arango seeds", pp_a)):
            if not pp["ok"]:
                return {"explained": False, "reason": f"{name}: {pp['reason']}"}
        sw_n, bad_n = self._pool_swaps(pp_n)
        sw_a, bad_a = self._pool_swaps(pp_a)
        if bad_n or bad_a:
            return {"explained": False, "reason": bad_n or bad_a}
        res = self._replay(
            q, (pp_n["pools_n"], rows_n), (pp_a["pools_a"], rows_a), ra, rn, sw_n + sw_a
        )
        res.setdefault("evidence", {})["find_ties"] = finds
        if res["explained"]:
            res["reason"] = "tie-induced seed difference: " + res["reason"]
        return res

    def explain_path(self, a: str, b: str, max_hops: int, ra: dict, rn: dict) -> dict:
        """Run the live path comparator and check class + length equality.

        Args:
            a: From entity id.
            b: To entity id.
            max_hops: Tool ``max_hops``.
            ra: Arango tool result.
            rn: Neo4j tool result.

        Returns:
            Explanation record; explained only if both are usable paths of equal length
            (or both abstain with the same reason class) and each is legal for its own
            live candidate stream (hub ceiling, Release, coverage rules).
        """
        tk = self.tk
        raw = self.arango._db
        self.arango._db = tk._LimitedDb(self._raw_db)  # path limits: 15 s / 2 GB
        try:
            ca, cn, gn = tk._assert_path_parity(
                self.arango, self.neo, a, b, max_hops=max_hops, coverage_only=False, d=self.dangling
            )
            if _path_sig(gn) != _path_sig(rn):
                return {"explained": False, "reason": "fresh Neo4j path differs from the sweep row"}
            ga = self.arango.shortest_path(a, b, max_hops, False)
            if _path_sig(ga) != _path_sig(ra):
                return {
                    "explained": False,
                    "reason": "fresh Arango path differs from the sweep row",
                }
        except Exception as exc:  # noqa: BLE001
            return {
                "explained": False,
                "reason": f"path comparator failed: {type(exc).__name__}: {exc}",
            }
        finally:
            self.arango._db = raw
        both_path = (
            ca in PATH_CLASSES
            and cn in PATH_CLASSES
            and not ra.get("abstained")
            and not rn.get("abstained")
        )
        both_abstain = (
            ca in ABSTAIN_CLASSES
            and cn in ABSTAIN_CLASSES
            and ra.get("abstained")
            and rn.get("abstained")
        )
        ev = {
            "arango_class": ca,
            "neo4j_class": cn,
            "arango_len": len(ra.get("edges", [])),
            "neo4j_len": len(rn.get("edges", [])),
        }
        if both_path and ev["arango_len"] == ev["neo4j_len"]:
            return {
                "explained": True,
                "reason": "both usable paths of equal length, each legal",
                "evidence": ev,
            }
        if both_abstain and _reason_class(ra["reason"]) == _reason_class(rn["reason"]):
            return {"explained": True, "reason": "both abstain, same reason class", "evidence": ev}
        return {"explained": False, "reason": f"classes/lengths not equivalent: {ev}"}


PATH_CLASSES = frozenset({"path", "path-tie", "path-unlisted"})
ABSTAIN_CLASSES = frozenset({"abstain", "abstain-tie"})


def _path_sig(res: dict | None) -> tuple:
    """Comparable signature of a ``shortest_path`` / ``kg_path`` result (None = no path)."""
    if not res:
        return ("none",)
    return (
        bool(res.get("abstained")),
        tuple(
            f"{e.get('source')}|{e.get('predicate')}|{e.get('target')}"
            for e in res.get("edges", [])
        ),
        res.get("reason"),
    )


def _reason_class(reason: str) -> tuple:
    import re

    nums = [int(x) for x in re.findall(r"\d+", reason)]
    return (nums[2] > 0, nums[3] > 0)  # (release-mediated paths, hub-crossing paths)


def load_dangling_json(path: Path) -> list:
    """Read the loader's dangling list (for tests and tooling)."""
    return json.loads(path.read_text()) if path.exists() else []


def _extract_hints(query: str) -> list[str]:
    """``enrich._extract_entity_hints`` without the SDK/local ``qdrant_client`` name clash.

    ``mcp/qdrant_client.py`` shadows the Qdrant SDK; when the SDK is already preloaded
    (the live launcher does that) importing ``enrich`` fails. The local module is
    swapped in for the duration of the import only.
    """
    import importlib.util
    import sys

    mcp_dir = Path(__file__).resolve().parent.parent.parent
    saved = {
        k: v
        for k, v in sys.modules.items()
        if k == "qdrant_client" or k.startswith("qdrant_client.")
    }
    for k in saved:
        del sys.modules[k]
    try:
        spec = importlib.util.spec_from_file_location("qdrant_client", mcp_dir / "qdrant_client.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["qdrant_client"] = mod
        spec.loader.exec_module(mod)
        from enrich import _extract_entity_hints

        return _extract_entity_hints(query)
    finally:
        for k in [k for k in sys.modules if k == "qdrant_client" or k.startswith("qdrant_client.")]:
            del sys.modules[k]
        sys.modules.update(saved)
