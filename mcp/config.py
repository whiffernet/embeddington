"""embeddington MCP configuration — env-loaded constants.

All values come from environment variables. server.py loads mcp/.env via
python-dotenv before importing this module (process env wins), so both config
styles work: env vars injected by Claude's JSON config, or a local mcp/.env.
"""

import os
import re

# --- Connectivity ---------------------------------------------------------
# 127.0.0.1, not localhost: the containers listen on that address only. localhost can mean
# ::1 as well, where an SSH tunnel to another server may be the one that answers.
QDRANT_URL = os.environ.get("QDRANT_URL", "http://127.0.0.1:6333")
# Optional API key, for a Qdrant that requires authentication (Qdrant Cloud, or a
# self-hosted instance with `service.api_key` set). Sent as the `api-key` header.
#
# None means send no credential at all, which is the default. This install's own Qdrant
# has a key too, and needs nothing here: when it asks, the server reads the key from
# consumer/.env (`server._local_qdrant_key`). Blank is normalised to None: an empty
# `api-key` header is rejected by an authenticated Qdrant, and a whitespace-only
# string is truthy in Python, so a stray space in a config file would otherwise
# become a puzzling 401 instead of the keyless behaviour the user intended.
QDRANT_API_KEY = (os.environ.get("QDRANT_API_KEY") or "").strip() or None

ARANGO_URL = os.environ.get("ARANGO_URL", "http://127.0.0.1:8529")
ARANGO_DATABASE = os.environ.get("ARANGO_DATABASE", "technology_kg")
ARANGO_USER = os.environ.get("ARANGO_USER", "root")
ARANGO_PASSWORD = os.environ.get("ARANGO_PASSWORD", "")

EMBED_URL = os.environ.get("EMBED_URL", "http://127.0.0.1:8100/embed")

HTTP_TIMEOUT = float(os.environ.get("EMBEDDINGTON_TIMEOUT", "30"))

# --- Fatal startup reachability probes (_isolation_sanity_check) ----------
# Shared by BOTH fatal probes — Qdrant and /embed. They are usually the same
# host, so a restart takes both down together; tuning only one would leave the
# other aborting startup on the first attempt.
#
# Retries only cover transport failures — the host is down, still starting, or
# unreachable. A real rejection (401/404), a wrong embedding dimension, or a
# permanent misconfiguration (a typo'd URL scheme) still fails on the first
# attempt; see RETRYABLE_TRANSPORT_ERRORS in probe.py.
#
# Scope, honestly stated: this rides out a restart measured in seconds (a
# `docker compose restart`, a container that lost its dependency briefly). It
# does NOT cover a host that is down for minutes — no bounded startup retry
# can, and attempting it would hang startup past the MCP client's own
# initialization timeout. A long outage is the reconnect path's problem.
STARTUP_PROBE_RETRIES = int(os.environ.get("EMBEDDINGTON_STARTUP_RETRIES", "3"))
STARTUP_PROBE_RETRY_BACKOFF = float(os.environ.get("EMBEDDINGTON_STARTUP_RETRY_BACKOFF", "2"))
# Per-attempt timeout. Deliberately much shorter than HTTP_TIMEOUT (sized for
# real queries): an unreachable host can burn the FULL timeout per attempt
# before raising, so inheriting 30s would make the worst case 4x30s + backoff.
# A liveness probe that has not answered in a few seconds is not going to.
STARTUP_PROBE_TIMEOUT = float(os.environ.get("EMBEDDINGTON_STARTUP_PROBE_TIMEOUT", "5"))
# Hard ceiling on total time spent retrying, per probe. This is the number that
# actually matters: startup must finish well inside the MCP client's
# initialization timeout, or a clear "Refusing to start" message is replaced by
# an opaque client-side disconnect with no diagnostic at all.
#
# The fatal probes run CONCURRENTLY, so the worst case is roughly this value
# plus one probe timeout — not the sum across probes. Adding a third fatal
# probe must preserve that, or the ceiling silently becomes a floor.
STARTUP_PROBE_DEADLINE = float(os.environ.get("EMBEDDINGTON_STARTUP_DEADLINE", "15"))

