# Neo4j side-by-side eval: rerun guide

These scripts compare embeddington's real MCP tools on two stores holding the same data:
the current pair (Qdrant + ArangoDB, in the battery stack) and Neo4j Community. The harness
covers staging, loading, a record-level fidelity gate, parity, and performance and memory.

- Issue: whiffernet/embeddington#149
- Results and decision: [`../battery_results/2026-11-29-neo4j-eval-report.md`](../battery_results/2026-11-29-neo4j-eval-report.md)
- Datasets: **P** is the latest restic backup of production. **C** is the public
  `baseline-2026-09c` release.

## Safety rules (hard; read first)

| Rule                                                               | Detail                                                                                                                                                                                                                                                                                                                                      |
| ------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Test ports only, loopback only                                     | 19411 battery Qdrant, 19412 battery Arango, 18100 embed sidecar, 19413 Neo4j HTTP, 19414 Neo4j Bolt. `safety.assert_test_endpoint` rejects any other port and any non-loopback host                                                                                                                                                         |
| Production ports are forbidden                                     | **6333 / 6334 (Qdrant) and 8529 (Arango).** Never point anything at them. Never `compose up` the consumer stack                                                                                                                                                                                                                             |
| `env -u ARANGO_ROOT_PASSWORD` on every compose and harness command | The login shell exports **production's** `ARANGO_ROOT_PASSWORD`, and docker compose lets shell env beat `--env-file`. Without `env -u`, a fresh battery Arango silently initialises with production's password. The harness strips `ARANGO_*` / `QDRANT_*` / `NEO4J_*` from its child processes, but your own compose calls are not covered |
| Test credentials                                                   | `~/.config/embeddington-neo4j-eval/test.env` (mode 0600). It holds `NEO4J_PASSWORD` and `ARANGO_ROOT_PASSWORD`, test-only values. Never print them. Neo4j auth is set on the first start of its volume, so rotating the password means removing the `neo4j_data` volume                         |
| Memory pre-flight                                                  | Live entry points call `safety.preflight()`, which refuses to start below 16 GB `MemAvailable`. Do not lower the threshold; the Spark shares unified memory with vLLM and flux (July 2026 OOM incident)                                                                                                                                     |
| Watchdog                                                           | Run it for the whole live session. It stops **only** the `embeddington-neo4j` and `embeddington-battery` compose projects if `MemAvailable` drops below 8 GB                                                                                                                                                                                |
| Data sources                                                       | File-based only. Restic is read-only and restores into `$NEO4J_EVAL_SCRATCH/P/restic`. Production is never read or written                                                                                                                                                                                                                 |

## Prerequisites

- **Tools:** docker with compose v2, `gh` (authenticated, to download the C release), `restic`
  (0.18 used), and `curl`.
- **Restic password:** in `~/.restic-password`, or set `RESTIC_PASSWORD_FILE`.
- **Environment:** nothing site-specific is committed; export these before any step:

  | Variable                 | Needed by                     | Meaning                                                                                                                                                                 |
  | ------------------------ | ----------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
  | `NEO4J_EVAL_SCRATCH`     | every step and the live tests | Scratch root for restores, dumps, manifests and per-run JSON. Optional: defaults to `$XDG_CACHE_HOME/neo4j-eval-scratch`, else `~/.cache/neo4j-eval-scratch` |
  | `NEO4J_EVAL_RESTIC_REPO` | `stage_data P` only           | The restic repository (the `restic -r` value). Required for P, no default; staging P stops with a message naming the variable when it is unset                            |
  | `NEO4J_EVAL_STAGE_ROOT`  | `stage_data P` only           | Absolute path under which the backup job staged `qdrant/technology.snapshot` and `arango/knowledge_graph` (as recorded in the snapshot). Required for P, no default     |

  The scratch root is read once at import, so export it before launching a step. It holds
  restores of production data, so every live entry point checks it first (`safety.secure_scratch_root`):
  a missing directory is created with mode 0700, and the step refuses to run unless the path
  is a real directory (not a symlink), owned by you, with no group or other access (mode 0700). The same
  check applies to an explicit `NEO4J_EVAL_SCRATCH`; never point it at a shared path such as
  `/tmp/neo4j-eval-scratch`.
- **Python venv:** the repo-root `.venv`, Python 3.12:
  ```bash
  REPO=/path/to/embeddington          # your checkout
  $REPO/.venv/bin/pip install -r $REPO/mcp/requirements.txt -r $REPO/mcp/requirements-dev.txt
  $REPO/.venv/bin/pip install 'qdrant-client==1.16.2' zstandard   # consumer restore ops
  ```
  `mcp/requirements.txt` already carries `neo4j`, `regex` and `snowballstemmer==2.2.0`.
  Keep that stemmer version, because it matches Arango 3.12.4's Snowball.
- **Disk:** about 15 GB free for a P Neo4j volume after a fresh load (store plus tx logs), plus
  the battery volumes and the scratch restores.

