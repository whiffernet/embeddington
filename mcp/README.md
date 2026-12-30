# embeddington MCP

> _"That tablet really tied the graph together."_

This is the bundled MCP server that lets Claude reach into your local
knowledge graph and actually look things up — the vectors, the entities, the
relationships, the whole rug. It hands Claude structured JSON. Claude does the
thinking. There's no other model in the loop, no external API, no cloud
service quietly phoning home. The Dude keeps it local, man.

You ask Claude a question; Claude calls these tools; the tools query your
Qdrant collection and your ServiceNow ArangoDB graph and return clean,
citable JSON; Claude reasons over it and answers. That's the whole story.

## What shows up in Claude

The installer wires this server into Claude for you. The name Claude shows comes straight
from the config key, not from anything magic in the code:

- **Claude Code, inside the clone**, auto-discovers the `.mcp.json` at the repo root. The
  `embeddington` key under `mcpServers` is the name you'll see, and its tools appear as
  `mcp__embeddington__vector_search`, `mcp__embeddington__enrich`, and so on. That
  `.mcp.json` starts `mcp/run-server`, a small launcher that runs the server with the
  clone's `.mcp-venv` (or the older `.venv` while the server's packages aren't in `.mcp-venv`).
- **Claude Code, everywhere else**, uses the installer's user-scope registration,
  **`embeddington-local`** (tools `mcp__embeddington-local__…`).
- **Claude Desktop (macOS):** the installer adds embeddington to Claude Desktop for you:
  during install or Repair, and once on an interactive update while Desktop is installed
  but not wired. It opens Desktop's own install window for a small extension; if that
  can't work, it shows the exact change to `claude_desktop_config.json`, saves a backup,
  and adds one `embeddington-local` entry. If your organization blocks extensions (Install
  is greyed out), press Enter in the installer and answer no: it uses the config file. Said no, or installed Desktop later? Run
  `embeddington-setup --desktop`. `embeddington status` suggests it while Desktop isn't
  wired. If your state dir isn't the default, the entry carries `EMBEDDINGTON_HOME`,
  because Desktop started from the Dock doesn't see your shell's variables.

The registration and the Desktop entry name `.mcp-venv/bin/python` and `mcp/server.py` by
absolute path. To add the Desktop entry by hand, this is the shape the installer writes;
use your own clone's path:

```json
{
  "mcpServers": {
    "embeddington-local": {
      "command": "/Users/you/embeddington/.mcp-venv/bin/python",
      "args": ["/Users/you/embeddington/mcp/server.py"],
      "env": { "EMBEDDINGTON_LIMITED_MODE": "1" }
    }
  }
}
```

No password goes in it: the server reads `ARANGO_ROOT_PASSWORD` from the clone's
`consumer/.env`. Add `"EMBEDDINGTON_HOME": "<your state dir>"` to `env` only when your
state dir isn't the default. `EMBEDDINGTON_LIMITED_MODE` keeps the server answering while
the local stack is still starting, instead of the client reporting a closed connection.