# Opt-in limited mode: when the local stack is down at startup (unreachable, or
# the collection not restored yet), start anyway and answer tool calls with a
# plain "stack isn't up" result, re-probing on later calls. Off by default; the
# installer turns it on only for consumer-managed local installs. Production
# deployments keep the fatal startup.
LIMITED_MODE = os.environ.get("EMBEDDINGTON_LIMITED_MODE") == "1"
# Minimum gap between recovery probes in limited mode, clamped to 15-30s so a
# misconfigured value can neither hammer the stack nor leave the user waiting.
LIMITED_REPROBE_SECONDS = min(
    30.0, max(15.0, float(os.environ.get("EMBEDDINGTON_LIMITED_REPROBE_SECONDS", "20")))
)

# --- Hardcoded scope (defense-in-depth) -----------------------------------
# The default configuration uses the consumer's own container root user for
# both Qdrant and Arango. A scoped read-only user is optional hardening an
# operator can configure. The Qdrant collection allowlist below is a static
# layer of protection — a collection absent from it is never reachable.
#
# Map: collection name -> /embed index (encoder routing). The llamaindex
# /embed endpoint routes by index name; passing the index ensures the query
# is embedded by the same encoder used to build the collection. Querying with
# the wrong encoder returns orthogonal garbage.
# The index names happen to equal the collection names today, but they are
# semantically independent encoder-routing tokens — a future maintainer must
# not assume they have to match (they can diverge if /embed routing changes).
ALLOWED_QDRANT_COLLECTIONS = {
    "technology": "technology",  # bge-m3 — ServiceNow MD corpus
}


def _parse_extra_collections(raw):
    """Parse ``EXTRA_QDRANT_COLLECTIONS`` into ``{collection: embed_index}``.

    Deployments that hold corpora beyond the shipped one need to name them
    without a code change, and the default MUST stay empty: ``server.py``
    probes every allowlisted collection at startup and ``SystemExit``s on any
    it cannot read, so a collection hardcoded here would hard-fail every
    install that does not happen to have it.

    Format: ``name:embed_index`` pairs, comma-separated. Whitespace around any
    element is ignored.

        EXTRA_QDRANT_COLLECTIONS=technology_v2:technology

    Args:
        raw: The raw environment value, possibly empty or None.

    Returns:
        Mapping of collection name to embed-index token. Empty when unset.

    Raises:
        ValueError: On a malformed entry. A typo must not silently drop a
            collection -- the failure would surface much later as an
            unexplained empty search.
    """
    pairs = {}
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        name, sep, index = chunk.partition(":")
        name, index = name.strip(), index.strip()
        if not sep or not name or not index:
            raise ValueError(f"EXTRA_QDRANT_COLLECTIONS entry {chunk!r} is not 'name:embed_index'")
        pairs[name] = index
    return pairs


ALLOWED_QDRANT_COLLECTIONS.update(
    _parse_extra_collections(os.environ.get("EXTRA_QDRANT_COLLECTIONS"))
)

DEFAULT_QDRANT_COLLECTION = os.environ.get("DEFAULT_QDRANT_COLLECTION", "technology")
if DEFAULT_QDRANT_COLLECTION not in ALLOWED_QDRANT_COLLECTIONS:
    raise ValueError(
        f"DEFAULT_QDRANT_COLLECTION={DEFAULT_QDRANT_COLLECTION!r} is not in "
        f"ALLOWED_QDRANT_COLLECTIONS {sorted(ALLOWED_QDRANT_COLLECTIONS)}"
    )
DEFAULT_EMBED_INDEX = ALLOWED_QDRANT_COLLECTIONS[DEFAULT_QDRANT_COLLECTION]
# Note: no FORBIDDEN_QDRANT_COLLECTIONS in v1 — Qdrant has no credential isolation
# yet (see spec §5). Code-level scoping in tool implementations is the only guard.

# --- KG schema (Track 2 cutover switch, spec §9.2) --------------------------
# The single knob that selects which Arango entities/relationships collections,
# named graph and search view every reader (ArangoKGClient) queries. v2 is the
# schema in production today; v3 adds a per-edge `provenance` array and
# derived `origins` list (spec §2) on the SAME underlying KG data — this knob
# never migrates or mutates anything, it only changes which existing
# collections a read-only server points its queries at.
KG_SCHEMA = os.environ.get("EMBEDDINGTON_KG_SCHEMA", "v2")