### Import workaround: the `run_mod.py` launcher

`mcp/qdrant_client.py` shadows the Qdrant SDK whenever `mcp/` is first on `sys.path`. The
consumer restore helpers that `stage_data`, `load_neo4j` and `fidelity` import need the real
SDK. Create this launcher once (any path outside the repo works):

```bash
export NEO4J_EVAL_SCRATCH="${NEO4J_EVAL_SCRATCH:-$HOME/.cache/neo4j-eval-scratch}"
install -d -m 700 "$NEO4J_EVAL_SCRATCH"
cat > "$NEO4J_EVAL_SCRATCH/run_mod.py" <<'EOF'
"""Preload the real qdrant_client SDK, then put mcp/ on sys.path and run a module."""
import os, runpy, sys
import qdrant_client, qdrant_client.models  # noqa: F401  (real SDK, cached in sys.modules)
repo = os.environ["REPO"]
sys.path.insert(0, f"{repo}/mcp")
sys.path.append(f"{repo}/src")
mod = sys.argv[1]
sys.argv = [mod] + sys.argv[2:]
runpy.run_module(mod, run_name="__main__")
EOF
```

Run it with `python -P`, so the current directory never lands on `sys.path`. The sections below
use this shorthand:

```bash
export REPO=/path/to/embeddington
export NEO4J_EVAL_SCRATCH=/path/to/neo4j-eval-scratch
ENVF=$HOME/.config/embeddington-neo4j-eval/test.env
RUN="env -u ARANGO_ROOT_PASSWORD REPO=$REPO $REPO/.venv/bin/python -P $NEO4J_EVAL_SCRATCH/run_mod.py"
```

`parity_sweep` and `perf_memory` start their per-store workers as
`python -m tests.neo4j_eval.parity_sweep --worker …` with `cwd=mcp/`, which is fine because the
workers want the local `qdrant_client.py`. Integration tests run with plain pytest from `mcp/`.

## End-to-end run

Run P and C one after the other, not together; the host may not fit both. The order below is
the one used on 2026-11-29.

### 0. Pre-flight and watchdog

```bash
$RUN tests.neo4j_eval.safety preflight          # exit 1 = not enough memory; wait, don't lower it
$RUN tests.neo4j_eval.safety watchdog           # run in the background (e.g. a harness bg job)
```

### 1. Bring up the stacks

```bash
cd $REPO/mcp/tests
# Battery: Qdrant 19411, Arango 19412, embed 18100. Arango needs 12g for the P path tests:
# unbounded coverage_only path queries OOM-killed it at 4g and at 8g.
env -u ARANGO_ROOT_PASSWORD ARANGO_MEMORY_CAP=12g \
  docker compose -p embeddington-battery -f docker-compose.battery.yml --env-file "$ENVF" up -d

# Neo4j 19413/19414. heap = max(512m, 25% of cap), pagecache = 50% of cap.
env -u ARANGO_ROOT_PASSWORD NEO4J_MEMORY_CAP=8g NEO4J_HEAP=2g NEO4J_PAGECACHE=4g \
  docker compose -p embeddington-neo4j -f docker-compose.neo4j.yml --env-file "$ENVF" up -d
```

For clean size numbers, load each dataset into a **fresh** Neo4j volume. This test-only volume
can be recreated at any time:
`env -u ARANGO_ROOT_PASSWORD docker compose -p embeddington-neo4j -f docker-compose.neo4j.yml --env-file "$ENVF" down -v`, then run `up -d` again.
Never run `down -v` on any other project.

### 2. Stage the data into the battery stack

```bash
export NEO4J_EVAL_RESTIC_REPO=... NEO4J_EVAL_STAGE_ROOT=...   # P only; see Prerequisites
$RUN tests.neo4j_eval.stage_data P                         # restic snapshot "latest" (pinned in manifest)
$RUN tests.neo4j_eval.stage_data P --restic-snapshot <id>  # or a specific snapshot
$RUN tests.neo4j_eval.stage_data C                         # gh release download baseline-2026-09c
$RUN tests.neo4j_eval.stage_data {P|C} --ensure-analyzers  # repair only: recreate norm_en analyzer + search view
```

Each run writes `$NEO4J_EVAL_SCRATCH/<P|C>/manifest.json` with the counts, the Arango
database and the Qdrant collection. P uses `knowledge_graph` / `technology`. C uses
`technology_kg` / `technology_c`, so C can be staged alongside P. Both datasets are filtered to
the v3 KG collections; this is required for C, whose dump also carries a v2 view that breaks a
fresh restore.

### 3. Load Neo4j

```bash
$RUN tests.neo4j_eval.load_neo4j --dataset P               # wipes ONLY the Neo4j test DB, then loads
$RUN tests.neo4j_eval.load_neo4j --dataset P --vector-quantization on   # variant (default off)
$RUN tests.neo4j_eval.load_neo4j --dataset P --rebuild-vector-index --vector-quantization off  # index only
```