Config files live at:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Linux: `~/.config/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

Keep your existing MCPs — just merge the `embeddington-local` block in. Then quit Claude
Desktop fully and open it again. The Claude Code command for the same thing is in
[docs/manual-install.md](../docs/manual-install.md).

## Install the deps

```bash
# run from: repo root
.venv/bin/python -m venv .mcp-venv  # or any Python 3.12+ in place of .venv/bin/python
.mcp-venv/bin/python -m pip install -r mcp/requirements.txt
```

The installer does this for you. The server has its own environment, `.mcp-venv`, apart
from the installer's `.venv`, and every config it writes points at
`.mcp-venv/bin/python`.

That's `fastmcp`, `python-arango`, `python-dotenv`, `httpx`, and `pydantic`. The tests run with
`fastmcp` 4, and a 5 stays out until they have run with it.
The Dude abides by a short requirements file.

## Environment variables

The server reads its connection details from the environment (set them in the
`.mcp.json` / Desktop `env` block, or a `.env` next to `server.py`). New
information is welcome to come to light here:

| Variable                       | Example                       | What it points at                                                                                                                             |
| ------------------------------ | ----------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- |
| `QDRANT_URL`                   | `http://127.0.0.1:6333`       | Your Qdrant instance (holds the `technology` collection).                                                                                     |
| `QDRANT_API_KEY`               | _(unset)_                     | Its key. Unset, this install's own Qdrant gets the one in the clone's `consumer/.env`; any other gets none.                                   |
| `ARANGO_URL`                   | `http://127.0.0.1:8529`       | Your ArangoDB instance (holds the ServiceNow graph).                                                                                          |
| `ARANGO_DATABASE`              | `technology_kg`               | The database with `entities_v2`, `relationships_v2`, `servicenow_graph_v2`.                                                                   |
| `ARANGO_USER`                  | `root`                        | The Arango user the server authenticates as.                                                                                                  |
| `ARANGO_PASSWORD`              | _(required)_                  | That user's password. Unset, it's read from `ARANGO_ROOT_PASSWORD` in the clone's `consumer/.env`; with neither, the server refuses to start. |
| `EMBED_URL`                    | `http://127.0.0.1:8100/embed` | The local embedding service, producing 1024-dim `bge-m3` vectors.                                                                             |
| `EXTRA_QDRANT_COLLECTIONS`     | _(unset)_                     | Optional. Additional collections to allow, as `name:embed_index` pairs.                                                                       |
| `EMBEDDINGTON_KG_SCHEMA`       | `v2` (default)                | Which physical Arango collection/graph generation to read. See below.                                                                         |
| `EMBEDDINGTON_DEFAULT_RELEASE` | _(unset)_                     | Optional. Overrides the install's saved default release for a call that names none; `all` searches every release.                             |
| `EMBEDDINGTON_LEGACY_RELEASES` | _(unset)_                     | Releases whose older shared graph data stays in every release scope. Unset means `zurich`; empty means none. See below.                       |

### Schema generations

`EMBEDDINGTON_KG_SCHEMA` lives in `mcp/.env`, defaults to `v2`, and picks which
collection/named-graph generation the server reads — it does not change any tool's
interface, only which rows back it. Set it to `v3` only when the graph this server
points at is actually a `v3` generation: for an install managed by the consumer
package, that env var is written automatically after a `v3` re-baseline, so a normal
deployment never has to touch it by hand. Running the server standalone against a
`v3` store means editing `mcp/.env` and restarting.

The two generations differ in what an edge carries:

- **`v2`** — edges have no `origins` or `best_provenance` keys at all. Absence means
  no per-edge provenance model exists yet, not that provenance was stripped.
- **`v3`** — every edge carries both: `origins` (which sources attest it) and
  `best_provenance` (the strongest one). This is also what unlocks `coverage_only`
  (see `enrich`, `kg_neighbors`, `kg_path` below): it excludes an edge whose only
  origin is `pdf-legacy`, the pre-v3 corpus with the weakest attestation. `enrich`
  defaults `coverage_only` to `True`; `kg_neighbors` and `kg_path` default it to
  `False`, since a graph traversal is more often used to confirm a specific edge
  exists than to sample the corpus's coverage. Under `v2`, where there is no
  `origins` to filter on, `coverage_only` is a no-op.

### Serving a differently-named collection

> _"Over the line!"_ — the allowlist, on a collection name it was never told about.

`EXTRA_QDRANT_COLLECTIONS` is empty by default, and a normal install never needs it — your
local collection is called `technology` and that name is already allowed.

It exists for deployments whose Qdrant holds the corpus under a different name. The value is a
comma-separated list of `collection:embed_index` pairs:

```
EXTRA_QDRANT_COLLECTIONS=technology_v2:technology
DEFAULT_QDRANT_COLLECTION=technology_v2
```

**The two halves of a pair are different things.** The left is the Qdrant _collection_; the
right is the `/embed` _index token_ that selects the encoder. They are usually the same string,
which is why the distinction is easy to miss — but if the embed index does not resolve to the
model that produced the stored vectors, queries are embedded by the wrong encoder. bge-large and
bge-m3 are both 1024-dim, so **nothing raises**. No error, no warning, just answers that have
wandered off. A score collapse is the only symptom — you are not wrong, you are just
un-encoded.

Set the collection in the allowlist before pointing `DEFAULT_QDRANT_COLLECTION` at it — the
server refuses to start if its default names a collection that is not allowed.

