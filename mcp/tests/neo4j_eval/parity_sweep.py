"""Tool-level parity sweep: embeddington's real MCP tools on Arango+Qdrant vs Neo4j (#149).

Each store's tool calls run in their OWN subprocess (``--worker``) because
``config`` is read at import time and the store is chosen by
``EMBEDDINGTON_STORE``; a store can never be switched inside one process. The
parent builds a clean environment per store (inherited ``ARANGO_*``/``QDRANT_*``/
``NEO4J_*`` removed, so the login shell's PROD ``ARANGO_ROOT_PASSWORD`` never
reaches a child), asserts every URL is a test endpoint, collects each child's
JSON, and compares.

Verdict (spec §5.6)::

    PASS    every comparison holds: chunk top-k Jaccard >= 0.95, grounding tier
            and identifier-literal hit equal, every KG diff explained. An enrich
            chunk-Jaccard miss is cleared only as a budget trim after a PROVEN edge
            tie (vector_search Jaccard 1.0 and both replays reproduce the other
            store's chunk ids exactly; see ``explain_chunk_diff``).
    FAIL    at least one comparison failed or has an UNEXPLAINED diff.
    FAILED  a store errored / the run was incomplete -- never PASS.

A diff is explained in exactly two ways, each listed in its own bucket and never
hidden or counted as a failure:

* the source's dangling edges (``<scratch>/<dataset>/dangling_edges.json``),
  which Neo4j cannot store;
* a PROVEN tie: the CLI run passes a judge
  (:class:`tests.neo4j_eval.tie_explain.LiveJudge`) that replays the production
  comparator / enrich pipeline with the other store's pools substituted; a find,
  neighbors, path or enrich edge diff is cleared only when both counterfactual
  replays reproduce the other store's actual output exactly (``tie_evidence``),
  and an enrich chunk diff only via ``explain_chunk_diff`` (see above).

Every other diff is "unexplained" and fails its comparison.

Ontology metrics (``tests/ontology_metrics.py``) are AQL-coupled to a
python-arango handle, so they are reported as skipped rather than rewritten.

CLI (live, controller-run)::

    python -m tests.neo4j_eval.parity_sweep --dataset P
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from tests.neo4j_eval.safety import SCRATCH_ROOT, assert_test_endpoint, secure_scratch_root

SCRATCH = SCRATCH_ROOT
RESULTS_DIR = Path(__file__).resolve().parent.parent / "battery_results"
MCP_DIR = Path(__file__).resolve().parent.parent.parent
STORES = ("arango_qdrant", "neo4j")
JACCARD_MIN = 0.95
PATH_MAX_HOPS = 4
MAX_PATH_PAIRS = 12
FIND_LIMIT = 10
WORKER_TIMEOUT_S = 3600

# Allowlist: only these parent variables reach a child; everything else (tokens,
# prod passwords, ARANGO_*/QDRANT_*/NEO4J_*) is dropped.
_ALLOWED_NAMES = frozenset({"PATH", "HOME", "LANG", "VIRTUAL_ENV", "PYTHONPATH", "TMPDIR"})
_ALLOWED_PREFIXES = ("LC_",)

Runner = Callable[[str, list[dict]], dict[str, dict]]


# --------------------------------------------------------------------------- env


def _extra_collections(collection: str) -> str:
    """``EXTRA_QDRANT_COLLECTIONS`` value allowlisting a non-default dataset collection.

    ``config`` only knows ``technology``; a dataset staged elsewhere (C is
    ``technology_c``) must be added as ``name:embed_index`` (the right side is the embed
    index, here the ``technology`` bge-m3 index) or the server refuses to import.

    Args:
        collection: Manifest ``qdrant_collection``.

    Returns:
        ``""`` for ``technology``, else ``"<collection>:technology"``.
    """
    return "" if collection == "technology" else f"{collection}:technology"


def store_env(
    store: str, manifest: dict, test_env: dict[str, str], base_env: dict[str, str] | None = None
) -> dict[str, str]:
    """Build the clean subprocess environment for one store.

    Args:
        store: ``arango_qdrant`` or ``neo4j``.
        manifest: Dataset manifest (``qdrant_collection``, ``arango_database``).
        test_env: Parsed ``test.env`` (``ARANGO_ROOT_PASSWORD``, ``NEO4J_PASSWORD``).
        base_env: Environment to start from (default ``os.environ``); every
            ``ARANGO_*``/``QDRANT_*``/``NEO4J_*`` key is removed from it first.

    Returns:
        The environment for the child process.

    Raises:
        ValueError: On an unknown store.
        UnsafeEndpointError: If any URL is not an allowed test endpoint.
    """
    if store not in STORES:
        raise ValueError(f"unknown store {store!r}")
    env = {
        k: v
        for k, v in (os.environ if base_env is None else base_env).items()
        if k in _ALLOWED_NAMES or k.startswith(_ALLOWED_PREFIXES)
    }
    env.update(
        {
            "EMBED_URL": "http://localhost:18100/embed",
            "EMBEDDINGTON_KG_SCHEMA": "v3",
            "DEFAULT_QDRANT_COLLECTION": manifest["qdrant_collection"],
            "EXTRA_QDRANT_COLLECTIONS": _extra_collections(manifest["qdrant_collection"]),
            "EMBEDDINGTON_STORE": store,
            # Never let a default point a child at prod (6333/8529), whichever store it uses.
            "QDRANT_URL": "http://localhost:19411",
            "ARANGO_URL": "http://localhost:19412",
            "ARANGO_USER": "root",
            "ARANGO_DATABASE": manifest["arango_database"],
            # Present-but-empty beats mcp/.env: server loads it with override=False, so an
            # explicit empty value stops the file injecting a key/password into the child.
            "QDRANT_API_KEY": "",
            "ARANGO_ROOT_PASSWORD": "",
        }
    )
    if store == "arango_qdrant":
        env["ARANGO_PASSWORD"] = test_env["ARANGO_ROOT_PASSWORD"]
    else:
        # Sentinel: stops server's fallback from reading a consumer/.env prod password.
        env["ARANGO_PASSWORD"] = "unused-in-neo4j-store"
        env.update(
            {
                "NEO4J_URI": "bolt://localhost:19414",
                "NEO4J_USER": "neo4j",
                "NEO4J_PASSWORD": test_env["NEO4J_PASSWORD"],
                "NEO4J_DATABASE": "neo4j",
            }
        )
    for key in ("EMBED_URL", "QDRANT_URL", "ARANGO_URL", "NEO4J_URI"):
        if key in env:
            assert_test_endpoint(env[key].replace("bolt://", "http://"))
    return env


def load_dangling_keys(path: Path) -> set[str]:
    """Read the loader's ``dangling_edges.json`` into a set of edge ``_key``s.

    Args:
        path: ``<scratch>/<dataset>/dangling_edges.json``.

    Returns:
        Edge keys (collection prefix stripped); empty if the file is absent.
    """
    if not path.exists():
        return set()
    keys: set[str] = set()
    for rec in json.loads(path.read_text()):
        raw = rec.get("id") or rec.get("_id") or rec.get("_key") or ""
        if raw:
            keys.add(str(raw).rsplit("/", 1)[-1])
    return keys


# ------------------------------------------------------------------------- plan


def build_phase1(queries: list[dict]) -> list[dict]:
    """Calls whose arguments are known up front: enrich, vector_search, find, schema.

    Args:
        queries: Battery query dicts.

    Returns:
        List of ``{key, tool, args}`` calls, identical for both stores.
    """
    plan: list[dict] = [{"key": "schema", "tool": "kg_schema", "args": {}}]
    hints: list[str] = []
    for q in queries:
        plan.append(
            {
                "key": f"enrich::{q['name']}",
                "tool": "enrich",
                "args": {
                    "query": q["query"],
                    "entity_hints": q.get("entity_hints"),
                    "top_k": q["top_k"],
                    "edge_budget": q["edge_budget"],
                    "predicates": q.get("predicates"),
                },
            }
        )
        plan.append(
            {
                "key": f"vector::{q['name']}",
                "tool": "vector_search",
                "args": {"query": q["query"], "limit": q["top_k"]},
            }
        )
        for h in q.get("entity_hints") or []:
            if h not in hints:
                hints.append(h)
    for h in hints:
        plan.append(
            {
                "key": f"find::{h}",
                "tool": "kg_find_entities",
                "args": {"text": h, "limit": FIND_LIMIT},
            }
        )
    return plan


def pick_entities(
    queries: list[dict], baseline: dict[str, dict]
) -> tuple[dict[str, str], list, list[dict]]:
    """Choose entity ids and path pairs from the baseline (Arango) find results.

    Args:
        queries: Battery queries.
        baseline: Phase-1 outcomes of the baseline store.

    Returns:
        ``(hint -> top entity id, [(from_id, to_id), ...], skipped)``; pairs are
        all distinct hint-id pairs within one query, capped at ``MAX_PATH_PAIRS``;
        ``skipped`` lists ``{hint, reason}`` for hints the baseline found nothing for.
    """
    ids: dict[str, str] = {}
    for key, out in baseline.items():
        if key.startswith("find::") and "ok" in out and out["ok"].get("entities"):
            ids[key[len("find::") :]] = out["ok"]["entities"][0]["id"]
    skipped = [
        {"hint": key[len("find::") :], "reason": "baseline find returned no entities"}
        for key, out in baseline.items()
        if key.startswith("find::") and "ok" in out and not out["ok"].get("entities")
    ]
    pairs: list[tuple[str, str]] = []
    for q in queries:
        found = [ids[h] for h in q.get("entity_hints") or [] if h in ids]
        for i, a in enumerate(found):
            for b in found[i + 1 :]:
                if a != b and (a, b) not in pairs:
                    pairs.append((a, b))
    return ids, pairs[:MAX_PATH_PAIRS], skipped


def build_phase2(ids: dict[str, str], pairs: list) -> list[dict]:
    """Calls that need entity ids: get_entity, neighbors, path.

    Args:
        ids: ``hint -> entity id`` from :func:`pick_entities`.
        pairs: Entity-id pairs for ``kg_path``.

    Returns:
        List of ``{key, tool, args}`` calls.
    """
    plan: list[dict] = []
    for eid in sorted(set(ids.values())):
        plan.append({"key": f"get::{eid}", "tool": "kg_get_entity", "args": {"entity_id": eid}})
        plan.append(
            {
                "key": f"neighbors::{eid}",
                "tool": "kg_neighbors",
                "args": {"entity_id": eid, "depth": 1, "limit": 100},
            }
        )
    for a, b in pairs:
        plan.append(
            {
                "key": f"path::{a}->{b}",
                "tool": "kg_path",
                "args": {"from_id": a, "to_id": b, "max_hops": PATH_MAX_HOPS},
            }
        )
    return plan


# ----------------------------------------------------------------------- compare


def jaccard(a: set, b: set) -> float:
    """Jaccard similarity; two empty sets are identical (1.0).

    Args:
        a: First set.
        b: Second set.

    Returns:
        ``|a & b| / |a | b|``.
    """
    return 1.0 if not (a or b) else len(a & b) / len(a | b)


def edge_key(e: dict) -> str:
    """Stable identity of a returned edge: its ``id`` (``_key``), else its endpoints.

    Args:
        e: Edge dict from a tool response.

    Returns:
        ``id`` or ``source|predicate|target`` (path edges carry no id).
    """
    return (
        str(e["id"]) if e.get("id") else f"{e.get('source')}|{e.get('predicate')}|{e.get('target')}"
    )


def split_diff(a: set[str], b: set[str], dangling: set[str]) -> dict:
    """Diff two id sets, bucketing dangling-source-edge ids as explained.

    Args:
        a: Baseline (Arango) ids.
        b: Candidate (Neo4j) ids.
        dangling: Dangling source edge keys.

    Returns:
        ``{removed, added, explained, unexplained}``; ``removed`` = in a only,
        ``added`` = in b only; ``explained`` = diffs that are dangling edges.
    """
    removed, added = sorted(a - b), sorted(b - a)
    explained = [k for k in removed + added if k.rsplit("/", 1)[-1] in dangling]
    return {
        "removed": removed,
        "added": added,
        "explained": explained,
        "unexplained": [k for k in removed + added if k not in explained],
    }


def _side_error(out: dict | None) -> str | None:
    """Return a store-error description for an outcome, or None if it is healthy."""
    if out is None:
        return "no result recorded"
    if "error" in out:
        return str(out["error"])
    res = out["ok"]
    if isinstance(res, dict):
        if res.get("error"):
            return f"response error: {res['error']}"
        if isinstance(res.get("errors"), dict) and res["errors"]:
            return f"response errors: {res['errors']}"
    return None


def _enrich_edges(res: dict) -> set[str]:
    return {edge_key(e) for m in res.get("kg_matches", []) for e in m.get("edges", [])}


def _haystack(res: dict) -> str:
    parts = [str(c.get("text", "")) for c in res.get("vector_chunks", [])]
    parts += [
        str(e.get("source_quote", ""))
        for m in res.get("kg_matches", [])
        for e in m.get("edges", [])
    ]
    return "\n".join(parts).lower()


def _identifier_tokens(query: str) -> list[str]:
    import hybrid

    return hybrid.extract_identifier_tokens(query)


def compare_query(
    q: dict, p1: dict[str, dict[str, dict]], dangling: set[str], judge: Any = None
) -> dict:
    """Compare one battery query's enrich + vector_search outputs across stores.

    Args:
        q: Battery query dict.
        p1: ``{store: {key: outcome}}`` for phase 1.
        dangling: Dangling source edge keys.

    Returns:
        Per-query record: Jaccards, edge diff, grounding tiers, identifier hits,
        ``verdict`` (PASS/FAIL/FAILED) and ``reasons``.
    """
    name = q["name"]
    a_store, n_store = STORES
    ea, en = p1[a_store].get(f"enrich::{name}"), p1[n_store].get(f"enrich::{name}")
    va, vn = p1[a_store].get(f"vector::{name}"), p1[n_store].get(f"vector::{name}")
    rec: dict[str, Any] = {"name": name}
    errs = {
        f"{s}:{what}": _side_error(o)
        for s, what, o in (
            (a_store, "enrich", ea),
            (n_store, "enrich", en),
            (a_store, "vector", va),
            (n_store, "vector", vn),
        )
        if _side_error(o)
    }
    if errs:
        return {
            **rec,
            "verdict": "FAILED",
            "reasons": [f"store error {k}: {v}" for k, v in errs.items()],
        }
    ra, rn = ea["ok"], en["ok"]
    reasons: list[str] = []
    ids_a = [c["id"] for c in ra.get("vector_chunks", [])]
    ids_n = [c["id"] for c in rn.get("vector_chunks", [])]
    rec["enrich_chunk_jaccard"] = jaccard(set(ids_a), set(ids_n))
    vids_a = [c["id"] for c in va["ok"].get("results", [])]
    vids_n = [c["id"] for c in vn["ok"].get("results", [])]
    rec["vector_jaccard"] = jaccard(set(vids_a), set(vids_n))
    rec["chunk_ids"] = {a_store: ids_a, n_store: ids_n}
    rec["edge_diff"] = split_diff(_enrich_edges(ra), _enrich_edges(rn), dangling)
    if rec["edge_diff"]["unexplained"] and judge is not None:
        verdict = judge.explain_enrich(q, ra, rn)
        if verdict["explained"]:
            rec["edge_diff"]["tie_explained"] = rec["edge_diff"]["unexplained"]
            rec["edge_diff"]["unexplained"] = []
            rec["tie_evidence"] = verdict["evidence"]
        else:
            rec["tie_refused"] = verdict["reason"]
            if verdict.get("evidence"):
                rec["tie_refused_evidence"] = verdict["evidence"]
    if rec["enrich_chunk_jaccard"] < JACCARD_MIN:
        chunk_label = f"enrich_chunk_jaccard {rec['enrich_chunk_jaccard']:.3f} < {JACCARD_MIN}"
        if rec.get("tie_evidence"):  # only an edge diff PROVEN a tie can carry a chunk diff
            cx = explain_chunk_diff(rec, ids_a, ids_n)
            if cx["explained"]:
                rec["enrich_chunk_explained"] = {"reason": cx["reason"], "evidence": cx["evidence"]}
            else:
                rec["enrich_chunk_refused"] = cx["reason"]
                why = f"chunk diff not a proven budget-trim tie effect: {cx['reason']}"
                reasons += [chunk_label, why]
        else:
            reasons.append(chunk_label)
    if rec["vector_jaccard"] < JACCARD_MIN:
        reasons.append(f"vector_jaccard {rec['vector_jaccard']:.3f} < {JACCARD_MIN}")
    if rec["edge_diff"]["unexplained"]:
        reasons.append(f"{len(rec['edge_diff']['unexplained'])} unexplained edge diff(s)")
        if rec.get("tie_refused"):
            reasons.append(f"not a provable tie: {rec['tie_refused']}")
    tier_a, tier_n = ra["grounding"]["tier"], rn["grounding"]["tier"]
    rec["grounding"] = {a_store: tier_a, n_store: tier_n}
    if tier_a != tier_n:
        reasons.append(f"grounding tier {tier_a} != {tier_n}")
    toks = _identifier_tokens(q["query"])
    hit_a = all(t in _haystack(ra) for t in toks) if toks else None
    hit_n = all(t in _haystack(rn) for t in toks) if toks else None
    rec["identifier"] = {"tokens": toks, a_store: hit_a, n_store: hit_n}
    if toks and hit_n is not True:
        reasons.append(f"identifier literal not found on neo4j side (arango: {hit_a})")
    if toks and hit_a is False:
        rec["baseline_anomaly"] = "identifier literal missing on the Arango baseline"
    if not ids_a and not ids_n:
        reasons.append("empty on both stores: zero vector chunks in enrich")
    if not vids_a and not vids_n:
        reasons.append("empty on both stores: zero vector_search results")
    if q.get("entity_hints") and not _enrich_edges(ra) and not _enrich_edges(rn):
        reasons.append("empty on both stores: zero KG edges for a query with entity hints")
    rec["verdict"] = "FAIL" if reasons else "PASS"
    rec["reasons"] = reasons
    return rec


CHUNK_TIE_REASON = "explained: budget trim after proven edge tie"


def explain_chunk_diff(rec: dict, ids_a: list, ids_n: list) -> dict:
    """Explain an enrich chunk-set diff as a budget-trim consequence of a proven edge tie.

    ``budget.trim_to_ceiling`` trims edges to their floors, then vector chunks, to fit one
    token ceiling; tie-equivalent edge sets with different quote lengths leave different
    budget, so a different number of chunks can survive. That is a consequence of the tie
    only when ALL hold (nothing is a tolerance):

    1. the dense lane agrees: ``vector_search`` Jaccard is exactly 1.0;
    2. the enrich KG-half diff was explained by the two-way counterfactual replay (the
       caller only asks when ``rec["tie_evidence"]`` exists; identical edges never get here);
    3. in BOTH directions the replayed ``vector_chunks`` id list (ordered) equals the other
       store's actual list exactly (``chunk_replay`` evidence from those same replays).

    Args:
        rec: The query record (``vector_jaccard``, ``edge_diff``, ``tie_evidence``).
        ids_a: Arango's actual enrich chunk ids, in order.
        ids_n: Neo4j's actual enrich chunk ids, in order.

    Returns:
        ``{"explained": bool, "reason": str, "evidence": dict}``.
    """
    cr = (rec.get("tie_evidence") or {}).get("chunk_replay")
    ev = {"vector_jaccard": rec["vector_jaccard"], **(cr or {})}

    def refuse(reason: str) -> dict:
        return {"explained": False, "evidence": ev, "reason": reason}

    if rec["edge_diff"]["unexplained"] or not rec["edge_diff"].get("tie_explained"):
        return refuse("edge diff not explained by the replay")
    if rec["vector_jaccard"] != 1.0:
        vj = rec["vector_jaccard"]
        return refuse(f"vector_search Jaccard {vj:.3f} != 1.0 (dense lane differs)")
    if not cr:
        return refuse("no replayed chunk ids in the tie evidence")
    if cr.get("arango_actual") != ids_a or cr.get("neo4j_actual") != ids_n:
        return refuse("replay judged different actual chunk lists than the sweep row")
    directions = (
        ("Arango-backed != Neo4j actual", "arango_backed_reproduces_neo4j_chunks"),
        ("Neo4j-backed != Arango actual", "neo4j_backed_reproduces_arango_chunks"),
    )
    bad = [label for label, key in directions if cr.get(key) is not True]
    if bad:
        return refuse("replayed chunk ids differ: " + "; ".join(bad))
    return {"explained": True, "evidence": ev, "reason": CHUNK_TIE_REASON}


def _norm_path(res: dict) -> dict:
    return {
        "abstained": bool(res.get("abstained")),
        "no_path": bool(res.get("no_path")),
        "edges": [edge_key(e) for e in res.get("edges", [])],
        "hubs": [h["id"] for h in res.get("hubs", [])],
    }


def compare_kg(p1: dict, p2: dict, dangling: set[str], judge: Any = None) -> list[dict]:
    """Compare the non-enrich KG tools: schema, find, get_entity, neighbors, path.

    Args:
        p1: Phase-1 outcomes per store.
        p2: Phase-2 outcomes per store (may be empty).
        dangling: Dangling source edge keys.

    Returns:
        One check record per call key: ``{key, tool, verdict, reasons, diff?}``.
    """
    a, n = STORES
    checks: list[dict] = []
    keys = sorted(
        {
            k
            for s in STORES
            for k in {**p1[s], **p2.get(s, {})}
            if not k.startswith(("enrich::", "vector::"))
        }
    )
    for key in keys:
        oa = {**p1[a], **p2.get(a, {})}.get(key)
        on = {**p1[n], **p2.get(n, {})}.get(key)
        tool = key.split("::")[0]
        errs = [f"{s}: {e}" for s, o in ((a, oa), (n, on)) if (e := _side_error(o))]
        if errs:
            checks.append(
                {
                    "key": key,
                    "tool": tool,
                    "verdict": "FAILED",
                    "reasons": [f"store error {e}" for e in errs],
                }
            )
            continue
        try:
            checks.append(_compare_one(key, tool, oa["ok"], on["ok"], dangling, judge))
        except Exception as exc:  # noqa: BLE001 - malformed response => FAILED record, report survives
            checks.append(_failed_record({"key": key, "tool": tool}, exc))
    return checks


def _failed_record(base: dict, exc: Exception) -> dict:
    return {
        **base,
        "verdict": "FAILED",
        "reasons": [f"comparison raised {type(exc).__name__}: {exc} (malformed response)"],
    }


def _compare_one(
    key: str, tool: str, ra: dict, rn: dict, dangling: set[str], judge: Any = None
) -> dict:
    """Compare one KG tool call's two responses (raises on a malformed response)."""
    reasons: list[str] = []
    diff: dict | None = None
    tie: dict | None = None

    def try_tie(result: dict) -> bool:
        nonlocal tie
        tie = result
        return bool(result["explained"])

    if tool == "schema":
        for field in ("entity_types", "predicates"):
            d = split_diff(set(ra.get(field, [])), set(rn.get(field, [])), set())
            if d["unexplained"]:
                reasons.append(f"{field} differ: {d['unexplained'][:5]}")
    elif tool == "find":
        la, ln = [e["id"] for e in ra["entities"]], [e["id"] for e in rn["entities"]]
        diff = split_diff(set(la), set(ln), set())
        if la != ln and not (
            judge
            and try_tie(
                judge.explain_find(
                    key.split("::", 1)[1], FIND_LIMIT, ra["entities"], rn["entities"]
                )
            )
        ):
            reasons.append(f"find result differs (same set: {set(la) == set(ln)})")
        if tie is not None and tie["explained"]:
            diff["tie_explained"], diff["unexplained"] = diff["unexplained"], []
    elif tool == "get":
        if ra != rn:
            reasons.append("entity documents differ")
    elif tool == "neighbors":
        diff = split_diff(
            {edge_key(e) for e in ra["edges"]}, {edge_key(e) for e in rn["edges"]}, dangling
        )
        if (
            diff["unexplained"]
            and judge
            and try_tie(
                judge.explain_neighbors(key.split("::", 1)[1], {"depth": 1, "limit": 100}, ra, rn)
            )
        ):
            diff["tie_explained"], diff["unexplained"] = diff["unexplained"], []
        if diff["unexplained"]:
            reasons.append(
                f"{len(diff['unexplained'])} unexplained edge diff(s)"
                f" (truncated: {ra['truncation']['truncated']}/{rn['truncation']['truncated']})"
            )
    elif tool == "path":
        frm, to = key.split("::", 1)[1].split("->")
        if _norm_path(ra) != _norm_path(rn) and not (
            judge and try_tie(judge.explain_path(frm, to, PATH_MAX_HOPS, ra, rn))
        ):
            reasons.append(f"path differs: {_norm_path(ra)} vs {_norm_path(rn)}")
    rec = {
        "key": key,
        "tool": tool,
        "verdict": "FAIL" if reasons else "PASS",
        "reasons": reasons,
    }
    if diff is not None:
        rec["diff"] = diff
    if tie is not None:
        if tie["explained"]:
            rec["tie_evidence"] = {"reason": tie["reason"], **tie.get("evidence", {})}
        else:
            rec["tie_refused"] = tie["reason"]
            if reasons:
                reasons.append(f"not a provable tie: {tie['reason']}")
    return rec


