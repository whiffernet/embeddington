# embeddington — Response Shapes (consumer contract)

**Single source of truth for what every embeddington tool returns.** If you
consume embeddington (as a registered MCP, by importing the modules, or by
hand-rolling clients against the same data), diff your assumptions against this
file. It is versioned with the code, so an update keeps it current.

- **Which version it describes:** the code it comes with. The version of that code
  is its git tag, which `embeddington status` shows. A field that came later names
  the version it came with.
- Version tags sprinkled through this doc's body (`upstream v0.3.4`,
  `upstream v0.3.5`, `upstream v0.3.7`) predate embeddington's own version
  line — they record when a shape was introduced in the upstream server
  before it was vendored into this repo, and don't correspond to
  `embeddington` git tags. The `v0.3.0` above is this repo's own, first
  `CHANGELOG.md`-tracked release.
- **Executable spec:** the shapes here are asserted by
  `mcp/tests/` (notably `test_arango_client.py`,
  `test_tools.py`, `test_enrich.py`, `test_budget.py`) — those tests are the
  enforcement; this doc is the human-readable mirror. If they disagree, the
  tests win and this doc is stale (please fix it).

Every tool returns a **stable envelope**: the documented keys are always
present, and an `error` string is added on failure (so consumers never need to
guard for missing keys).

---

> ### ⚠️ Behavioral change (v0.3.0)
>
> `enrich` output is now budget-bounded: default ≤40 edges TOTAL (previously
> up to ~100 edges PER matched entity — 576 edges observed on a 3-hint
> query) and `top_k` default 5 (was 10). Same-name entity variants are
> grouped into one concept match. Dropped edges are explicit
> (`truncation`, `suggest`) — never silent. Callers wanting breadth should
> page with `kg_neighbors` (now also truncation-flagged). Edge grounding
> fields are untouched. The response-size ceiling is server config
> (`EMBEDDINGTON_MAX_RESPONSE_TOKENS`), not a tool parameter.

---

> ### ⚠️ Behavioral change (v0.7.0)
>
> Vector retrieval (`vector_search`'s `results` and `enrich`'s
> `vector_chunks`) is now **hybrid**: a dense (cosine) lane is merged via
> reciprocal-rank fusion with a lexical lane per identifier-like token found
> in the query (`cmdb_rel_ci`, `com.snc.discovery`), so identifier-heavy
> queries hit their literal chunks instead of getting drowned out by prose.
> The dense lane is also filtered to a minimum-score floor
> (`EMBEDDINGTON_SCORE_THRESHOLD`, default `0.50`) before fusion — weak
> chunks are **dropped, not padded back in**, so both `results` and
> `vector_chunks` can legitimately come back with **fewer** entries than the
> requested `limit`/`top_k`. Measured: a nonsense-query probe that used to
> pad out to 5 chunks at threshold `0.0` returns **0** at the shipped `0.50`
> (`mcp/tests/gold/PR4-EVIDENCE.md`). Treat a short result list as normal,
> not as an error to retry. See "Hybrid vector retrieval" below for the
> mechanics and the `chunk_text` index lifecycle.

---