_KG_SCHEMAS: dict[str, dict[str, str]] = {
    "v2": {
        "entities": "entities_v2",
        "relationships": "relationships_v2",
        "graph": "servicenow_graph_v2",
        "search_view": "entities_v2_search",
    },
    "v3": {
        "entities": "entities_v3",
        "relationships": "relationships_v3",
        "graph": "servicenow_graph_v3",
        "search_view": "entities_v3_search",
    },
}

if KG_SCHEMA not in _KG_SCHEMAS:
    raise ValueError(
        f"EMBEDDINGTON_KG_SCHEMA={KG_SCHEMA!r} is not one of {sorted(_KG_SCHEMAS)} "
        "-- set EMBEDDINGTON_KG_SCHEMA to a supported schema name"
    )


# --- Store switch (#149 Neo4j side-by-side evaluation) ----------------------
# Selects which backend serves the vector search (and, from the KG client
# onward, the graph reads). `arango_qdrant` is the shipped default and every
# install runs on it; `neo4j` points the same tool code at a Neo4j database
# holding identical data. Like KG_SCHEMA it is read once, at import time.
STORE = os.environ.get("EMBEDDINGTON_STORE", "arango_qdrant")
_STORES = ("arango_qdrant", "neo4j")
if STORE not in _STORES:
    raise ValueError(
        f"EMBEDDINGTON_STORE={STORE!r} is not one of {sorted(_STORES)} "
        "-- set EMBEDDINGTON_STORE to a supported store name"
    )

# Neo4j connection, used only when STORE == "neo4j".
NEO4J_URI = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.environ.get("NEO4J_PASSWORD", "")
NEO4J_DATABASE = os.environ.get("NEO4J_DATABASE", "neo4j")


def kg_collections() -> dict[str, str]:
    """Return the Arango collection/graph/view names for the active KG schema.

    The active schema is fixed at import time by `KG_SCHEMA` (env
    `EMBEDDINGTON_KG_SCHEMA`, default "v2") and never re-read afterward.
    `ArangoKGClient` calls this once, at construction, rather than hardcoding
    a collection name in a query template — so switching schemas is a single
    environment variable, not a code change (`tests/test_no_collection_literals.py`
    guards against a literal creeping back into reader code).

    Returns:
        Dict with keys ``entities``, ``relationships``, ``graph`` and
        ``search_view``.
    """
    return dict(_KG_SCHEMAS[KG_SCHEMA])


# --- Response budgeting -----------------------------------------------------
# Response ceiling for enrich, in ESTIMATED tokens (chars/3, pessimistic).
# Server-side config on purpose: the token cap is the CLIENT's property and
# LLM callers must not be able to opt out of the guard (spec §4.1).
MAX_RESPONSE_TOKENS = int(os.environ.get("EMBEDDINGTON_MAX_RESPONSE_TOKENS", "12000"))

# Fraction of each concept's edge slots reserved for the predicate-diversity
# quota during relevance-injected selection (spec §5 PR 3). enrich.py stays
# config-free (like max_response_tokens) — this is wired at the server.py
# call site, not imported by enrich.py itself.
DIVERSITY_QUOTA_FRACTION = float(os.environ.get("EMBEDDINGTON_DIVERSITY_QUOTA", "0.40"))

# Minimum dense-lane similarity score a vector chunk must clear to survive
# (spec §5 PR 4, issue #38). 0.0 disables the filter. 0.50 is the measured
# shipped default (Task 6 battery sweep, live Qdrant): nonsense probes top
# out ~0.45, the weakest legitimate battery query bottoms at ~0.56 — 0.50
# splits with margin on both sides (live-verified: nonsense returns 0 chunks
# at 0.50 vs 5 padded-in at 0.0; all legitimate queries unaffected). Like the
# knobs above, this is wired at the server.py call site; enrich.py stays
# config-free.
SCORE_THRESHOLD = float(os.environ.get("EMBEDDINGTON_SCORE_THRESHOLD", "0.50"))


# --- Release scoping (issue #154) -----------------------------------------
# Override for "which release does release=None mean". Declared, never guessed.
# A release name pins it; the literal "all" makes release=None span every release
# (a maintainer's multi-release instance keeps its cross-release default this way).
# Unset means: use the producer-declared current release the consumer saved at
# update time, else the sole release present, else fail loudly when several exist.
DEFAULT_RELEASE = (os.environ.get("EMBEDDINGTON_DEFAULT_RELEASE") or "").strip() or None