# ------------------------------------------------------------------------- sweep


def run_sweep(
    queries: list[dict],
    runner: Runner,
    dangling: set[str],
    dataset: str = "P",
    judge: Any = None,
    after_collect: Callable[[], None] | None = None,
) -> dict:
    """Run both phases against both stores and compare.

    Args:
        queries: Battery queries (fixed + identifier cohorts).
        runner: ``(store, plan) -> {key: {"ok": result} | {"error": msg}}``.
            May raise (store down); partial outcomes are kept.
        dangling: Dangling source edge keys (the explained bucket).
        dataset: Dataset label recorded in the report.

    Returns:
        Report dict with ``status`` (``PASS``/``FAIL``/``FAILED``), per-query
        records, KG checks, the explained and unexplained buckets and
        ``store_errors``.
    """
    store_errors: list[str] = []
    run_failures: list[str] = []
    skipped_hints: list[dict] = []

    def collect(plan: list[dict]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for store in STORES:
            try:
                out[store] = dict(runner(store, plan))
            except Exception as exc:  # noqa: BLE001 - any store failure => FAILED, partial kept
                store_errors.append(f"{store}: {type(exc).__name__}: {exc}")
                out[store] = {}
        return out

    if (
        judge is not None
        and hasattr(judge, "bind_runner")
        and getattr(judge, "runner", None) is None
    ):
        judge.bind_runner(runner)  # a runner bound by the caller (e.g. un-timed) wins
    p1 = collect(build_phase1(queries))
    ids: dict[str, str] = {}
    p2: dict[str, dict] = {s: {} for s in STORES}
    if not store_errors:
        ids, pairs, skipped_hints = pick_entities(queries, p1[STORES[0]])
        plan2 = build_phase2(ids, pairs)
        if skipped_hints:
            run_failures.append(
                f"{len(skipped_hints)} hint(s) had no baseline find result and were skipped: "
                f"{[h['hint'] for h in skipped_hints]}"
            )
        if not plan2:
            run_failures.append("zero phase-2 checks (no entity ids resolved)")
        p2 = collect(plan2)
    if after_collect is not None:
        after_collect()  # all store traffic of the sweep is done; judging follows
    per_query = []
    for q in queries:
        try:
            per_query.append(compare_query(q, p1, dangling, judge))
        except Exception as exc:  # noqa: BLE001 - malformed response => FAILED record
            per_query.append(_failed_record({"name": q["name"]}, exc))
    checks = compare_kg(p1, p2, dangling, judge)
    explained = [
        {"where": r["name"], "ids": r["edge_diff"]["explained"]}
        for r in per_query
        if r.get("edge_diff", {}).get("explained")
    ]
    explained += [
        {"where": c["key"], "ids": c["diff"]["explained"]}
        for c in checks
        if c.get("diff", {}).get("explained")
    ]
    unexplained = [
        {"where": r["name"], "ids": r["edge_diff"]["unexplained"]}
        for r in per_query
        if r.get("edge_diff", {}).get("unexplained")
    ]
    unexplained += [
        {"where": c["key"], "ids": c["diff"]["unexplained"]}
        for c in checks
        if c.get("diff", {}).get("unexplained")
    ]
    explained_tie = [
        {
            "where": r.get("name") or r.get("key"),
            "ids": r.get("edge_diff", r.get("diff", {})).get("tie_explained", []),
            "evidence": r["tie_evidence"],
        }
        for r in [*per_query, *checks]
        if r.get("tie_evidence")
    ]
    explained_chunk_tie = [
        {
            "where": r["name"],
            "enrich_chunk_jaccard": r["enrich_chunk_jaccard"],
            **r["enrich_chunk_explained"],
        }
        for r in per_query
        if r.get("enrich_chunk_explained")
    ]
    verdicts = [r["verdict"] for r in per_query] + [c["verdict"] for c in checks]
    if store_errors or "FAILED" in verdicts:
        status = "FAILED"
    else:
        status = "FAIL" if ("FAIL" in verdicts or run_failures) else "PASS"
    return {
        "dataset": dataset,
        "status": status,
        "rule": f"chunk top-k Jaccard >= {JACCARD_MIN} (an enrich chunk diff counts as explained "
        "only as a replayed budget trim after a proven edge tie with vector_search Jaccard 1.0); "
        "grounding tier + identifier hit equal; KG diffs identical or explained (spec 5.6)",
        "store_errors": store_errors,
        "run_failures": run_failures,
        "skipped_hints": skipped_hints,
        "skipped_hint_count": len(skipped_hints),
        "queries": per_query,
        "kg_checks": checks,
        "explained_dangling_source_edge": explained,
        "explained_tie": explained_tie,
        "explained_chunk_tie": explained_chunk_tie,
        "unexplained": unexplained,
        "dangling_source_edge_keys": sorted(dangling),
        "ontology_metrics": {
            "status": "skipped",
            "reason": "tests/ontology_metrics.py is coupled to "
            "python-arango AQL (db.aql.execute over entities_v2); not store-agnostic, "
            "not rewritten here (hub_pass_through/no_path/fragmentation not computed)",
        },
    }


def render_md(report: dict) -> str:
    """Render the report as Markdown.

    Args:
        report: Output of :func:`run_sweep`.

    Returns:
        Markdown text.
    """
    L = [
        f"# Neo4j parity sweep: dataset {report['dataset']} -- {report['status']}",
        "",
        f"Rule: {report['rule']}",
        "",
    ]
    if report["store_errors"]:
        L += ["## Store errors", *[f"- {e}" for e in report["store_errors"]], ""]
    if report["run_failures"]:
        L += ["## Run-level failures", *[f"- {e}" for e in report["run_failures"]], ""]
    anomalies = [r["name"] for r in report["queries"] if r.get("baseline_anomaly")]
    if anomalies:
        L += ["## Baseline anomalies (identifier literal missing on Arango)"]
        L += [f"- {n}" for n in anomalies] + [""]
    L += [
        "## Per query",
        "",
        "| query | verdict | enrich J | vector J | grounding (arango/neo4j) | "
        "identifier hit (a/n) | edge diff (rm/add/expl/unexpl) |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in report["queries"]:
        if "enrich_chunk_jaccard" not in r:
            L.append(
                f"| {r['name']} | {r['verdict']} | - | - | - | - | {'; '.join(r['reasons'])} |"
            )
            continue
        d, g, i = r["edge_diff"], r["grounding"], r["identifier"]
        ej = f"{r['enrich_chunk_jaccard']:.3f}"
        if r.get("enrich_chunk_explained"):
            ej += " (tie-trim)"
        L.append(
            f"| {r['name']} | {r['verdict']} | {ej} | "
            f"{r['vector_jaccard']:.3f} | {g[STORES[0]]}/{g[STORES[1]]} | "
            f"{i[STORES[0]]}/{i[STORES[1]]} | {len(d['removed'])}/{len(d['added'])}/"
            f"{len(d['explained']) + len(d.get('tie_explained', []))}/{len(d['unexplained'])} |"
        )
    L += ["", "## KG tool checks", "", "| check | verdict | notes |", "|---|---|---|"]
    for c in report["kg_checks"]:
        L.append(f"| {c['key']} | {c['verdict']} | {'; '.join(c['reasons'])} |")
    L += ["", "## Explained: dangling source edge", ""]
    L += [f"- {e['where']}: {e['ids']}" for e in report["explained_dangling_source_edge"]] or [
        "- none"
    ]
    L += ["", "## Explained: tie (live comparators + counterfactual replay / key tuples)", ""]
    for e in report.get("explained_tie", []):
        noun = "entity id(s)" if str(e["where"]).startswith("find::") else "edge id(s)"
        L.append(f"- {e['where']}: {len(e['ids'])} {noun} swapped")
        L.append(f"  - evidence: `{json.dumps(e['evidence'], default=str)[:1500]}`")
    if not report.get("explained_tie"):
        L.append("- none")
    L += ["", "## Explained: enrich chunk diff (budget trim after proven edge tie)", ""]
    for e in report.get("explained_chunk_tie", []):
        ev = e["evidence"]
        L.append(
            f"- {e['where']}: enrich J {e['enrich_chunk_jaccard']:.3f}, vector J "
            f"{ev['vector_jaccard']:.3f}; {e['reason']}"
        )
        L.append(f"  - actual arango {ev['arango_actual']} / neo4j {ev['neo4j_actual']}")
        L.append(
            f"  - replayed arango-backed {ev['arango_backed_replayed']} "
            f"(== neo4j actual: {ev['arango_backed_reproduces_neo4j_chunks']}) / neo4j-backed "
            f"{ev['neo4j_backed_replayed']} "
            f"(== arango actual: {ev['neo4j_backed_reproduces_arango_chunks']})"
        )
    if not report.get("explained_chunk_tie"):
        L.append("- none")
    L += ["", "## Unexplained diffs (need judgment)", ""]
    L += [f"- {e['where']}: {e['ids'][:10]}" for e in report["unexplained"]] or ["- none"]
    om = report["ontology_metrics"]
    L += ["", "## Ontology metrics", "", f"{om['status']}: {om['reason']}", ""]
    return "\n".join(L)


# ------------------------------------------------------------------- live driver


def subprocess_runner(env_by_store: dict[str, dict[str, str]]) -> Runner:
    """Build a runner that executes a plan in a per-store child process.

    Args:
        env_by_store: Clean environment per store from :func:`store_env`.

    Returns:
        Runner callable for :func:`run_sweep`.

    Raises:
        RuntimeError: (from the runner) if the child exits non-zero.
    """

    def run(store: str, plan: list[dict]) -> dict[str, dict]:
        with tempfile.TemporaryDirectory() as td:
            plan_f, out_f = Path(td, "plan.json"), Path(td, "out.json")
            plan_f.write_text(json.dumps(plan))
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "tests.neo4j_eval.parity_sweep",
                    "--worker",
                    str(plan_f),
                    str(out_f),
                ],
                cwd=MCP_DIR,
                env=env_by_store[store],
                capture_output=True,
                text=True,
                timeout=WORKER_TIMEOUT_S,
            )
            if proc.returncode != 0 or not out_f.exists():
                raise RuntimeError(f"worker exited {proc.returncode}: {proc.stderr[-500:]}")
            return json.loads(out_f.read_text())

    return run