> ### ⚠️ Behavioral change (v0.8.0)
>
> `enrich`'s envelope gains a new `grounding: {tier, reasons}` key (issue
> #47), classified from the FINAL post-ceiling-trim response content by the
> pure `mcp/grounding.py` classifier — `tier` is `"ok"`, `"weak"`, or
> `"none"`; `reasons` explains why whenever `tier` is not `"ok"`. This
> guards the issue #47 incident class: an on-topic query for a nonexistent
> identifier (`sn_zz_fake_table`) came back with 5 real-looking chunks and
> no matching content — previously indistinguishable from a solid answer.
> The tool description now instructs callers directly: on `tier` `"none"`
> or `"weak"`, say what was not found rather than answering from prior
> knowledge — never present an identifier that is not in the returned
> content. Classification is observation-only — no selection, threshold, or
> lane behavior changed. `vector_search` still has no `grounding` key (as of
> this version it had no `warnings` channel either — see the v0.10.0 note
> below, which closed that follow-up from PR 4's review). See
> "`enrich`'s `grounding` object" below for the full tier contract.

---

> ### ⚠️ Behavioral change (v0.9.0)
>
> `enrich`'s `edge_budget` default is now **60** (was 40) — the PR 6 (#44)
> re-tune measured mean gold-recall@budget (frozen cross-family labels,
> `top_k=5`, `dedup=on`) rising 0.186 → 0.268 → **0.281** across
> `edge_budget` 20 → 40 → 60, then falling to 0.248 (80) and 0.225 (120) as
> the response-ceiling trim starts competing KG edges against a larger
> allocation for the same token space. This closes issue #37's
> monotonicity criterion as **partially met**: non-decreasing through
> `edge_budget=60`, then decreasing beyond it — a ceiling-mediated effect,
> not a selection regression (see `mcp/tests/gold/PR6-EVIDENCE.md`). The
> response-token ceiling itself is unchanged
> (`EMBEDDINGTON_MAX_RESPONSE_TOKENS=12000`): calibrating the ÷3 estimator
> against a real tokenizer (tiktoken `cl100k_base` proxy) found it
> _overestimates_ tokens by 19–26% on every committed worst-case response,
> so real payloads sit comfortably under the nominal ceiling even though
> the sweep's own headroom bar (≤9000 estimated tokens) is unmeetable at
> any grid point — that bar is a ceiling/chunk-size lever, not an
> `edge_budget` one.

---

> ### ⚠️ Behavioral change (v0.10.0)
>
> `vector_search`'s envelope gains a `warnings` key (previously only
> `enrich` had one) — **additive only**: `results`/`count`/`collection`/
> `error` are unchanged in shape and meaning. It carries the exact string
> `"lexical lane degraded — chunk_text index not ready"` whenever the
> `chunk_text` lexical index is not `"ready"`, on **every** return path
> (success, the Qdrant/embed error return, and the unknown-collection early
> return) — `[]` otherwise. This closes the PR 4 follow-up noted in v0.8.0
> and v0.7.0 above: the degradation used to be implicit only (a
> dense-lane-only, possibly shorter `results` list), which MCP stderr logs
> don't surface in Claude Desktop — the envelope is the only signal a
> caller actually sees. `enrich` gains a matching fix: its degraded note
> previously only appeared when the query itself contained identifier-like
> tokens (there being nothing for the lexical lane to have contributed
> otherwise); it's now appended unconditionally whenever the index isn't
> `"ready"`, so a token-free query no longer degrades silently. Both tools
> use the identical canonical string — no second "(dense-only results)"
> variant exists anywhere in the response surface.

---

## Tools → top-level envelopes

| Tool                                                                           | Success envelope                                                                                                                                                                       |
| ------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `enrich(query, entity_hints?, top_k=5, edge_budget=60, predicates?, release?)` | `{vector_chunks: [chunk], kg_matches: [match], errors: {}, budget: {edge_budget, returned, truncated}, warnings: [], grounding: {tier, reasons: []}, release_applied, release_source}` |
| `vector_search(query, collection?, limit=10, release?)`                        | `{results: [chunk], count, collection, warnings: [], release_applied, release_source}`                                                                                                 |
| `kg_find_entities(text, limit=10, release?)`                                   | `{entities: [entity], count, warnings: [], release_applied, release_source}`                                                                                                           |
| `kg_get_entity(entity_id)`                                                     | `{entity: <full doc> \| null}`                                                                                                                                                         |
| `kg_neighbors(entity_id, depth=1, types?, limit=100, release?)`                | `{nodes: [node], edges: [edge], truncation: {truncated, available, returned}, warnings: [], release_applied, release_source}`                                                          |
| `kg_path(from_id, to_id, max_hops=4, release?)`                                | `{nodes: [node], edges: [path_edge], warnings: [], release_applied, release_source}` — or the abstention envelope below                                                                |
| `kg_schema()`                                                                  | `{entity_types: [str], predicates: [str]}`                                                                                                                                             |

### Releases (issue #179)

The five search tools take `release` and report the scope they searched:
`release_applied` (the release, or `"all"`) and `release_source` (`"explicit"`, `"env"`
for `EMBEDDINGTON_DEFAULT_RELEASE`, `"manifest"` for the install's saved default,
`"sole-release"` or `"no-releases"`). Omitted, `release` means the install's default
release. A release name the stores don't hold returns an empty result and a warning,
`"unknown release '<x>': no results. Releases present: <names>"`. When several releases
are present and none is declared, an omitted `release` is refused rather than guessed:
`enrich` returns `errors: {release: "<message>"}` with `grounding.tier` `"none"`, and the
`kg_*` tools return `{..., error: "<message>"}`.

A release whose add stopped part way is **withheld**: searched by name, it matches as a
release with no data does. The vector lane returns nothing for it. The graph lane does not
return nothing: a release scope keeps entities tagged with the release, **untagged
entities, and entities tagged with a legacy-public release**
(`EMBEDDINGTON_LEGACY_RELEASES`), and edges with a provenance entry for the release **or a
legacy-public `pdf-legacy` one**. So a withheld scope still returns untagged entities and
the legacy-public graph data, exactly as a name with no data at all does.
`release="all"` applies no release filter, so it reaches whatever part of a half-added
release is in the stores.

**Install notes.** On a clone the installer manages, any tool's `warnings` (added to a
response that has none) can end with these lines, each a plain sentence:

- `"This install doesn't hold <newest>, the newest release; searched <release>."` — only
  on a call whose scope came from the saved default (`release_source` `"manifest"`).