Use LAN hostnames instead of `127.0.0.1` if Claude runs on a different machine
than the data services. An embeddington install answers only its own computer until you run
`embeddington settings set stack.network_access on` there
([who can connect](../docs/configuration.md#who-can-connect)).

**Remote root is refused by default.** If `ARANGO_USER` is `root` (the
default) and `ARANGO_URL` is a non-loopback host — including a LAN
hostname, per the note above — the server refuses to start:
`SystemExit` naming a read-only user it
expects instead. This exists to stop a misconfigured remote Arango from
booting clean under full-admin creds. For local root against a loopback
`ARANGO_URL` (the common dev setup), the gate doesn't apply. To
deliberately run `root` against a remote store anyway, set
`EMBEDDINGTON_ALLOW_REMOTE_ROOT=1`.

## The tools

Eight of them. Maude would approve of the precise ones.

**`enrich` is the fullest and most robust tool in the box — start there.** A single call
runs vector search **and** graph traversal (entity match + 1-hop neighbors) in parallel and
hands Claude both the documents and the connected structure, so it has the most to reason
over in one shot. Six more are for targeted drill-downs once you know where you're
headed, and `embeddington_status` says whether the stack behind them is up.

| Tool                                               | What it does                                                                                                                                            | Needs embed service? |
| -------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------- |
| `enrich(query, entity_hints, top_k, release)`      | **The default move** — vector search **and** KG entity match + 1-hop neighbors, in parallel. The richest single call.                                   | Yes                  |
| `vector_search(query, collection, limit, release)` | Raw vector search against an allowlisted Qdrant collection (defaults to `technology`).                                                                  | Yes                  |
| `kg_find_entities(text, limit, release)`           | Fuzzy-match entity names; relevance-ranked, hub entities win.                                                                                           | No                   |
| `kg_get_entity(entity_id)`                         | Fetch one full entity document by its `_id`.                                                                                                            | No                   |
| `kg_neighbors(entity_id, depth, types, release)`   | Traverse connected entities + edges around a node (depth 1–3).                                                                                          | No                   |
| `kg_path(from_id, to_id, max_hops, release)`       | Shortest usable path between two entities; suppresses release-mediated paths and abstains (with the hub named) instead of returning a hub-mediated one. | No                   |
| `kg_schema()`                                      | List the entity types and relationship predicates in the graph.                                                                                         | No                   |
| `embeddington_status()`                            | Whether the local stack is up, and the commands that fix it when it isn't. Answers even while the stack is down.                                        | No                   |

The install fields `embeddington_status` reports, the client record (`mcp_clients.json`,
at most 20 clients) and the "updates have stopped" notice apply only to a clone the installer
manages; any other deployment of the server reads none of the installer's records and
writes nothing.

### Releases

An install can hold several ServiceNow docs releases (Zurich, Australia, Brazil). The five
search tools take `release`: omit it to search the install's default release (the newest,
unless the user chose another), name one to scope to it, or pass `all` to span every
release. A name the stores don't hold returns nothing, plus a warning listing the releases
present. A release whose add stopped part way matches nothing by name, as if absent, though
`all` still reaches whatever part of it is in the stores. Each response says what it
searched: `release_applied` (the release, or `all`) and `release_source` (`explicit`, `env`
for `EMBEDDINGTON_DEFAULT_RELEASE`, `manifest` for the install's saved default,
`sole-release` or `no-releases`).

On a clone the installer manages, every tool response can end its `warnings` with install
notes: the install doesn't hold the newest release (on a call that searched the saved
default); a single-release install's feed stops updating on a given day, or has stopped,
and `embeddington releases migrate` moves it; or `mcp/.env` holds an
`EMBEDDINGTON_LEGACY_RELEASES` value that can't be used. `embeddington_status` adds
`releases` (`present`, `default`, `newest`, `available`, `partial`) and, on a
single-release install, `legacy_feed_retires_on`.

`EMBEDDINGTON_LEGACY_RELEASES` names the releases whose older shared graph data (provenance
`pdf-legacy`) every release scope keeps. Unset, it means `zurich`, which keeps a
single-release install's graph whole. The installer writes it empty once the install holds
releases (Zurich is then a release of its own) and removes it again on
`embeddington releases migrate --undo`. Unless it was set in the server's own environment,
the server re-reads it from `mcp/.env` whenever that file changes, so no restart is needed.