async def _enrich_cf(
    server: Any,
    enrich: dict,
    pools: dict | None = None,
    seeds: dict | None = None,
    vector: list | None = None,
    capture: bool = False,
) -> dict:
    """Counterfactual replay: the UNCHANGED production ``enrich`` tool with data substituted.

    ``pools`` replaces ``neighbors_stratified`` results per entity id, ``seeds`` replaces
    ``find_entities`` results per hint; everything else (budget, selection, relevance,
    ceiling trim, grounding) is the production path against this worker's own store.
    ``vector`` (records ``{limit, match_text, results}`` captured from the other store)
    replaces the Qdrant/Neo4j ``search`` results, matched by ``(limit, match_text)`` in
    order; an unmatched search raises. ``capture=True`` records this store's own search
    results and returns them under ``__vector_capture__`` (the enrich result is otherwise
    untouched).
    """
    import copy

    real = server._get_arango()
    real_get_qdrant = getattr(server, "_get_qdrant", None)
    pending = copy.deepcopy(vector) if vector is not None else None
    captured: list[dict] = []

    class _Vec:
        def __init__(self, inner):
            self._inner = inner

        async def search(self, *a, **kw):
            key = (kw.get("limit"), kw.get("match_text"))
            if pending is not None:
                for rec in pending:
                    if not rec.get("_used") and (rec["limit"], rec["match_text"]) == key:
                        rec["_used"] = True
                        return copy.deepcopy(rec["results"])
                raise RuntimeError(f"no substituted vector result for search {key}")
            res = await self._inner.search(*a, **kw)
            if capture:
                captured.append(
                    {"limit": key[0], "match_text": key[1], "results": json.loads(json.dumps(res))}
                )
            return res

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class _Forced:
        def find_entities(self, text, limit=10, *a, **kw):
            if seeds and text in seeds:
                return list(seeds[text])[:limit]
            return real.find_entities(text, limit, *a, **kw)

        def neighbors_stratified(self, entity_id, *a, **kw):
            if pools and entity_id in pools:
                return json.loads(json.dumps(pools[entity_id]))
            return real.neighbors_stratified(entity_id, *a, **kw)

        def __getattr__(self, name):
            return getattr(real, name)

    server._arango = _Forced()
    if vector is not None or capture:
        server._get_qdrant = lambda *a, **kw: _Vec(real_get_qdrant(*a, **kw))
    try:
        fn = server.enrich
        fn = getattr(fn, "fn", fn)
        result = await fn(**enrich)
        return {**result, "__vector_capture__": captured} if capture else result
    finally:
        server._arango = real
        if real_get_qdrant is not None:
            server._get_qdrant = real_get_qdrant


