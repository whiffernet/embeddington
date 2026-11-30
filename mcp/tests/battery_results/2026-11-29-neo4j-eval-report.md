# Neo4j vs Arango + Qdrant: evaluation report

Issue whiffernet/embeddington#149 · branch `agent/149-neo4j-eval` · 2026-11-29 ·
the design spec (issue #149; pass bars in its §5.6)

## 1. Verdict

**Option A (ship Neo4j in the consumer package): GO.** Every must-pass gate in §5.6 passes on
both datasets. Nothing failed.

| Must-pass gate (§5.6)                                | P: full internal prod backup                                                                                                                                                                                                                      | C: consumer `baseline-2026-09c`                                        |
| ---------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------- |
| Fidelity 100%                                        | **PASS.** 150,949 points (150,948 chunks + 1 meta) bit-identical; 497,748 entities; 1,133,381 edges; 0 missing, 0 extra, 0 changed. The 2 source edges that point at a missing entity cannot be stored in Neo4j (§6.3) and are listed, not hidden | **PASS.** 70,699 / 271,274 / 561,618; 0 / 0 / 0; 0 dangling edges      |
| Fidelity check proven non-vacuous                    | **PASS.** A corrupted copy (1 float32 ulp, 1 deleted edge, 1 edited provenance quote) failed with exactly those 3 diffs, then passed after restore                                                                                                | not repeated (same code)                                               |
| Result-set parity, 15 battery queries + 25 KG checks | **PASS 15/15, 25/25.** 0 unexplained diffs. 24 diffs proven to be ties + 1 enrich chunk diff proven to be a budget trim (see below)                                                                                                               | **PASS 15/15, 25/25.** 0 unexplained diffs. 24 diffs proven to be ties |
| Vector top-k Jaccard ≥ 0.95                          | 1.000 on all 15                                                                                                                                                                                                                                   | 1.000 on all 15                                                        |
| Identifier cohort 4/4                                | **4/4** on both stores                                                                                                                                                                                                                            | **4/4** on both stores                                                 |
| Grounding tiers identical                            | 15/15 identical (13 ok, 2 weak)                                                                                                                                                                                                                   | 15/15 identical                                                        |
| 8 GB consumer cap                                    | not a gate for P; passed at 8g, 6g and **4g** (smallest cap tested; 3g not tried on P)                                                                                                                                                            | **PASS.** Passed at 8g, 6g, 4g and **3g** (smallest cap tested)        |

**How "identical or provably explained" was decided.** Nothing was allowed through on a tolerance.
A diff counted as explained only if the harness ([tie_explain.py](../neo4j_eval/tie_explain.py))
could prove it:

- **find / neighbors:** the live tie comparators passed, and the swapped rows had an identical
  multiset of the client's own ranking-key tuples. Arango leaves the order of fully tied rows
  unspecified (it can vary between calls), while Neo4j orders them deterministically.
- **path:** both stores returned a path of the same length, and each path passed the
  hub / Release / coverage rules.
- **enrich:** a two-way counterfactual replay. Arango's pools and seeds, rearranged into Neo4j's
  tie choices, were fed through the unchanged production `server.enrich` selection and budget
  code. The result had to reproduce Neo4j's output exactly, and the replay in the other direction
  had to reproduce Arango's output exactly.
- **The one enrich chunk diff on P** (`case1_realistic_3hint`, J 0.8; Neo4j returned 1 extra
  chunk at the tail) was cleared only because the same replay also reproduced each store's exact
  ordered `vector_chunks` list. Equivalent edge sets have different quote lengths, so a
  different amount of budget was left for chunks.

Tie counts: P has 12 enrich, 6 neighbors, 4 find and 2 path. C has 12 enrich, 6 neighbors,
5 find and 1 path.

**"24 ties" does not mean 24 tiny diffs.** A tie swap exchanges which equally ranked rows fill a
capped result, and some swaps are large (counted from the `explained_tie` entries of the parity
JSON; each swapped edge counts once on each side):

| Check (dataset)                                       | Rows swapped out / in | Of                                  |
| ----------------------------------------------------- | --------------------- | ----------------------------------- |
| neighbors `table__cmdb_rel_ci` (C)                    | 45 / 45               | a 100-edge page                     |
| neighbors `module__cmdb` (C)                          | 37 / 37               | a 100-edge page                     |
| neighbors `module__discovery` (P)                     | 34 / 34               | a 100-edge page                     |
| neighbors `module__cmdb` (P)                          | 31 / 31               | a 100-edge page                     |
| enrich `control_multifacet_license` (P)               | 12 / 12               | 20 returned edges                   |
| enrich `case2_minimal` (P)                            | 11 / 11               | 18 returned edges                   |
| enrich `hub_discovery` (C)                            | 7 / 7                 | 14 returned edges                   |

Each of these passed the same proof as a one-row swap. The swapped rows are interchangeable
under the ranking the client applies, and Arango's own choice among them is not stable.

**Option B (move Spark production to Neo4j):** the evidence is mixed. Neo4j is faster for find
and path, slower for neighbors and the vector lane, and needs more disk. It is worth a scoped
planning step, not a commitment yet (§9).

Evidence: [parity P](2026-11-29-neo4j-parity-P.md) · [parity C](2026-11-29-neo4j-parity-C.md) ·
[perf P](2026-11-29-neo4j-perf-P.md) · [perf C](2026-11-29-neo4j-perf-C.md) (each with `.json`) ·
rerun: [neo4j_eval/README.md](../neo4j_eval/README.md).

## 2. Setup

|                          | Value                                                                                                                                           |
| ------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| Neo4j                    | `neo4j:5.26.33-community` (5.26 LTS, pinned to its arm64 digest), Python driver `neo4j>=5.28,<6`, ports 19413/19414 on loopback only            |
| Comparison side          | battery stack `qdrant/qdrant:v1.16.3` + `arangodb:3.12.4` (19411/19412), restored from the **same files**. Production was never read or written |
| Dataset P                | restic snapshot `c66ff2e6…`: Qdrant `technology` 150,949 points; Arango `knowledge_graph` v3 497,748 entities / 1,133,383 edges                 |
| Dataset C                | GitHub release `baseline-2026-09c`: 70,699 / 271,274 / 561,618                                                                                  |
| Mapping                  | no re-encoding. Chunks keep their embeddings as stored. Edge `provenance` is stored as a lossless JSON string (`provenance_json`)               |
| Load time (fresh volume) | P 648 s (chunks 296, entities 127, edges 225, index 26). C 312 s (124 / 69 / 118 / 14)                                                          |
| Neo4j memory scaling     | heap = max(512m, 25% of cap); page cache = 50% of cap; quantization off                                                                         |

## 3. Speed (reported, not a gate)

Warm figures are p50 / p95 over 5 repeat calls, in ms. "First" is the first call in a new
worker: database caches are warm, so it is not a cold start.

| Tool               | P Arango+Qdrant | P Neo4j          | C Arango+Qdrant | C Neo4j          |
| ------------------ | --------------- | ---------------- | --------------- | ---------------- |
| enrich             | 337 / 9,623     | 565 / 9,966      | 344 / 7,870     | 399 / 7,545      |
| vector_search      | 282 / 398       | **537** / 695    | 285 / 405       | 363 / 528 ¹      |
| kg_find_entities   | 45.8 / 58.4     | **6.6** / 42.3   | 17.7 / 30.4     | **6.3** / 26.5   |
| kg_get_entity      | 1.5 / 3.5       | 1.8 / 6.8        | 1.0 / 3.5       | 1.4 / 7.8        |
| kg_neighbors       | 12.9 / 98.8     | **72.4** / 155.8 | 12.5 / 96.8     | **37.3** / 145.7 |
| kg_path            | 75.1 / 83.8     | **52.6** / 88.2  | 63.6 / 80.8     | 65.3 / 754.1     |
| kg_schema          | 1.6 / 2.2       | 5.2 / 9.0        | 3.0 / 4.0       | 4.6 / 8.4        |
| enrich, first call | 17,903          | 18,214           | 23,220          | 21,561           |

¹ C was measured with 100 vector candidates, before the change to 500 (§5). P uses 500.

- **The enrich p95 of 7.5–10 s comes from the embed sidecar, not from either store.** It is the
  same on both stores. The first-call enrich of 18–23 s is also on both stores, most likely embed warm-up.
- **Restart costs:** a Neo4j restart is ready in 17.7–22.3 s, and the first call after the
  restart takes 3.1–3.8 s (step-down rows of both perf files).
- **Hub latency:** `role__admin` neighbors at depth 2 took 2.15–2.80 s warm on P, against a
  2.0 s test budget. With `role__admin` as a path endpoint, Neo4j took 2.7–4.2 s and Arango
  about 0.75 s. Hub latency passed on C.
- **kg_path with `coverage_only=True`:** Neo4j answered in 0.002–0.26 s. On 13 of 30 sampled
  pairs, Arango hit its runtime or memory limit (§6.1).

## 4. Memory and size

|                                                | P Neo4j                                        | P Arango+Qdrant                                                                                      | C Neo4j                       | C Arango+Qdrant                        |
| ---------------------------------------------- | ---------------------------------------------- | ---------------------------------------------------------------------------------------------------- | ----------------------------- | -------------------------------------- |
| RSS at 8g cap, idle / sweep peak (MiB)         | 6,828 / 6,833 ²                                | 2,970 / 3,396 ³                                                                                      | 6,289 / 6,293 ²               | not isolated ⁴                         |
| Sweep peak after a restart, smallest cap (MiB) | **2,196 at 4g**                                | n/a                                                                                                  | **1,610 at 3g**               | n/a                                    |
| Smallest passing container cap                 | **4g** (8g/6g/4g tested; 3g not tried)         | not step-down tested; battery Arango was OOM-killed at 4g and at 8g by path queries and ran at 12g ⁵ | **3g** (8g/6g/4g/3g tested)   | not tested                             |
| Data on disk, fresh load                       | store 6.8 GB + tx logs 6.6 GB = 14.5 GB volume | ≈2.8 GB (Qdrant 1.4 + Arango 1.42)                                                                   | store 3.0 GB + tx logs 3.1 GB | ≈1.34 GB (Qdrant 0.685 + Arango 0.655) |
| Volume size at perf time                       | 9.63 GB                                        | —                                                                                                    | 5.66 GB                       | —                                      |
| Image                                          | 595 MB                                         | 678 MB (Qdrant 203 + Arango 476)                                                                     | same                          | same                                   |
| Embed sidecar (shared by both stores)          | ~2.6 GB                                        |                                                                                                      | ~2.7 GB                       |                                        |

² The page cache fills up to whatever it is given, so idle RSS at a cap shows the allotment, not
the need. The step-down peaks, measured after a restart, show the real working set.
³ Perf runs 1–2 (ledger), when the battery stack held only P. Run 3's battery figure
(5,361 / 5,934) includes the staged C data as well.
⁴ The battery stack held P and C during the C run (5,039 / 5,402), so there is no C-only figure.
⁵ The cause was the unbounded `coverage_only` path query (§6.1), not normal load.

**Why the Neo4j store is 2.4× larger:**

- Embeddings are stored as `LIST<FLOAT>`, which is float64, at about 1.24 GB on P. The values
  are still bit-identical when narrowed back to float32.
- Each chunk keeps both `chunk_text` and the LlamaIndex `_node_content` JSON, which is
  duplicated prose.
- `provenance_json` adds strings. Strings total 3.6 GB of the 6.8 GB P store.

**Transaction-log retention is the biggest size lever.** With the default retention, the logs
from one load are as large as the store. The volume had already shrunk from 14.5 to 9.6 GB by the
time perf ran. Setting the retention low for a load-once consumer install should roughly halve
the volume.

## 5. Vector recall

Lucene's HNSW search breadth equals the `k` it is asked for. Qdrant searches with ef ≈ 100+.
Asking Neo4j for exactly `limit` results returned only 5–8 of the true top 10 (P, first run).

Recall@10 against exact search, on the P index (n = 1 build per config; differences of ±0.003
are noise). The first two rows come from an earlier, smaller probe. The rest come from a fixed
200-query study (15 battery queries + 185 chunk-text prefixes).

| Neo4j candidates (default M16 / efc100) | recall@10                              | server-side p50 |
| --------------------------------------- | -------------------------------------- | --------------- |
| 10 (= limit)                            | 0.72                                   | —               |
| 50                                      | 0.97                                   | —               |
| 100                                     | 0.976 (40 of 200 queries missed a hit) | 76 ms           |
| 200                                     | 0.9915                                 | 117 ms          |
| 300                                     | 0.995                                  | 150 ms          |
| **500 (shipped default)**               | **0.998** (4 missed)                   | **202 ms**      |
| M32 / efc400 at 500 candidates          | 0.9965                                 | 216 ms          |
| _Qdrant HNSW, for reference_            | _0.9965_ (5 missed)                    |                 |

- **Neo4j needs about 5× oversampling to match Qdrant's recall.**
  `Neo4jVectorClient` fetches 500 candidates, re-ranks them by exact cosine, returns `limit`
  results, and emits scores at float32 precision to match Qdrant's JSON.
- The cost against Qdrant is about +255 ms on warm `vector_search` p50 on P (537 vs 282 ms).
  About 126 ms of that is the 500-vs-100 candidate cost measured server-side.
- **HNSW builds are not deterministic.** At 100 candidates, a fresh P build missed a true #3
  chunk that the previous build had found. At top_k 3–5, one swap costs a Jaccard of 0.6, so
  parity against an approximate Qdrant is inherently fragile. 500 candidates removes the
  practical risk.
- **Untested lever: quantization on, combined with oversampling.** It could make the store
  smaller and the vector lane faster. It was ruled unnecessary because C already passes at 3g
  with quantization off.

## 6. Findings

### 6.1 Production-relevant findings (Arango and data, found along the way)

| #   | Finding                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | Evidence                                                                       |
| --- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| 1   | **Coverage-filtered `kg_path` can exhaust production Arango's memory.** Risk: the coverage filter is applied after an unbounded-depth `K_SHORTEST_PATHS` and before `LIMIT 20`, so for some endpoint pairs the search keeps enumerating ever longer paths. In the eval this OOM-killed the battery Arango even at a 12g cap, and with query limits applied 13 of 30 sampled pairs ran into them. The same query shape runs in production. Mitigation: bound the path depth inside the AQL and set a per-query `memoryLimit` (§11 #1); `maxRuntime` alone is not enough (#2)                    | ledger; T8 path tests                                                          |
| 2   | **Arango `maxRuntime` is not reliably enforced.** A query ran 38 s against a 15 s limit. `memoryLimit` does protect                                                                                                                                                                                                                                                                                                                                                                                           | T8 bounded-reference run                                                       |
| 3   | **2 dangling production edges** point to the missing `entities_v3/feature__table_builder_for_app_engine` (`CONTAINS`, origins `pdf-legacy`): `relationships_v3/38a2af83-ee23-5c15-aa99-7f4be8ded973` (from `product__servicenow_platform`) and `relationships_v3/58af23eb-f9e3-5680-8843-4274f0fb37e5` (from `product__app_engine`). A read-only check confirmed both are in production                                                                                                                       | `dangling_source_edge_keys` in [parity-P.json](2026-11-29-neo4j-parity-P.json) |
| 4   | **Likely consumer fresh-install bug on 09c.** The release's Arango dump carries `entities_v2_search.view.json`, which links to `entities_v2`. That collection is absent from the bundle, so `arangorestore` into a fresh DB fails with 404. `consumer/restore_ops.restore_arango_dump` does the same unfiltered restore. Compare embeddington issue #118. The eval worked around it by filtering the dump to v3                                                                                               | ledger (stage C)                                                               |
| 5   | `ArangoKGClient.shortest_path` raises `TypeError` when both ends are the same unknown id. Neo4j returns `None`                                                                                                                                                                                                                                                                                                                                                                                                | T8                                                                             |
| 6   | 9% of sampled path pairs (24 of 269) are legal path-vs-abstain ties at the 20-candidate cap. Either answer is correct, which affects how path results should be tested                                                                                                                                                                                                                                                                                                                                        | T8                                                                             |
| 7   | `arangodump` leaves out `_analyzers`, so a restored DB lacks `norm_en` until it is recreated. `stage_data --ensure-analyzers` handles this                                                                                                                                                                                                                                                                                                                                                                    | T2 live fix                                                                    |

### 6.2 How well `kg_path` maps to Cypher

- **The current rule set can be expressed, with care.** Arango applies only the coverage filter
  inside `K_SHORTEST_PATHS … LIMIT 20`. The hub ceiling (1000), the Release-not-intermediate
  rule and `max_hops` are Python post-filters on the 20 finished candidates.
- **Neo4j reproduces it** with `MATCH SHORTEST 20 (…)-[r WHERE coverage]-{1,max_hops}(…)`, a
  loopless pre-filter (Neo4j selects among trails), and the same Python post-processing.
  Applying the hub and Release rules inside the search would be cleaner, but it would find a
  "clean 21st path" where Arango abstains, so parity forbids it.
- **Neo4j bounds the search by construction.** The `{1,max_hops}` quantifier and the inline
  coverage predicate prune while searching, which is why Neo4j stays in milliseconds where
  Arango runs out of memory (§6.1 #1).
- **Two Cypher limits:** `SHORTEST k` and the quantifier bounds must be literals, so they are
  formatted in from validated ints. Every caller value is still a parameter.

### 6.3 Other capability and porting findings

- **Text analysis:** Neo4j's built-in Lucene analyzers cannot reproduce ArangoSearch `text_en`
  or `norm_en` exactly. The loader emulates them in Python (`name_norm`, `name_text_en`;
  `snowballstemmer==2.2.0` is pinned to match Arango 3.12.4's Snowball). The emulation matched
  Arango `TOKENS()` on 497,747 of 497,748 names; the one miss is a mojibake name
  (`entities_v3/feature__var_`).
- **Dangling edges:** Neo4j cannot store a relationship without both endpoints, but Arango can.
  The loader records such edges to `dangling_edges.json` instead.
- **Joining edges to chunks:** edge provenance carries `chunk_ids`. In one database, an edge can
  be joined to its supporting `Chunk` nodes in a single query, which would give a KG↔RAG join
  that the two-store setup cannot do. This eval did not build or time it. `provenance_json` is a
  string today, so the join needs either a `chunk_ids` list property on the relationship or
  provenance nodes (spec §7). It is a candidate for approach 2.
- **GDS for hubs:** a PageRank or degree-based demotion of hub entities, in place of the fixed
  hub ceiling of 1000, is natural with the Graph Data Science plugin. It was not tested here.
  The GDS Community licence and limits need checking. The hosted equivalent, Aura Graph
  Analytics, is billed separately at $0.40/GB-hour.
- **Schema tool:** the first Neo4j `kg_schema` scanned the whole graph (p50 2.6 s). It was
  rewritten to read the catalog and count store, which brought it to 3–5 ms.

## 7. Licensing (legal review required before anything ships)

- **Neo4j Community Edition is GPLv3.** Redistributing the unmodified official image is allowed,
  but distribution carries GPL obligations: licence text, source availability for what is
  distributed, and no added restrictions. This eval did not modify Neo4j. Embeddington's own
  code talks to it over Bolt.
- **APOC:** the plugin was loaded during the eval (`NEO4J_PLUGINS` in the eval compose), but no
  backend Cypher calls `apoc.*` (checked with grep). It has since been removed from the eval
  compose, so the licensing position no longer depends on it.
- **Driver:** the `neo4j` Python driver is Apache 2.0 (verify at ship time).
- **Arango comparison:** the driver for this change is ArangoDB's BSL / Community License since
  3.12, which restricts redistribution.
- **A legal sign-off on GPLv3 distribution is a precondition for shipping** (spec non-goal). It
  is not done.

## 8. Hosting cost: "what would it cost to host this with Neo4j"

| Option                             | Cost                                                                                     |
| ---------------------------------- | ---------------------------------------------------------------------------------------- |
| Self-hosted Community on the Spark | $0 licence, $0 marginal                                                                  |
| Option A (shipped to customers)    | runs on the customer's machine, so no hosting cost to us                                 |
| Neo4j Aura Professional            | $0.09/GB-hour, about $66/GB-month. Minimum 1 GB, single zone, 7-day backups              |
| Neo4j Aura Business Critical       | $0.20/GB-hour, about $146/GB-month. Minimum 2 GB, 99.95% SLA, multi-zone, 30-day backups |
| Aura Graph Analytics (GDS)         | $0.40/GB-hour, billed separately                                                         |

List prices are from https://neo4j.com/pricing/ (page dated 2026-06-02). Storage, IO and backups
are included. **The storage allowance per memory size is unconfirmed.** P's store is 6.8 GB, so
a 4 GB instance might need a larger tier for disk.

These monthly figures are **derived estimates**: 730 h × the GB-hour price, using the smallest
caps tested (not measured minimums: 3g was not tried on P, and nothing below 3g on C).

| Instance                                               | Aura Pro / month | Aura BC / month |
| ------------------------------------------------------ | ---------------- | --------------- |
| C at 4 GB (smallest tested cap 3g, rounded up)         | ~$263            | ~$584           |
| P at 4 GB (smallest tested cap; 3g not tried on P)     | ~$263            | ~$584           |
| P with headroom, 8 GB                                  | ~$526            | ~$1,168         |
| P at 16 GB                                             | ~$1,051          | ~$2,336         |

## 9. Recommendations

### Option A: go, after the ship work below

All gates pass, the licensing driver stands, and the consumer footprint is comfortable:

- the C sweep passes at a 3g cap (the smallest tested), with a 1.6 GB working set;
- one database container (595 MB image) replaces two (678 MB).

Ship work (option-A follow-on, already out of eval scope):

- the publisher emits a Neo4j bundle;
- installer and compose swap;
- startup probes and health checks;
- EMB-nn error parity;
- tx-log retention set low;
- no APOC in the shipped compose (already removed from the eval compose);
- a default memory cap of 4g;
- legal review.

Before shipping, also re-run C at 500 candidates.

### Option B: worth planning, not yet worth committing

| For B (P evidence)                                                                                                                                       | Against B (P evidence)                                                                                                                                 |
| -------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| One package everywhere (the goal is a single package if Neo4j performs well enough), and an end to keeping two backends at parity in the MCP server       | neighbors 5.6× slower warm (72 vs 13 ms); `role__admin` hub neighbors and paths take 2–4 s                                                             |
| find 7× faster (6.6 vs 45.8 ms); path faster (53 vs 75 ms)                                                                                               | vector_search +255 ms (537 vs 282) because of the oversampling; enrich +228 ms p50 (565 vs 337)                                                        |
| `coverage_only` paths answer in ms where production Arango can OOM (§6.1 #1)                                                                             | store 2.4× larger on disk (6.8 GB vs ≈2.8 GB, plus tx logs)                                                                                            |
| passes at 4g at production scale, the smallest cap tested on P (3g not tried; 2.2 GB working set); KG↔RAG join and GDS become possible                   | the producer pipeline (llamaindex ingest, langchain KG extraction into Arango) must be rewritten; that cost was not measured and is the real cost of B |

Suggested gate before planning B:

1. Fix or index the neighbors and hub query paths, which is cheap, and re-measure.
2. Run the approach-2 benchmark (below).
3. Size the producer rewrite.

Separately, the `kg_path` bound in production Arango (§6.1 #1) should be fixed whichever way B
goes.

### Approach 2: standalone raw benchmark (sized)

The benchmark would measure:

- raw database latency per query shape, with no MCP, budget or embed layer;
- throughput and tail latency under N concurrent clients, which this eval never measured since
  it ran one call at a time;
- quantization on vs off, and an HNSW M/ef sweep with repeated builds;
- the edge↔chunk join;
- GDS PageRank or degree demotion for hubs.

**Effort: about 1.5–2.5 days.** It reuses the loader, the Cypher templates, the safety guards
and the staged data in the eval scratch directory (`$NEO4J_EVAL_SCRATCH`). Most of the time goes to the concurrency harness
and GDS setup. One caveat: the embed sidecar dominates end-to-end enrich latency, so raw-store
wins will show up only partly to users.

## 10. Scope and limits

- KG results (enrich edges, neighbors, path) were compared **by edge id, not by content**. The
  fidelity gate separately proves that the content behind each id is identical.
- **C was verified at 100 vector candidates** (parity PASS, perf PASS) before the change to 500,
  and was not re-run. P's final parity and perf runs use 500.
- **Ontology metrics were skipped.** `tests/ontology_metrics.py` is coupled to python-arango
  AQL, so `hub_pass_through`, `no_path` and `fragmentation` were not computed on Neo4j.
- **One build per HNSW config** in the recall study.
- **Memory peaks** were sampled from `docker stats` every ~3.25 s and can miss shorter spikes.
- **Single-client latency only.** There was no concurrency test.
- The Arango+Qdrant minimum cap was not step-down tested.
- The battery memory figures for run 3 and for C include both datasets' data.
- **The 8g run used page-cache-filling settings.** The step-down rows are the authority on
  working-set size.

## 11. Next-step issues to open

1. **Bound production `kg_path coverage_only=True`.** For example, apply a depth bound in AQL
   plus a `memoryLimit`, because `maxRuntime` alone is unreliable. Production Arango can OOM
   today.
2. **The 09c consumer fresh install** fails restoring `entities_v2_search` against an absent
   `entities_v2`. Filter the dump to the manifest's schema, as stage_data does; compare #118.
3. **2 dangling production edges** to `feature__table_builder_for_app_engine`: repair or remove
   them, and add a KG integrity check.