`vector_search` and `enrich` embed the query first, so they need `EMBED_URL`
reachable. The `kg_*` traversal tools talk to ArangoDB only — pure graph, no
embeddings.

Every tool returns structured JSON, never prose. Edges carry their
`source_quote`, `confidence`, `extraction_type`, and `releases` so Claude can
cite verbatim, treat inferred edges as tentative, and scope version-sensitive
claims. The Stranger appreciates a man who shows his sources.

Nodes and edges also carry `updated_at` — an ISO timestamp of the last KG
write, sparse on edges. It's recency metadata, not a ranking signal: nothing
in `find_entities`/`neighbors`/`enrich` sorts or filters by it. See
`RESPONSE_SHAPES.md` for the exact shape per tool.

`enrich`'s KG edge selection is relevance-aware (`v0.6.0`, #36): edge
`source_quote`s are cosine-scored against the query (one batched, LRU-cached
embed call per `enrich`) and selected by a diversity-quota-then-relevance
pass rather than confidence alone — tunable via `EMBEDDINGTON_DIVERSITY_QUOTA`
(default `0.40`). If the embed call fails, selection degrades loudly to the
old confidence-order behavior with a warning, never silently. Be honest with
yourself about latency: a cold call on a CPU embed sidecar can take several
seconds (batch-embedding every pooled quote); the LRU cache and a GPU-backed
embed service both bring warm calls back down to roughly the pre-change cost.

Vector retrieval (`vector_search` and `enrich`'s vector half) is hybrid
(`v0.7.0`, #38): a dense cosine lane is fused, by reciprocal-rank fusion,
with a lexical lane per identifier-like token in the query (`cmdb_rel_ci`,
`com.snc.discovery`) — ServiceNow queries lean hard on exact table/field/
plugin names, which is precisely where dense-only retrieval was weakest. The
lexical lane runs against a **consumer-local** `chunk_text` full-text index
that the server creates automatically on its own — every server start
ensures it exists, and the first-ever materialization on a fresh restore
covers the whole corpus (measured ~152k points in ~3.5 minutes on the
reference stack); a baseline restore recreates the Qdrant collection from
scratch and drops it, so `embeddington-consume update`'s baseline-import
path re-warms it as part of the restore itself, not on your first query.
The dense lane also drops chunks below a minimum similarity score
(`EMBEDDINGTON_SCORE_THRESHOLD`, default `0.50`) instead of padding weak
matches in just to hit `top_k`/`limit` — so both tools can legitimately
return **fewer** results than requested when nothing clears the bar
(measured: a nonsense-query probe went from 5 padded chunks to 0). See
`RESPONSE_SHAPES.md` for the exact mechanics, the `chunk_text` index states,
and the degradation warning string.

`enrich` now also tells you when it found nothing, or didn't find what you
actually asked about (`v0.8.0`, #47): its response carries a `grounding`
signal — `tier` of `"ok"`, `"weak"`, or `"none"`, with `reasons` — classified
from what the response actually contains after all trimming. Trust that over
a confident-sounding answer: on `"weak"`/`"none"` the tool description tells
Claude to say what wasn't found rather than answer from prior knowledge. See
`RESPONSE_SHAPES.md` for the tier table and reason strings.

## The files in this folder

| File                  | Purpose                                                                                          |
| --------------------- | ------------------------------------------------------------------------------------------------ |
| `server.py`           | The MCP entry point — `FastMCP("embeddington")` and the eight `@mcp.tool` functions. Run this.   |
| `config.py`           | Env-loaded settings, the Qdrant collection allowlist, and the Arango collection/graph names.     |
| `embedding_client.py` | Async client for the `/embed` endpoint; turns a query into a 1024-dim vector.                    |
| `qdrant_client.py`    | Async Qdrant client, scoped to one allowlisted collection per instance.                          |
| `arango_client.py`    | Read-only ArangoDB client; all the KG traversal AQL lives here.                                  |
| `enrich.py`           | The parallel vector + KG fan-out behind the `enrich` tool.                                       |
| `requirements.txt`    | Python dependencies.                                                                             |
| `RESPONSE_SHAPES.md`  | The authoritative contract for every tool's return shape — read it if you're consuming the JSON. |

The Dude abides.