def _default_state_dir(environ=os.environ, home=None):
    """Return the consumer's machine-global state directory.

    Mirrors the consumer's state-dir ladder (EMBEDDINGTON_HOME, then
    XDG_DATA_HOME/embeddington, then ~/.local/share/embeddington); the packages share no
    runtime, hence the duplication.
    """
    from pathlib import Path

    if environ.get("EMBEDDINGTON_HOME"):
        return Path(environ["EMBEDDINGTON_HOME"])
    if environ.get("XDG_DATA_HOME"):
        return Path(environ["XDG_DATA_HOME"]) / "embeddington"
    return Path(home or Path.home()) / ".local" / "share" / "embeddington"


def _default_current_release_path(environ=os.environ, home=None):
    """Return where the consumer saves the release unfiltered searches default to."""
    from pathlib import Path

    override = environ.get("EMBEDDINGTON_CURRENT_RELEASE_FILE")
    if override:
        return Path(override)
    return _default_state_dir(environ, home) / "current_release"


STATE_DIR = _default_state_dir()
CURRENT_RELEASE_FILE = _default_current_release_path()
#: The release index's current (newest) release, one line, written beside current_release
#: when the install holds releases. Read on every call, like CURRENT_RELEASE_FILE.
NEWEST_RELEASE_FILE = STATE_DIR / "newest_release"
#: Every offered release in index order, each with whether this install holds it.
OFFERED_RELEASES_FILE = STATE_DIR / "releases" / "offered.json"
#: The date ("YYYY-MM-DD") the single-release feed stops updating, as its last manifest said.
LEGACY_RETIRES_ON_FILE = STATE_DIR / "legacy_retires_on"
#: The day reported when that manifest named none. The same value as the consumer's
#: ``updater.LEGACY_FEED_RETIRES_ON`` (the packages share no runtime).
LEGACY_FEED_RETIRES_ON = "2027-03-10"


def _parse_release_collections(raw):
    """Parse ``EMBEDDINGTON_RELEASE_COLLECTIONS`` (comma-separated names)."""
    return frozenset(x.strip() for x in (raw or "").split(",") if x.strip())


#: Collections that carry a ``release`` payload axis: the default (ServiceNow) collection,
#: whatever it is named (a deployment may serve ``technology_v2``), plus any listed here.
#: Other collections have no release axis and are inert to ``release``.
RELEASE_AXIS_COLLECTIONS = frozenset({DEFAULT_QDRANT_COLLECTION}) | _parse_release_collections(
    os.environ.get("EMBEDDINGTON_RELEASE_COLLECTIONS")
)


LEGACY_RELEASES_ENV_KEY = "EMBEDDINGTON_LEGACY_RELEASES"


def parse_legacy_releases(raw):
    """Parse ``EMBEDDINGTON_LEGACY_RELEASES``; unset means ``zurich``, empty means none.

    Args:
        raw: The raw value, or None when the key is unset.

    Returns:
        The legacy-public release names.

    Raises:
        ValueError: A name is not a plain release name.
    """
    if raw is None:
        return frozenset({"zurich"})
    names = {x.strip() for x in raw.split(",") if x.strip()}
    bad = sorted(n for n in names if not re.fullmatch(r"[A-Za-z0-9._-]+", n))
    if bad:
        raise ValueError(f"EMBEDDINGTON_LEGACY_RELEASES has invalid release names: {bad}")
    return frozenset(names)


#: Releases whose already-public legacy data stays in EVERY release scope. The producer
#: keeps publishing the Zurich PDF-derived graph (provenance ``origin == "pdf-legacy"``)
#: alongside the current release, so a release-scoped graph query must keep it too, or
#: a public install (one docs release) loses that data by default (issue #160).
#: This is the value at import; unless the key came from the process env, server.py
#: re-reads it from mcp/.env when that file changes (the installer rewrites the key on a
#: migrate and its undo while the MCP keeps running).
LEGACY_PUBLIC_RELEASES = parse_legacy_releases(os.environ.get(LEGACY_RELEASES_ENV_KEY))