async def _worker_async(plan: list[dict]) -> dict[str, dict]:
    import server  # env was fixed by the parent before this process started

    try:
        await server._isolation_sanity_check()  # sets lexical status like a real start
    except BaseException as exc:  # noqa: BLE001 - SystemExit on unreachable stores
        print(f"startup check failed: {exc}", file=sys.stderr)
    out: dict[str, dict] = {}
    for call in plan:
        if call["tool"] == "__enrich_cf__":

            async def fn(**kw):
                return await _enrich_cf(server, **kw)

        else:
            fn = getattr(server, call["tool"])
            fn = getattr(fn, "fn", fn)
        times_ms: list[float] = []
        try:
            result = None
            # Latency is the wall time of each call measured here, so subprocess and
            # import start-up never count. ``reps`` (default 1) repeats the call; the
            # first result is kept, so comparison semantics are unchanged.
            for i in range(int(call.get("reps", 1))):
                t0 = time.perf_counter()
                value = await fn(**call["args"])
                times_ms.append((time.perf_counter() - t0) * 1000.0)
                if i == 0:
                    result = value
            out[call["key"]] = {"ok": result, "ms": times_ms}
        except Exception as exc:  # noqa: BLE001 - recorded, parent marks FAILED
            out[call["key"]] = {"error": f"{type(exc).__name__}: {exc}", "ms": times_ms}
    return out