The loader stamps the manifest's Qdrant collection on the single `:CollectionMeta` node
(`qdrant_collection`: `technology` for P, `technology_c` for C). The Neo4j vector client fails
closed on any other collection name, and a database loaded before this stamp existed must be
reloaded. With `EMBEDDINGTON_STORE=neo4j` the server's startup probe checks only
`DEFAULT_QDRANT_COLLECTION`. Outputs go to `<scratch>/<ds>/load_timings.json`. Source edges with a missing endpoint are
written to `<scratch>/<ds>/dangling_edges.json` (P has 2). Expect about 650 s for P and about
310 s for C.

### 4. Fidelity gate (must pass before anything else)

```bash
$RUN tests.neo4j_eval.fidelity --dataset P    # exit 0 only on PASS; writes <scratch>/P/fidelity.json
```

Non-vacuity check (optional; P only, done once): corrupt the Neo4j copy, for example by changing
one embedding element by 1 ulp, deleting one relationship and editing one `provenance_json`.
Fidelity must exit 1 listing exactly those records. Then restore the originals, or reload, and
re-run until it passes.

### 5. Live integration (parity) tests

```bash
cd $REPO/mcp
env -u ARANGO_ROOT_PASSWORD NEO4J_EVAL_DATASET=P $REPO/.venv/bin/python -m pytest \
  tests/test_neo4j_vector_client.py tests/test_neo4j_kg_client.py -m integration
```

Set `NEO4J_EVAL_DATASET=C` for C, where 47 tests take about 23 min. The tests skip when the
stack is unreachable. Expected on P: the `role__admin` depth-2 hub latency test can exceed its
2.0 s budget. That is a reported finding; do not loosen the test.

### 6. Parity sweep (the §5.6 gate)

```bash
$RUN tests.neo4j_eval.parity_sweep --dataset P   # exit 0 on PASS
```

The sweep writes `mcp/tests/battery_results/<date>-neo4j-parity-<ds>.{json,md}`. A diff passes
only when it is identical, or explained by a live tie proof or a two-way counterfactual replay
(see `tie_explain.py`).

### 7. Perf and memory

```bash
$RUN tests.neo4j_eval.perf_memory --dataset P --step-down 8g,6g,4g
$RUN tests.neo4j_eval.perf_memory --dataset C --step-down 8g,6g,4g,3g
# options: --reps N (default SWEEP_REPS or 5); --restore-cap 8g (cap restored afterwards)
```

The step-down recreates only the Neo4j container at each cap; the data volume is kept. It stops
at the first failing cap and then restores `--restore-cap`. Results go to
`mcp/tests/battery_results/<date>-neo4j-perf-<ds>.{json,md}`. Memory is sampled from
`docker stats` about every 3.3 s.

### 8. Teardown

```bash
env -u ARANGO_ROOT_PASSWORD docker compose -p embeddington-neo4j -f $REPO/mcp/tests/docker-compose.neo4j.yml --env-file "$ENVF" stop
env -u ARANGO_ROOT_PASSWORD docker compose -p embeddington-battery -f $REPO/mcp/tests/docker-compose.battery.yml --env-file "$ENVF" stop
# then stop the watchdog
```

Delete `$NEO4J_EVAL_SCRATCH` (the restores and dumps) only when the results are no
longer needed.

## Module map

| File                                                   | Role                                                                                                                                                                      |
| ------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `safety.py`                                            | endpoint allowlist, 16 GB pre-flight, 8 GB watchdog (CLI: `preflight` / `watchdog`)                                                                                       |
| `stage_data.py`                                        | restic (P) or GitHub release (C), then battery Qdrant + Arango via the consumer restore ops; v3 filter; analyzer repair                                                   |
| `load_neo4j.py`                                        | battery to Neo4j, with no re-encoding (mapping in `mcp/neo4j_mapping.py`); constraints and indexes; timings                                                               |
| `fidelity.py`                                          | record-level gate: bit-identical vectors, canonical-JSON properties, edge endpoints and direction                                                                         |
| `parity_sweep.py`                                      | runs the real MCP tools per store in separate subprocesses (`EMBEDDINGTON_STORE`) and compares them                                                                       |
| `tie_explain.py`                                       | live tie proofs and counterfactual replays used by the sweep                                                                                                              |
| `perf_memory.py`                                       | latency (first call, warm p50/p95), docker memory sampling, sizes, cap step-down                                                                                          |
| `mcp/neo4j_vector_client.py`, `mcp/neo4j_kg_client.py` | the Neo4j store behind `EMBEDDINGTON_STORE=neo4j` (`NEO4J_URI` / `NEO4J_USER` / `NEO4J_PASSWORD` / `NEO4J_DATABASE`; `EMBEDDINGTON_NEO4J_VECTOR_CANDIDATES`, default 500) |