- `"This install follows the single-release feed, which stops updating on <day>. Run
  `embeddington releases migrate` to move to per-release feeds."` — "stopped" once the day
  has come.
- A line naming `mcp/.env` and `EMBEDDINGTON_LEGACY_RELEASES` when the file holds a value
  that can't be used (the last good value stays in force).

`embeddington_status` adds, on an installer-managed clone, `releases`: `{present,
default, newest, available, partial}` (`present` is null when the store doesn't answer;
`available` is null when the offered list can't be read), and on a single-release install
`legacy_feed_retires_on` (an ISO date).

`enrich`'s `predicates` param (v0.3.0) is an optional relationship-predicate
allowlist scoping KG expansion — omit it unless you've already called
`kg_schema`. It's **case-insensitive** (the server upper-cases it before
use); unknown predicates are **not rejected**, just flagged — the call
still runs, and `warnings` gets `"unknown predicates (call kg_schema):
[...]"` listing them lowercased. Validation is skipped silently (no
warning either way) if `kg_schema` itself is unreachable — a transient
Arango outage degrades to "don't validate," not "reject everything."
Passing `predicates` also changes the basis for each match's
`truncation.available` from a `degree` sum to a `count_edges()` sum — see
the `match` sub-shape's basis-semantics note.

`enrich`'s top-level `budget` object: `edge_budget` echoes the requested
(or default) budget; `returned` is the total edge count across all
`kg_matches` after response-ceiling trimming (i.e. it reflects what you
actually got, not what was allocated); `truncated` is `true` if any
match's own `truncation.truncated` is `true`, or if the response-ceiling
trim (`EMBEDDINGTON_MAX_RESPONSE_TOKENS`) removed anything.

`enrich`'s top-level `warnings` is a flat list of free-text advisory
strings (not structured/keyed) — non-exhaustive examples: `"no entity
hints extracted — pass entity_hints for KG results"`, `"unknown
predicates (call kg_schema): [...]"`, `"response ceiling: vector chunks
trimmed"`, `"response exceeds ceiling even at floors — narrow with
predicates"`. Treat it as an advisory surface, not an error signal —
`warnings` can be non-empty even when `errors` is `{}`.

### `enrich`'s `grounding` object (v0.8.0, #47)

`grounding: {tier, reasons}` labels what the response **actually
contains**, classified from the FINAL post-ceiling-trim content by the
pure `mcp/grounding.py` classifier — not the pre-trim intermediate (a
regression test, `test_grounding_reflects_post_trim_not_pre_trim_content`,
pins this ordering; an order-swap mutant fails it):

| tier   | condition                                                                                                                                 | reasons                                                                                        |
| ------ | ----------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| `none` | zero post-threshold chunks AND zero KG edges                                                                                              | both constants (`"no vector chunks cleared the score threshold"`, `"no KG concepts resolved"`) |
| `weak` | not none, AND (an extracted identifier appears literally in NO returned chunk text or edge quote, OR exactly one retrieval half is empty) | names the missing identifier(s) and/or the empty half                                          |
| `ok`   | otherwise                                                                                                                                 | `[]`                                                                                           |

`reasons` is `[]` exactly when `tier` is `"ok"`. The reason strings are a
fixed set of constants — `REASON_NO_CHUNKS = "no vector chunks cleared the
score threshold"`, `REASON_NO_KG = "no KG concepts resolved"`,
`REASON_KG_EMPTY = "KG returned nothing for this query"` — plus a
dynamically-built `"identifier(s) <x>, <y> not found in any returned
content"` string when a query-extracted identifier token (the same
tokenizer the hybrid lexical lane uses) is absent from every chunk `text`
and edge `source_quote`.

This guards the issue #47 incident class, reproduced and live-verified in
`mcp/tests/gold/PR5-EVIDENCE.md`: "What is the sn_zz_fake_table used for?"
comes back with 5 on-topic chunks and 0 KG edges — a full-looking result —
but the asked-for table doesn't exist anywhere in the content. `grounding`
classifies this `weak`, with reasons `"identifier(s) sn_zz_fake_table not
found in any returned content"` and `"KG returned nothing for this
query"`, instead of silently handing back a padded-looking envelope. A
nonsense-query probe ("purple elephant quantum bicycle recipes") classifies
`none` (0 chunks / 0 edges); the fixed-11 and identifier-cohort probes
classify `ok` (`reasons: []`) — see the evidence file for the full live
gate table.

**Caller guidance (from the tool description, verbatim):** On
grounding.tier "none" or "weak", say what was not found rather than
answering from prior knowledge — never present an identifier that is not
in the returned content.