def worker_main(plan_file: str, out_file: str) -> None:
    """Child entry point: run a plan's tool calls in-process and write JSON.

    Args:
        plan_file: JSON list of ``{key, tool, args}``.
        out_file: Where to write ``{key: {"ok": result} | {"error": msg}}``.
    """
    plan = json.loads(Path(plan_file).read_text())
    Path(out_file).write_text(json.dumps(asyncio.run(_worker_async(plan)), default=str))


def main(argv: list[str] | None = None) -> int:
    """CLI entry: ``--dataset {P|C}`` runs the sweep; ``--worker`` is internal.

    Args:
        argv: Argument list (default ``sys.argv[1:]``).

    Returns:
        0 on PASS, 1 otherwise.
    """
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dataset", choices=["P", "C"])
    ap.add_argument("--worker", nargs=2, metavar=("PLAN", "OUT"))
    args = ap.parse_args(argv)
    if args.worker:
        worker_main(*args.worker)
        return 0
    if not args.dataset:
        ap.error("--dataset is required")
    secure_scratch_root(SCRATCH)
    from tests.battery_queries import IDENTIFIER_QUERIES, QUERIES
    from tests.neo4j_eval.stage_data import load_test_env

    manifest = json.loads((SCRATCH / args.dataset / "manifest.json").read_text())
    test_env = load_test_env()
    envs = {s: store_env(s, manifest, test_env) for s in STORES}
    from tests.neo4j_eval.tie_explain import LiveJudge

    judge = LiveJudge(
        test_env["ARANGO_ROOT_PASSWORD"],
        test_env["NEO4J_PASSWORD"],
        manifest["arango_database"],
        args.dataset,
    )
    try:
        report = run_sweep(
            [*QUERIES, *IDENTIFIER_QUERIES],
            subprocess_runner(envs),
            load_dangling_keys(SCRATCH / args.dataset / "dangling_edges.json"),
            args.dataset,
            judge,
        )
    finally:
        judge.close()
    RESULTS_DIR.mkdir(exist_ok=True)
    stem = RESULTS_DIR / f"{dt.date.today().isoformat()}-neo4j-parity-{args.dataset}"
    stem.with_suffix(".json").write_text(json.dumps(report, indent=2, default=str) + "\n")
    stem.with_suffix(".md").write_text(render_md(report))
    print(f"{report['status']}: wrote {stem}.{{json,md}}")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