Classification is observation-only: no selection, threshold, or lane
behavior changed in this PR (the diff touches enrich envelope assembly,
the classifier module, the tool description, and tests only) — `grounding`
labels what `vector_chunks`/`kg_matches` already contain, it doesn't change
what they contain. `vector_search` still has no `grounding` key — it does
now carry a `warnings` channel (added in v0.10.0, giving it the equivalent
lexical-degradation signal that was this section's recorded follow-up from
PR 4's review).

**Error / edge cases (keys stay stable, `error` added):**

- `vector_search` unknown collection → `{results: [], count: 0, collection, error: "unknown collection '<x>'; allowed: [...]", warnings: []}` (no client is constructed — the allowlist is the only Qdrant scope guard; `warnings` still reflects lexical-lane status even on this early return).
- `enrich` `errors` is a **dict keyed by side** (`qdrant` / `arango`), `{}` on full success. The two sides run in parallel and fail independently — you can get `vector_chunks` with an `arango` error present. Total-KG-failure (e.g. `find_entities` itself unreachable) sets `errors.arango`; a single concept's expansion failing does not — see the `match.error` field instead, which scopes to that concept only.
- `kg_get_entity` not found → `{entity: null, error: "entity not found"}`.
- `kg_path` no path → `{nodes: [], edges: [], no_path: true}` (distinct from `error`).
- `kg_path` abstention → `{nodes: [], edges: [], abstained: true, reason: "<n> candidate path(s) within <max_hops> hops, none usable: <r> release-mediated (suppressed), <s> cross an intermediate vertex above degree 1000", hubs: [{id, name, type, degree}, ...]}`. Distinct from `no_path` (no candidate at all) and from `error`. `hubs` lists the over-ceiling intermediate vertices, highest degree first; it is empty when only release suppression fired.
- `kg_neighbors` / `kg_path` / `kg_find_entities` failure → same keys + `error` (for `kg_neighbors` this includes a stub `truncation: {truncated: false, available: null, returned: 0}`).

---

## Shared sub-shapes

### `chunk` (vector_search `results[]` and enrich `vector_chunks[]` — identical)

```jsonc
{
  "id": "c65c71ff-...",
  "score": 0.7256,
  "text": "# Submit an IoC Lookup request ...",   // full prose; never the raw _node_content blob
  "source": "github-sync",                         // COARSE — see note below
  "metadata": { "title": "...", "canonical_url": null, "source_uri": "...",
                "file_name": "...", "product": "...", "release": "australia", ... }
}
```

- `_node_content` is stripped — never present. `text` is always clean.
- **Don't cite `chunk["source"]`** — it's a coarse ingestion label (e.g. `"github-sync"`). Cite from `metadata`: prefer `metadata.title` + (`metadata.canonical_url` → `metadata.source_uri` → `metadata.file_name`). `canonical_url` can be `null`.

### `entity` (kg_find_entities `entities[]` and `match.variants[]`)

```jsonc
{
  "id": "entities_v2/feature__threat_lookup_auto-extraction",
  "name": "Threat lookup auto-extraction",
  "type": "Feature",
  "source_documents": ["IT Service Management"], // first 5 only (some entities have 1000s)
  "releases": ["brazil"], // version context; ~41% of entities populated (else null)
  "updated_at": "2026-06-04T00:00:00Z", // ISO timestamp of last KG write; sparse on edges — recency metadata, not a ranking signal (issue #46)
  "degree": 42, // graph 1-hop edge count, computed at seed time — added v0.3.0
}
```

- ⚠️ The legacy `description` key was **removed in upstream v0.3.5** (it was empty corpus-wide).
- **Ordering (upstream v0.3.7):** `find_entities` results are relevance-ranked — exact name match, then prefix, then substring; ties broken by graph degree (descending). So `entities[0]` is the core hub entity, not an arbitrary peripheral match. This is what `enrich` seeds KG traversal from. Since the view-seeded query (Track 1, 2026-09): the ranking is exact > prefix > substring > prose-token match, and the degree tie-break is applied over at most the top 200 BM25-ranked candidates rather than every substring match, so the ordering among low-rank substring hits beyond that cap can differ from the scan; the top hits for exact and prefix needles are unchanged. Installs without the `entities_v2_search` view keep the scan query.
- **`degree` (v0.3.0):** graph degree (1-hop edge count, any direction), computed once at `find_entities` time and carried through to `enrich`'s `match.variants[]`. It's the ranking tiebreaker for `find_entities` and, when an `enrich` call has no `predicates` filter, the estimate basis for `match.truncation.available` (see the `match` sub-shape below).
- `kg_get_entity` returns the **full doc** instead — richer: `{id, canonical_key, name, type, source_documents, schema_version, updated_at, releases}` (no `degree` — that field is only computed by `find_entities`'s ranking traversal).

### `match` (enrich `kg_matches[]`) — added v0.3.0, replaces the old `{entity, neighbors}` shape

```jsonc
{
  "concept": "cmdb", // normalized dedup key (casefolded, punctuation-collapsed name)
  "variants": [
    /* entity, ... */
  ], // same-name entities across types/hints, merged into one match; variants[0] = best-ranked (highest graph `degree`, ties broken by id)
  "nodes": [
    /* node, ... */
  ], // union of nodes across all variants' fetched neighborhoods
  "edges": [
    /* edge, ... */
  ], // budget-selected: diversity quota + relevance fill (see Ordering note below)
  "truncation": { "truncated": true, "available": 5000, "returned": 10 },
  "suggest": {
    // null unless truncated
    "kg_neighbors": {
      "entity_id": "entities_v2/...",
      "types": ["REQUIRES_ROLE", "..."],
      "limit": 100,
    },
    "multi_hop": "for dependency chains use kg_path(from_id, to_id)",
  },
  "error": null, // set on this concept's own Arango failure; other matches unaffected
}
```

All seven keys are **always present** — even when this concept's expansion failed (`nodes`/`edges` empty, `error` set) or the budget allocator gave it zero slots (`edges` empty, `truncation.truncated` reflects whether there was anything to expand — see below).

**Ordering:** the top-level `kg_matches[]` array is ordered by earliest contributing `entity_hints` index, then first-seen order within that index — i.e. concepts seeded (even partly) by your first hint sort before ones seeded only by later hints, matching `allocate_budget`'s relevance weighting. Within a match, `variants[0]` is the highest-`degree` variant (ties broken by id) — see above.

> **`truncation.available` is an estimate, not an exact count — never
> derive a dropped-edge count from it.** For a concept with no `predicates`
> filter, `available` is the sum of each variant's `degree` (a value
> computed once, earlier, at `find_entities` seed time). For a
> `predicates`-filtered concept, `available` is the sum of a separate
> `count_edges()` call per variant instead (degree doesn't reflect a
> predicate subset). Either way, `available` is computed by a _different_
> query than the one that actually fetches edges, on a live graph — it can
> legitimately disagree with what that later fetch returns.
>
> `truncation.truncated` and `truncation.returned` instead reflect the
> **actual fetch**: `returned` is the edge count after budget selection,
> and `truncated` is `true` when the fetched pool (before selection) held
> more edges than were kept — both numbers come from the _same_ fetch, so
> that comparison is exact. The one exception is a concept that received
> **zero budget slots** (nothing was fetched at all): there,
> `truncated = available > 0`, i.e. it falls back to the estimate because
> there is no fetch to compare against.
>
> **Consumers must not compute `available - returned` and treat it as an
> exact count of dropped edges** — the two fields are on different
> counting bases except in the unfiltered/no-predicate case, and even then
> they come from separate queries.

### `node` (kg_neighbors / kg_path `nodes[]` and `match.nodes[]`)

`kg_path` nodes[] do not carry `updated_at` (out of scope for #46) — the
block below reflects `kg_neighbors`/`match.nodes[]`.

```jsonc
{
  "id": "entities_v2/role__sn_ti.read",
  "name": "sn_ti.read",
  "type": "Role",
  "releases": ["brazil"],
  "updated_at": "2026-06-04T00:00:00Z", // ISO timestamp of last KG write; sparse on edges — recency metadata, not a ranking signal (issue #46)
} // per-entity version context (added upstream v0.3.5; null if unpopulated)
```

### `edge` (kg_neighbors `edges[]` and `match.edges[]`)

A v3 edge:

```jsonc
{
  "id": "4941593",
  "source": "entities_v3/feature__threat_lookup_auto-extraction", // _from, full _id
  "target": "entities_v3/role__sn_ti.read", // _to, full _id
  "predicate": "REQUIRES_ROLE",
  "confidence": 0.95, // float 0–1
  "extraction_type": "explicit", // "explicit" | "inferred" | "explet"(dirty typo) — added upstream v0.3.5
  "releases": ["australia", "brazil"], // the docs releases whose sources state it (else null) — added upstream v0.3.5
  "source_document": null, // null on v3; see best_provenance
  "source_quote": "The Predictive Intelligence ... plugin activates these ...", // verbatim, <=240 chars
  "updated_at": null, // ISO timestamp of last KG write; sparse on edges — recency metadata, not a ranking signal (issue #46)
  "origins": ["markdown"], // every origin that attested this edge — added v0.14.0
  "best_provenance": {
    // added v0.14.0. The best single source, picked from ALL of the edge's
    // sources, whatever release was asked for: by (in priority order) a
    // non-"pdf-legacy" origin over "pdf-legacy", then highest confidence,
    // then "explicit" over "inferred", then latest extracted_at, then
    // lowest source_document as a final tiebreak. Projected to 9 fields,
    // source_quote truncated to 240 chars and chunk_ids capped to its first
    // 5, same guards as every sibling field on this shape:
    "origin": "markdown",
    "source_document": "markdown/...", // this source's alone
    "release": "brazil", // this source's alone; the edge's are in `releases`
    "file_hash": "b7e2...",
    "chunk_ids": ["c_042"],
    "confidence": 0.95,
    "source_quote": "The Predictive Intelligence ... plugin activates these ...",
    "extraction_recipe": "markdown-v3",
    "extracted_at": "2026-08-20T00:00:00Z",
  },
}
```

A v2 edge has a `source_document` (e.g. `"IT Service Management"`), `releases` on
~33% of edges (else null), and **neither** `origins` nor `best_provenance`. Those
two are present only together, only on an edge that was written with
provenance, never as `[]` / `null`: check for the KEY, not its value.

**Ordering (upstream v0.3.7):** `kg_neighbors` edges come back ordered by **`confidence` desc, then provenance count desc (`LENGTH(releases)` on v2 — the graph has no provenance array yet; v3 sorts on `LENGTH(provenance)`), then per-predicate rank asc** (Track 1, 2026-09), so when `limit` truncates a hub the cap keeps the most-reliable, best-attested edges and interleaves predicates within a tied confidence band instead of returning one predicate's slice. On hubs whose depth-N neighborhood exceeds 5,000 candidate rows, the ranking is computed over the top 5,000 by confidence/provenance (`NEIGHBORS_POOL_CAP`) rather than the full traversal, to keep hub memory bounded at any depth. `match.edges[]` (enrich) is selected differently, and changed again in `v0.6.0` (#36): quotes from every candidate edge are batch-embedded once per call (`embed_batch`, in-process LRU-cached — repeated quotes across concepts or calls cost nothing extra) and cosine-scored against the query vector. Selection is then two-phase per concept: pass 1 spends a **diversity quota** — `EMBEDDINGTON_DIVERSITY_QUOTA` fraction of that concept's slots (default `0.40`) — walking predicates in relevance order and taking the best edge per distinct predicate, so a minority predicate's most-relevant edge still survives; pass 2 fills the remaining slots by relevance rank. Quota picks are emitted first, so if the response-ceiling trim later pops tail edges it sacrifices diversity last, not first. **Degradation:** if the batched embed call fails for any reason, selection falls back loudly to the pre-`v0.6.0` order (predicate-floor pass, then confidence-desc fill — byte-identical to `v0.5.1`) and `warnings` gets the exact string `"relevance scoring unavailable — selection degraded to confidence order"`; it is never a silent fallback. `enrich` stays depth-1 (a real hub already yields hundreds–thousands of depth-1 edges); for true multi-hop "how does A connect to B", use `kg_path`.

### `path_edge` (kg_path `edges[]`) — leaner than `edge`

```jsonc
{
  "source": "...",
  "target": "...",
  "predicate": "REQUIRES_ROLE",
  "extraction_type": "explicit",
  "releases": ["australia", "brazil"], // as on edge
  "source_document": null, // as on edge: null on v3
  "source_quote": "...",
  "origins": ["markdown"], // this and best_provenance: v3 only, same presence rule as edge
  "best_provenance": { "release": "brazil", "source_document": "markdown/..." /* ...as on edge */ },
} // NO id, NO confidence
```

### `kg_path` abstention (Track 1, 2026-09)

`kg_path` no longer returns the raw shortest path. It enumerates up to 20 candidate paths
in ascending length, drops any longer than `max_hops`, suppresses any whose intermediate
vertices include a `Release` node, and returns the first whose intermediates are all at or
below degree **1000** (`PATH_HUB_DEGREE_CEILING`; derived from the prod degree distribution
— median 1, p999 236, max 26,602 — so only the top few dozen vertices count as hubs).
Endpoints may be hubs. If candidates exist but none survive, the response is the abstention
envelope above. Consumers should present `abstained` as the answer ("these connect only
through `role__admin`") rather than retrying with a larger `max_hops`.

---

## `kg_neighbors` truncation (v0.3.0)

```jsonc
{ "truncated": true, "available": 812, "returned": 100 }
```

- **`truncated`** — `true` when the raw traversal fetched `>= limit` rows (pre-dedup). This is the reliable "you're not seeing the whole neighborhood" signal regardless of `depth`/`types`.
- **`available`** — populated **only** for `depth=1` calls that also pass `types`: an extra `count_edges()` query gives an exact, same-basis depth-1 count for that predicate filter. In every other case (`types` omitted, or `depth > 1`) it's `null` — an unfiltered depth-1 count isn't a meaningful ceiling for a filtered `returned`, and a depth-1 count is meaningless against a multi-hop traversal's `returned`. `count_edges()` failing (a secondary enrichment query) degrades `available` to `null` rather than discarding the `nodes`/`edges` payload already fetched.
- **`returned`** — `len(edges)` actually in this response, post-dedup.

---

## Field semantics & grounding guidance

Surfacing these fields only helps if the synthesizing prompt uses them:

- **`source_quote`** — verbatim extraction text, ≤240 chars. **Cite this** for any KG relationship you put in an answer. It's the high-value provenance field (an edge's `source_document` is null on v3, and on v2 often a coarse product name like `"IT Service Management"`).
- **`releases`** — ServiceNow release tags (e.g. `["brazil"]`). On a v3 edge: the docs releases whose sources state it, all of them, whatever `release` was asked for. On a v2 edge: what was recorded, often nothing. **Scope version-sensitive claims to it** — a relationship tagged with one release is not necessarily true in another. The #1 KG failure mode is asserting a release-specific fact as universal.
- **`extraction_type`** — `explicit` (directly stated) vs `inferred`. **Hedge inferred edges.** (Note: a `explet` typo value exists in some edges — treat as `explicit`; it's a data-quality item, surfaced as-is.)
- **`confidence`** — float 0–1 on `edge` (not on `path_edge`). Treat low-confidence edges as tentative.
- **`degree`** — graph 1-hop edge count on `entity`. A cheap "how big is this neighborhood" signal before you spend a `kg_neighbors` call; also the estimate basis behind `match.truncation.available` for unfiltered `enrich` concepts (see the basis-semantics note under the `match` sub-shape).
- **`updated_at`** (added issue #46) — ISO timestamp of last KG write; sparse on edges. Recency metadata, not a ranking signal — nothing in `find_entities`/`neighbors`/`enrich` sorts or filters by it.
- **`origins`** (v0.14.0) — which kinds of source attested this edge, e.g. `["markdown"]` or `["pdf-legacy", "markdown"]`. **Present only** on an edge that was written with provenance (a v3 edge) — check `"origins" in edge`, not its value. Absent on a v2-shaped edge or a v3 edge without provenance; treat "absent" as "no attestation recorded," not as evidence of anything.
- **`best_provenance`** (v0.14.0) — the best single source for the edge. Its `release` and `source_document` are that source's alone, so scope claims to the edge's `releases`, not to `best_provenance.release`. Present only alongside `origins` (same rule as above). When present, prefer its `source_quote` over the edge's own if they disagree, and take `source_document` from it (the edge's own is null on v3) — `best_provenance` reflects the ranking in the `edge` sub-shape, the top-level fields do not.

---

## Size guards (why things are capped)

Consumers (Claude Code / Desktop) have a ~75–100 KB single-tool-result cap.
embeddington bounds responses by:

- `source_quote` truncated to 240 chars, `source_documents` capped to the first 5.
- `kg_neighbors`/`kg_path` row counts capped by `limit` (default 100 / max 500 for neighbors). Don't raise `limit` on dense hub entities without `types` filtering.
- `enrich`, since v0.3.0, caps `top_k` (vector chunks, 1–50, default **5**, was 10) and `edge_budget` (KG edges **total across the whole response**, 1–200, default **60** as of v0.9.0 — was 40, and originally ~100 _per matched entity_ uncapped in aggregate pre-v0.3.0). The budget is allocated across matched concepts with relevance weighting and a per-concept floor; see the behavioral-change callouts at the top of this doc. The default of 60 is the PR 6 (#44) re-tune knee (`mcp/tests/battery_results/2026-07-20-pr6-final-sweep.md`, `mcp/tests/gold/PR6-EVIDENCE.md`): mean gold-recall@budget (frozen cross-family labels) rises 0.186→0.268→0.281 across `edge_budget` 20→40→60, then falls to 0.248 (80) and 0.225 (120) — relevance-aware selection (PR 3) makes a larger budget genuinely more relevant up to ~60; past that point the response-ceiling trim increasingly competes KG edges against the larger allocation, **reducing** relevance rather than merely plateauing. For stronger KG grounding prefer lowering `top_k` (to 3) rather than raising `edge_budget` past the default, which cedes more of the shared ceiling to KG edges.
- A server-side response-token ceiling (`EMBEDDINGTON_MAX_RESPONSE_TOKENS`, default `12000` estimated tokens at ~3 chars/token — deliberately pessimistic) trims the _whole_ `enrich` response deterministically (KG edges from the largest match first, then vector chunks, always respecting per-concept floors) if it's still too large after budgeting. This is server config, not a tool parameter — callers cannot raise `edge_budget` past what the ceiling allows.

---

## Hybrid vector retrieval & the `chunk_text` lexical index (v0.7.0)

Every vector call — `vector_search`, and `enrich`'s vector half — runs two
lanes and fuses them by reciprocal-rank fusion (RRF), spec §5 PR 4 / issue
#38:

- **Dense lane** — cosine search against the collection's embeddings,
  over-fetched (`max(limit*2, 10)` for `vector_search`, `max(top_k*2, 10)`
  for `enrich`), then filtered to `EMBEDDINGTON_SCORE_THRESHOLD` (default
  `0.50`) before fusion. Weak chunks are dropped, never padded back in to
  hit `limit`/`top_k` — see the behavioral-change callout above.
- **Lexical lane** — one MatchText search per identifier-like token
  (snake_case or dotted, e.g. `cmdb_rel_ci`, `com.snc.discovery`, capped at
  3 tokens) extracted from the query, against a consumer-local `chunk_text`
  full-text field. Qdrant's word tokenizer splits on underscores/punctuation,
  so the raw MatchText hit is subtoken-AND, not literal — the lane
  post-filters to chunks containing the literal token (case-insensitive)
  before fusion, and over-fetches to `max(limit*2, 25)` / `max(top_k*2, 25)`:
  common-subtoken identifiers (`pm_project` → `{pm, project}`) can push a
  literal-token chunk as deep as rank 14–23 in the subtoken-filtered lane, so
  a shallower fetch would post-filter to empty. A lexical lane only runs
  when the `chunk_text` index is `"ready"`; a lane that raises is logged and
  dropped (never propagated) — the fused result still reflects whichever
  lanes did succeed. Live-validated: the identifier query cohort gets a
  literal-match chunk in its fused top-5 4/4 (`PR4-EVIDENCE.md`).

**This envelope does NOT carry a `lexical` key.** Internally, the vector
fan-out returns `{chunks, error, vector, lexical: {tokens, active}}` from a
private helper (`enrich.py::_vector_side`) — but only `chunks`/`error` reach
the tool response, as `vector_chunks`/`errors.qdrant` for `enrich` and
`results`/`error` for `vector_search`. `lexical.tokens`/`lexical.active` are
consumed server-side (to decide whether to emit the degradation warning
below) and never appear in the JSON either tool returns — don't code against
a `lexical` field in the response.

**`chunk_text` index lifecycle:** the field and its full-text index live on
the consumer's own Qdrant collection — never part of the published
baseline/diff snapshots. The install and the updates build them. The MCP server
never writes to Qdrant: it looks at the index when it starts and, while it isn't
`"ready"`, again on `enrich`/`vector_search` calls, at most once per 60s per
process. So it notices a finished index without a restart, but a restart doesn't
build one. If the warning below stays, run `embeddington update`, which finishes
what is missing, or only that step: `.venv/bin/embeddington-consume ensure-index`
in the install folder. States that matter to a caller:

- **`"ready"`** — the lexical lane runs normally; `warnings` carries no
  lexical-degradation entry (from either tool).
- **`"building"` / `"absent"`** (materialized-but-indexing, or missing
  entirely) — the lexical lane is skipped for that call (dense-lane-only
  result), and **both tools** append the exact string
  `"lexical lane degraded — chunk_text index not ready"` to `warnings`
  (v0.10.0) — unconditionally, regardless of whether the query itself
  contained identifier-like tokens. (Prior to v0.10.0, `enrich` only added
  this note when the query had identifier tokens — since there was nothing
  for the lexical lane to have contributed on a token-free query — and
  `vector_search` had no `warnings` channel at all, signaling the
  degradation only implicitly via a dense-lane-only, possibly shorter
  `results` list. Both gaps are closed: the note is now unconditional and
  explicit on every call, on every return path, for both tools.)
- **`"unavailable"`** — the look at the index itself failed (e.g. Qdrant
  unreachable); same degraded (skip + unconditional `warnings` note on both
  tools) behavior as above.

The first build after a restore covers the whole corpus
(measured: 152,191/152,194 points in ~3m30s on the reference stack — 3
no-prose points are excluded by design). It is part of the import itself, so no
tool call waits for it.

---

## Routing notes (Qdrant)

- `vector_search(collection=...)` selects which allowlisted Qdrant collection to
  search; the query is automatically embedded with the matching encoder for that
  collection. Defaults to `technology` (the ServiceNow MD corpus).
- `enrich` and all KG tools always use the `technology` collection + the single
  shared ServiceNow graph (`entities_v2` / `relationships_v2` / `servicenow_graph_v2`).

---

_Changelog of shape-affecting releases: upstream v0.3.0 (vector_search collection
param), upstream v0.3.4 (edge `source_document` + `source_quote`), upstream
v0.3.5 (edge `releases` + `extraction_type`; entity `description`→
`source_documents`+`releases`; node `releases`) — legacy references predating
embeddington's own version line, see the note under "Current as of" above._

_embeddington `v0.3.0`: `enrich` response-level `edge_budget` (concept dedup,
predicate-diversity selection, explicit `truncation`/`suggest`, per-concept
error scoping, `predicates` filter), server-side `EMBEDDINGTON_MAX_RESPONSE_TOKENS`
ceiling, `kg_neighbors` explicit `truncation`, entity `degree`. Full details in
`CHANGELOG.md` (repo root) — that file, plus `pyproject.toml` / git tags, is
the current, tag-tracked version history going forward._
