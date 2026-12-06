"""embeddington MCP server — direct RAG + KG access for Claude Desktop.

Exposes 7 tools. Arango access is via a scoped read-only user; Qdrant access
is via a code-scoped client (no JWT in v1 — see spec §5). Returns structured
JSON for the caller's LLM (Claude) to synthesize; no external LLM in the loop.

Runs as a stdio subprocess of Claude Desktop. Configuration is loaded from
a `.env` file alongside this script — see .env.example for the shape and
README.md for setup. Pre-existing process env vars (e.g. injected by
claude_desktop_config.json) take precedence and are NOT overridden, so
the same code works for both setups.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import sys
import time
import types
from pathlib import Path
from typing import Annotated, Any, NoReturn, Optional, TypedDict
from urllib.parse import urlparse

from dotenv import dotenv_values, load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from pydantic import Field

# Load .env BEFORE importing config — config reads env vars at module level.
# override=False so values already set in the process env (e.g. by Claude
# Desktop's claude_desktop_config.json) win over the .env file. This means
# the same code supports both deployment patterns.
_ENV_PATH = Path(__file__).resolve().parent / ".env"
if _ENV_PATH.exists():
    load_dotenv(_ENV_PATH, override=False)

# Lowest-precedence password source: the consumer stack's own .env, which already holds
# this credential, 0600, written at install time. Reading it here is what lets the
# installer avoid copying the password into a second file — one secret, one place on
# disk. Precedence stays process env > mcp/.env > this.
_CONSUMER_ENV_PATH = Path(__file__).resolve().parent.parent / "consumer" / ".env"


def _password_from_consumer_env(path):
    """Return ARANGO_ROOT_PASSWORD from a consumer/.env, or None if unreadable/unset.

    Args:
        path: Path to the consumer stack's .env.

    Returns:
        The password, or None. An empty assignment counts as unset.
    """
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("ARANGO_ROOT_PASSWORD="):
            return line.split("=", 1)[1].strip() or None
    return None


def _fallback_arango_password(environ, consumer_env_path):
    """The password to inject, or None when one is already configured.

    An EMPTY ARANGO_PASSWORD counts as unset: `cp .env.example .env` leaves exactly that
    behind, and it must not shadow a usable password sitting one directory away.

    Args:
        environ: the process environment mapping (already merged with mcp/.env).
        consumer_env_path: Path to the consumer stack's .env.

    Returns:
        A password string, or None to leave the environment untouched.
    """
    if environ.get("ARANGO_PASSWORD", "").strip():
        return None
    return _password_from_consumer_env(consumer_env_path)


_FALLBACK_PASSWORD = _fallback_arango_password(os.environ, _CONSUMER_ENV_PATH)
if _FALLBACK_PASSWORD:
    os.environ["ARANGO_PASSWORD"] = _FALLBACK_PASSWORD

# Imports work in two contexts:
#   1. As a package (tests, `python -m server`) — relative imports
#   2. As a direct script (Claude Desktop calling `python3 .../server.py`) — script-style
# We support both for test ergonomics.
try:
    from . import config, probe
    from . import release as release_mod
    from .arango_client import ArangoError, ArangoKGClient
    from .embedding_client import EmbeddingClient
    from .enrich import _vector_side as _hybrid_vector_side
    from .enrich import enrich as _enrich_impl
    from .qdrant_client import QdrantSearchClient
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import config  # type: ignore[no-redef,import-not-found]
    import probe  # type: ignore[no-redef,import-not-found]
    import release as release_mod  # type: ignore[no-redef,import-not-found]
    from arango_client import ArangoError, ArangoKGClient  # type: ignore[no-redef,import-not-found]
    from embedding_client import EmbeddingClient  # type: ignore[no-redef,import-not-found]
    from enrich import (  # type: ignore[no-redef,import-not-found]
        _vector_side as _hybrid_vector_side,
    )
    from enrich import enrich as _enrich_impl  # type: ignore[no-redef,import-not-found]
    from qdrant_client import (  # type: ignore[no-redef,attr-defined,import-not-found]
        QdrantSearchClient,
    )

# --- Logging — stderr only (stdout reserved for MCP stdio) ----------------
logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("mcp.embeddington")

# --- Lazy client init -----------------------------------------------------
_embed_clients: dict[str, EmbeddingClient] = {}
_qdrant_clients: dict[str, QdrantSearchClient] = {}
_arango: ArangoKGClient | None = None

# --- Lexical (chunk_text) index status --------------------------------------
# Set at every server start by _isolation_sanity_check(); "ready" is the only
# state that permits the lexical MatchText lane (spec §5 PR 4, issue #38).
# The chunk_text field and its index are built exclusively by the consumer
# install/update flow (never this server — this server issues zero Qdrant
# writes); a lazy re-probe (_maybe_reprobe, below) notices when that flow
# has since brought the lane to "ready", without a server restart.
_lexical_status: str = "absent"
_LEXICAL_REENSURE_INTERVAL = 60.0
# -inf, not 0.0: time.monotonic()'s reference point is unspecified (often
# system boot, not epoch) — on a host booted <60s ago, 0.0 can be LESS than
# 60s behind the first real `now`, which would make the throttle guard below
# wrongly treat that first call as still-within-window and skip it too.
_lexical_last_reensure: float = float("-inf")
# True while a re-probe is in flight. A read-only status probe is sub-second,
# so overlap is not the correctness concern it was for the old write-based
# self-heal (a multi-minute materialize) — this flag is kept for
# call-coalescing symmetry with that prior shape, so concurrent tool calls
# within the same window share one probe instead of each firing their own.
# It is checked-and-set before the first `await` in _maybe_reprobe, so no
# asyncio.Lock is needed for that atomicity.
_lexical_reensure_in_flight: bool = False

# --- Limited mode (opt-in, issue #164) ---------------------------------------
# "full" is normal operation. "limited" means the server started while the local
# stack was down (unreachable, or the collection not restored yet) and
# LimitedModeGate answers tool calls with a plain explanation until a recovery
# probe passes. Never "limited" unless config.LIMITED_MODE opted in.
_mode: str = "full"
_limited_reasons: list[str] = []
# Per-service view for the status tool. Values: ok, down, not-restored, warn, unknown.
_service_state: dict[str, str] = {"qdrant": "unknown", "embed": "unknown", "arango": "unknown"}
# Monotonic time of the last recovery probe (-inf: none yet) and a single-flight flag,
# both checked-and-set before the first `await` in _try_recover.
_limited_last_probe: float = float("-inf")
_limited_probe_in_flight: bool = False
# This file lives at <repo>/mcp/server.py. Tests repoint it at a tmp layout.
_REPO_ROOT: Path = Path(__file__).resolve().parent.parent


def _get_embed(index: str | None = None) -> EmbeddingClient:
    """Return (or create) the cached EmbeddingClient for an /embed index.

    Args:
        index: The per-collection embed index (e.g. "technology" -> bge-m3).
            Defaults to config.DEFAULT_EMBED_INDEX.

    Returns:
        A cached EmbeddingClient pinned to that index.
    """
    index = index or config.DEFAULT_EMBED_INDEX
    if index not in _embed_clients:
        _embed_clients[index] = EmbeddingClient(
            url=config.EMBED_URL,
            index=index,
            timeout=config.HTTP_TIMEOUT,
        )
    return _embed_clients[index]


def _refuse_missing_neo4j_store(exc: ModuleNotFoundError, module: str) -> NoReturn:
    """Refuse to start, plainly, when the Neo4j store's own module is absent.

    The Neo4j clients (#149) ship only in embeddington's vendored copy of this
    server; the standalone claudeGraph repo does not include them, yet config still
    accepts ``EMBEDDINGTON_STORE=neo4j``. Any other missing module (the ``neo4j``
    driver, say) is re-raised unchanged, so where the store modules exist this
    never fires.

    Args:
        exc: The error from importing ``module``.
        module: The store module that was imported, e.g. ``neo4j_vector_client``.

    Raises:
        SystemExit: ``module`` itself is missing.
        ModuleNotFoundError: ``exc``, unchanged, when something else is missing.
    """
    if exc.name != module:
        raise exc
    msg = (
        f"EMBEDDINGTON_STORE=neo4j, but the Neo4j store modules ({module}.py) are not "
        "included in this repo, so this server cannot serve that store. Set "
        "EMBEDDINGTON_STORE=arango_qdrant (the default), or unset it."
    )
    logger.error(msg)
    raise SystemExit(msg) from exc


def _get_qdrant(collection: str | None = None) -> QdrantSearchClient:
    """Return (or create) the cached QdrantSearchClient for a collection.

    Each client is pinned to one collection at construction and never
    overridden by a caller. Callers MUST validate `collection` against
    config.ALLOWED_QDRANT_COLLECTIONS before passing it here — this getter
    does not validate (see vector_search for the boundary guard).

    Args:
        collection: Qdrant collection name. Defaults to
            config.DEFAULT_QDRANT_COLLECTION.

    Returns:
        A cached client pinned to that collection: a QdrantSearchClient, or a
        Neo4jVectorClient (same interface) when config.STORE is "neo4j".
    """
    collection = collection or config.DEFAULT_QDRANT_COLLECTION
    if collection not in _qdrant_clients and config.STORE == "neo4j":
        # Evaluation store (#149): same interface, same result shape. Imported
        # lazily so the default store never loads the Neo4j driver. The Neo4j clients
        # ship only in embeddington's vendored copy, so mypy cannot resolve them here.
        try:
            from .neo4j_vector_client import Neo4jVectorClient  # type: ignore[import-not-found]
        except ImportError:
            try:
                from neo4j_vector_client import (  # type: ignore[no-redef,import-not-found]
                    Neo4jVectorClient,
                )
            except ModuleNotFoundError as exc:
                _refuse_missing_neo4j_store(exc, "neo4j_vector_client")

        _qdrant_clients[collection] = Neo4jVectorClient(  # type: ignore[assignment]
            uri=config.NEO4J_URI,
            user=config.NEO4J_USER,
            password=config.NEO4J_PASSWORD,
            database=config.NEO4J_DATABASE,
            collection=collection,
            timeout=config.HTTP_TIMEOUT,
        )
    if collection not in _qdrant_clients:
        _qdrant_clients[collection] = QdrantSearchClient(
            url=config.QDRANT_URL,
            collection=collection,
            timeout=config.HTTP_TIMEOUT,
            # None unless QDRANT_API_KEY is set — the keyless local Qdrant the
            # bundled compose file starts needs no credential.
            api_key=config.QDRANT_API_KEY,
        )
    return _qdrant_clients[collection]


def _get_arango() -> ArangoKGClient:
    """Return (or create) the singleton ArangoKGClient.

    Returns:
        The module-level KG client: an ArangoKGClient, or a Neo4jKGClient (same
        interface, raises ArangoError subclasses) when config.STORE is "neo4j".
    """
    global _arango
    if _arango is None and config.STORE == "neo4j":
        # Evaluation store (#149), imported lazily so the default store never
        # loads the Neo4j driver. Vendored-only, like the vector client above.
        try:
            from .neo4j_kg_client import Neo4jKGClient  # type: ignore[import-not-found]
        except ImportError:
            try:
                from neo4j_kg_client import (  # type: ignore[no-redef,import-not-found]
                    Neo4jKGClient,
                )
            except ModuleNotFoundError as exc:
                _refuse_missing_neo4j_store(exc, "neo4j_kg_client")

        _arango = Neo4jKGClient(  # type: ignore[assignment]
            uri=config.NEO4J_URI,
            user=config.NEO4J_USER,
            password=config.NEO4J_PASSWORD,
            database=config.NEO4J_DATABASE,
            timeout=config.HTTP_TIMEOUT,
        )
    if _arango is None:
        _arango = ArangoKGClient(
            url=config.ARANGO_URL,
            database=config.ARANGO_DATABASE,
            username=config.ARANGO_USER,
            password=config.ARANGO_PASSWORD,
            timeout=config.HTTP_TIMEOUT,
        )
    return _arango


# --- Predicate cache --------------------------------------------------------
_schema_predicates: set[str] | None = None


def _get_known_predicates() -> set[str] | None:
    """Cached UPPER-cased predicate list from kg_schema; None = unavailable.

    Populated lazily on first use and cached for the process lifetime — the
    KG schema doesn't change within a running server. On Arango failure the
    cache is left unset (not poisoned with an empty set) so a transient
    outage doesn't permanently disable predicate validation; the caller
    treats None as "skip validation" rather than "no predicates exist".

    Returns:
        Set of upper-cased predicate strings, or None if the schema could
        not be fetched.
    """
    global _schema_predicates
    if _schema_predicates is None:
        try:
            _schema_predicates = {
                str(p).upper() for p in _get_arango().schema().get("predicates", [])
            }
        except ArangoError:
            return None
    return _schema_predicates


# --- Startup sanity check -------------------------------------------------


class _ProbeKwargs(TypedDict):
    """Shared kwargs for the fatal Qdrant/embed startup probes.

    A plain `dict` literal mixing `config.STARTUP_PROBE_RETRIES` (int) with
    the three float knobs infers as `dict[str, float]` under mypy, which
    then rejects `**`-unpacking it into `probe_collection`/`probe`'s
    `retries: int` parameter (a `float` is not assignable to `int`). A
    TypedDict keeps `retries` typed as `int` on its own, checked field-by-
    field against the callee's actual parameter types on `**` unpack.
    """

    retries: int
    backoff: float
    timeout: float
    deadline: float


def _probed_collections(*, warn: bool) -> list[str]:
    """The Qdrant collections the startup/recovery probes must cover.

    Args:
        warn: Log the Neo4j "allowlisted but not served" warning (startup only,
            so recovery attempts do not repeat it).

    Returns:
        Collection names to probe: the whole allowlist, or just the default one
        under the Neo4j store (one database holds exactly one collection).
    """
    collections = sorted(config.ALLOWED_QDRANT_COLLECTIONS)
    if config.STORE == "neo4j":
        # One Neo4j database holds exactly the one collection its loader stamped,
        # and the Neo4j client fails closed on any other name. Probe only the
        # default; the rest of the allowlist is not served by this store.
        unserved = [c for c in collections if c != config.DEFAULT_QDRANT_COLLECTION]
        if unserved and warn:
            logger.warning(
                "EMBEDDINGTON_STORE=neo4j: collections %s are allowlisted but not served "
                "(the database holds only %r); queries for them fail closed",
                unserved,
                config.DEFAULT_QDRANT_COLLECTION,
            )
        collections = [config.DEFAULT_QDRANT_COLLECTION]
    return collections


async def _run_stack_probes(
    probe_kwargs: _ProbeKwargs, *, warn: bool
) -> tuple[list[str], list[tuple[bool, str]], tuple[bool, str]]:
    """Run the vector-store and embed probes concurrently.

    Shared by startup (retrying) and limited-mode recovery (single-shot) so both
    classify exactly the same checks.

    Returns:
        ``(collections, per-collection (ok, detail), embed (ok, detail))``.
    """
    qdrant = _get_qdrant()
    collections = _probed_collections(warn=warn)
    qdrant_results, embed_result = await asyncio.gather(
        asyncio.gather(*(qdrant.probe_collection(c, **probe_kwargs) for c in collections)),
        _get_embed().probe(**probe_kwargs),
    )
    return collections, list(qdrant_results), embed_result


def _probe_arango_state() -> str:
    """Run the warn-only Arango read probe; ``ok`` or ``warn``, never raises."""
    try:
        _get_arango().probe_read()
        logger.info(
            "Arango probe passed (db=%s user=%s)", config.ARANGO_DATABASE, config.ARANGO_USER
        )
        return "ok"
    except Exception as exc:  # noqa: BLE001 — probe must never block startup
        logger.warning(
            "Arango probe FAILED (db=%s user=%s): %s — KG tools will return empty "
            "results until fixed (check ARANGO_DATABASE / ARANGO_USER grants)",
            config.ARANGO_DATABASE,
            config.ARANGO_USER,
            exc,
        )
        return "warn"


def _enter_limited_mode(
    reasons: list[str], qdrant_details: list[tuple[str, str]], embed_ok: bool
) -> None:
    """Switch to limited mode and record why, per service.

    Args:
        reasons: The operator-facing failure lines (same text the fatal refusal uses).
        qdrant_details: ``(collection, probe detail)`` for each failed collection.
        embed_ok: Whether the embed probe passed.
    """
    global _mode, _limited_reasons
    if not qdrant_details:
        qdrant_state = "ok"
    elif any(probe.is_unreachable(d) for _, d in qdrant_details):
        qdrant_state = "down"
    else:
        qdrant_state = "not-restored"
    _mode = "limited"
    _limited_reasons = list(reasons)
    _service_state.update(qdrant=qdrant_state, embed="ok" if embed_ok else "down", arango="unknown")
    logger.warning(
        "Starting in LIMITED mode (EMBEDDINGTON_LIMITED_MODE=1): %s. Tool calls will "
        "explain this and re-check at most every %.0fs.",
        "; ".join(reasons),
        config.LIMITED_REPROBE_SECONDS,
    )


async def _try_recover() -> bool:
    """Leave limited mode if the stack now answers, probing at most once per window.

    Single-flight: the caller that wins the flag awaits one single-shot probe of the
    same checks startup runs (the per-request timeout is the existing
    ``STARTUP_PROBE_TIMEOUT``); callers arriving meanwhile, or inside the throttle
    window, return False at once and so get the limited result.

    Returns:
        True when the server is (now) in full mode and the call can be served.
    """
    global _mode, _limited_reasons, _limited_last_probe, _limited_probe_in_flight
    if _mode != "limited":
        return True
    if _limited_probe_in_flight:
        return False
    now = time.monotonic()
    if now - _limited_last_probe < config.LIMITED_REPROBE_SECONDS:
        return False
    _limited_last_probe = now
    _limited_probe_in_flight = True
    try:
        # retries=0 makes the deadline moot; the per-request timeout is the bound.
        kwargs: _ProbeKwargs = {
            "retries": 0,
            "backoff": 0.0,
            "timeout": config.STARTUP_PROBE_TIMEOUT,
            "deadline": config.STARTUP_PROBE_TIMEOUT,
        }
        try:
            collections, qdrant_results, (embed_ok, embed_detail) = await _run_stack_probes(
                kwargs, warn=False
            )
        except Exception as exc:  # noqa: BLE001 — a failed re-probe must not fail the call
            logger.warning("limited-mode re-probe errored: %s", exc)
            return False
        failed = [(c, d) for c, (ok, d) in zip(collections, qdrant_results) if not ok]
        if failed or not embed_ok:
            reasons = [f"Qdrant collection '{c}' is not readable — {d}" for c, d in failed]
            if not embed_ok:
                reasons.append(f"Embedding endpoint is not usable — {embed_detail}")
            _enter_limited_mode(reasons, failed, embed_ok)
            return False
        # No await from here on: mode, reasons and per-service state flip together.
        # Arango stays as startup left it ("unknown" after a limited start): its probe
        # can take the full HTTP timeout and does not decide whether the call is served.
        _service_state.update(qdrant="ok", embed="ok")
        _limited_reasons = []
        _mode = "full"
        logger.info("Stack answered; leaving limited mode")
        return True
    finally:
        _limited_probe_in_flight = False


def _unreachable_fix() -> str:
    """The fix line for a stack that is not installer-managed: name what to check.

    Returns:
        ``check that <url> [and <url>] is reachable`` for each service not known ok.
    """
    urls = []
    if _service_state.get("qdrant") != "ok":
        urls.append(config.NEO4J_URI if config.STORE == "neo4j" else config.QDRANT_URL)
    if _service_state.get("embed") != "ok":
        urls.append(config.EMBED_URL)
    return f"check that {' and '.join(urls) or 'the stack'} is reachable"


def _limited_message() -> str:
    """The plain-language result a gated tool call gets while the stack is down."""
    reasons = "; ".join(_limited_reasons) or "the stack has not answered"
    if _consumer_managed():
        fix = "run `embeddington start` in a terminal, then ask again"
    else:
        fix = _unreachable_fix()
    return (
        f"embeddington's local stack isn't answering yet, so this tool can't run. "
        f"{reasons}. Fix: {fix}. For details, call embeddington_status."
    )


def _import_from_repo(module: str) -> types.ModuleType | None:
    """Import a module from the repo root (``installer``, ``consumer``), or None.

    The repo root is APPENDED to ``sys.path`` (once): this repo has a top-level
    ``mcp/`` directory that would shadow the ``mcp`` SDK fastmcp imports if the
    root were ever searched first. The standalone ``.mcp-venv`` does not install
    the repo package, so the server cannot rely on a normal import.

    Args:
        module: Dotted module name, e.g. ``installer.update_record``.

    Returns:
        The module, or None on any failure (an absent package is not an error).
    """
    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:
        sys.path.append(root)
    try:
        return importlib.import_module(module)
    except Exception:  # noqa: BLE001 — optional helper; absence is a normal state
        return None


_STORE_LOCATION_KEYS = ("QDRANT_URL", "ARANGO_URL", "EMBED_URL")


def _consumer_managed() -> bool:
    """True when the installer owns this clone: it may say ``embeddington start``.

    All three must hold: ``consumer/.env`` exists; the installer's breadcrumb points
    at this repo root; and ``mcp/.env``, if present, sets none of the store-location
    overrides (``QDRANT_URL`` / ``ARANGO_URL`` / ``EMBED_URL``) — those mark a
    hand-pointed, e.g. production, deployment. The installer itself writes other
    keys into ``mcp/.env``, so its mere existence proves nothing. Never raises.
    """
    try:
        if not (_REPO_ROOT / "consumer" / ".env").is_file():
            return False
        record = _import_from_repo("installer.install_record")
        if record is None:
            return False
        recorded = record.pointer_path().read_text().strip()
        if not recorded or Path(recorded).resolve() != _REPO_ROOT.resolve():
            return False
        mcp_env = _REPO_ROOT / "mcp" / ".env"
        if mcp_env.exists():
            values = dotenv_values(mcp_env)
            if any(values.get(k) for k in _STORE_LOCATION_KEYS):
                return False
        return True
    except Exception:  # noqa: BLE001 — a fix-text hint must never break a tool call
        return False


async def _isolation_sanity_check() -> None:
    """Verify the MCP's runtime configuration is safe to expose tools.

    Checks before exposing tools:
      - FATAL: the configured Qdrant URL can serve all allowlisted Qdrant
        collections, AND the /embed endpoint answers with correctly-sized
        vectors. Both go through `probe.probe_with_retry` (retrying only
        genuine transport failures) and, on failure, land in the `leaks`
        list below and raise `SystemExit` — booting without either would
        only defer the same failure to each individual query.

    With ``config.LIMITED_MODE`` (opt-in) the unreachable / collection-not-restored
    failures do not raise: the server starts in limited mode instead (see
    `LimitedModeGate`). Any other failure still raises.

    No Qdrant deny check in v1: there's no credential enforcement at the
    Qdrant layer (see spec §5). The future JWT-enabled version adds that.

    Also probes the lexical (chunk_text) index status and records it in the
    module-level `_lexical_status` (spec §5 PR 4, issue #38). This is a
    read-only probe — the index itself is built by the consumer
    install/update flow, never by this server. A failed probe is logged and
    leaves the status "unavailable" — it must never block startup, since the
    lexical lane is an enhancement, not a dependency of the dense lane.

    Also runs one warn-only probe so a misconfigured BYO-prod store fails
    LOUD instead of booting clean and silently returning empty/degraded
    results: an Arango probe (one cheap allowlisted read — catches a wrong
    ARANGO_DATABASE or a missing grant). Unlike the Qdrant/embed probes
    above, this one never raises out of this function; it only logs.
    """
    global _lexical_status

    qdrant = _get_qdrant()

    leaks: list[str] = []

    probe_kwargs: _ProbeKwargs = {
        "retries": config.STARTUP_PROBE_RETRIES,
        "backoff": config.STARTUP_PROBE_RETRY_BACKOFF,
        "timeout": config.STARTUP_PROBE_TIMEOUT,
        "deadline": config.STARTUP_PROBE_DEADLINE,
    }

    # Run the fatal probes CONCURRENTLY. They are independent, and on the usual
    # single-host deployment a restart takes them down together — running them
    # in sequence would make the worst case the SUM of their deadlines, which
    # is what pushes startup past the MCP client's own init timeout.
    collections, qdrant_results, embed_result = await _run_stack_probes(probe_kwargs, warn=True)

    # Raw probe details, kept next to the operator-facing lines so limited mode can
    # classify them. qdrant_details is [(collection, detail)] for the failed ones.
    qdrant_details: list[tuple[str, str]] = []
    for collection, (ok, detail) in zip(collections, qdrant_results):
        if not ok:
            # Carry the probe's own diagnosis into the fatal message. The
            # generic "check QDRANT_URL and that the collection exists" this
            # replaces sent an operator hunting a config bug during what was
            # actually a host outage.
            qdrant_details.append((collection, detail))
            leaks.append(f"Qdrant collection '{collection}' is not readable — {detail}")

    # Every vector query embeds its input first, so an unreachable or misrouted
    # embedder leaves the server as useless as an unreachable Qdrant — and used
    # to boot clean, failing only later on each individual query.
    embed_ok, embed_detail = embed_result
    if not embed_ok:
        leaks.append(f"Embedding endpoint is not usable — {embed_detail}")

    if leaks:
        # Opt-in limited mode: only failures that can fix themselves qualify
        # (host unreachable, collection not restored yet). Anything else — a
        # rejected credential, a typo'd URL, a wrong embedding size — is a
        # misconfiguration the user must fix, so it stays fatal. An embed 404 is a
        # misrouted endpoint, not a restore in progress, so only Qdrant's counts.
        recoverable = all(probe.is_recoverable(d) for _, d in qdrant_details) and (
            embed_ok or probe.is_unreachable(embed_detail)
        )
        if config.LIMITED_MODE and recoverable:
            _enter_limited_mode(leaks, qdrant_details, embed_ok)
            return
        msg = "Refusing to start:\n  " + "\n  ".join(leaks)
        logger.error(msg)
        raise SystemExit(msg)

    logger.info(
        "Sanity check passed: Qdrant collections %s reachable, embed endpoint usable",
        collections,
    )

    try:
        _lexical_status = await qdrant.chunk_text_status()
        logger.info("Lexical (chunk_text) index status: %s", _lexical_status)
        if _lexical_status != "ready":
            logger.warning(
                "lexical lane degraded (chunk_text %s) — the index is built by the "
                "install/update flow, never by this server; dense search is unaffected",
                _lexical_status,
            )
    except Exception as exc:  # noqa: BLE001 — status probe must never block startup
        logger.warning("chunk_text status probe failed at startup: %s", exc)
        _lexical_status = "unavailable"

    _service_state.update(qdrant="ok", embed="ok", arango=_probe_arango_state())

    logger.info("Embed probe passed")


# Staleness notice: set on first use, delivered once, then never again for this process.
# "unchecked" means not yet looked up; None means nothing to say.
_stale_notice: Any = "unchecked"


def _startup_staleness_notice() -> Optional[str]:
    """One line when this install has stopped updating, or None.

    Every way the nightly trigger fails is silent, and the person it fails for is by
    definition not running the installer — they are here, querying. This is the only
    surface that reaches them. It is deliberately narrow: only past the loud threshold,
    only on `enrich`, and only once per server process. A query response is not a
    notification bus.

    Reads the installer's own record, and only for the clone the installer manages: any
    other deployment (production, a hand-pointed server) would otherwise be told to re-run
    an installer it never had, about a record that belongs to some other clone. If the
    package isn't importable (a hand-assembled deployment), there is nothing to say.
    """
    if not _consumer_managed():
        return None
    # The installer package ships alongside mcp/ in embeddington; claudeGraph is a
    # standalone repo with no such package, and .mcp-venv does not install it.
    update_record = _import_from_repo("installer.update_record")
    if update_record is None:
        return None
    try:
        tier, days = update_record.staleness(update_record.read_record())
    except Exception:  # noqa: BLE001 — an advisory line must never break a query
        return None
    if tier != "very-stale":
        return None
    return (
        f"this embeddington install last updated {days} days ago — its automatic updates "
        "are not running; re-run the installer to catch up"
    )


def _consume_stale_notice() -> Optional[str]:
    """The staleness line, at most once per server process."""
    global _stale_notice
    if _stale_notice == "unchecked":
        _stale_notice = _startup_staleness_notice()
    notice = _stale_notice
    _stale_notice = None
    return notice


async def _maybe_reprobe() -> None:
    """Refresh the lexical status READ-ONLY, at most once per 60s.

    The install/update flow (never this server) builds the index; a server that
    started degraded must notice — without a restart — once the flow builds it.
    Replaces the retired write-path self-heal: probes ``chunk_text_status`` and
    mutates nothing.
    """
    global _lexical_status, _lexical_last_reensure, _lexical_reensure_in_flight
    if _lexical_reensure_in_flight:
        return
    now = time.monotonic()
    if now - _lexical_last_reensure < _LEXICAL_REENSURE_INTERVAL:
        return
    _lexical_last_reensure = now
    _lexical_reensure_in_flight = True
    try:
        _lexical_status = await _get_qdrant().chunk_text_status()
    except Exception as exc:  # noqa: BLE001 — a failed probe must not fail the tool call
        logger.warning("lexical status re-probe failed: %s", exc)
    finally:
        _lexical_reensure_in_flight = False


# --- MCP server + tools ---------------------------------------------------


class LimitedModeGate(Middleware):
    """Answer tool calls with a plain "stack isn't up" result while in limited mode.

    The tool list is never changed; every call except ``embeddington_status`` first
    tries a throttled, single-flight recovery and is served if the stack is back.
    """

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        """Serve the call, or raise a ToolError explaining that the stack is down.

        Args:
            context: The middleware context; ``context.message.name`` is the tool.
            call_next: Continues the chain to the real tool.

        Returns:
            The tool's result.

        Raises:
            ToolError: Limited mode is active and recovery did not succeed.
        """
        if _mode == "limited" and context.message.name != "embeddington_status":
            if not await _try_recover():
                raise ToolError(_limited_message())
        return await call_next(context)


class ClientRecorder(Middleware):
    """Record which MCP client connected (best effort), for ``embeddington status``.

    The only write the server makes: a small local file under the state dir, and only
    for the clone the installer manages (`_consumer_managed`); any other deployment
    writes nothing. It runs after the handshake has been answered and swallows every
    failure.
    """

    async def on_initialize(self, context: MiddlewareContext, call_next):
        """Finish the handshake, then note the client's name and version.

        Args:
            context: The middleware context; ``context.message.params.client_info``
                carries the client's self-reported name and version.
            call_next: Continues the chain.

        Returns:
            Whatever the rest of the chain returned, unchanged.
        """
        result = await call_next(context)
        try:
            if not _consumer_managed():
                return result
            params = context.message.params
            # MCP SDK v2 renamed clientInfo to client_info; accept either spelling.
            info = getattr(params, "client_info", None) or getattr(params, "clientInfo", None)
            if info is None:
                return result
            clients = _import_from_repo("installer.mcp_clients")
            if clients is not None:
                clients.record_client(info.name, getattr(info, "version", None))
        except Exception as exc:  # noqa: BLE001 — recording must never break a handshake
            logger.debug("client record skipped: %s", exc)
        return result


mcp = FastMCP("embeddington")
mcp.add_middleware(LimitedModeGate())
mcp.add_middleware(ClientRecorder())


# Release scoping (issue #154) ------------------------------------------------
_RELEASE_PRESENT_TTL = 60.0
_release_present_cache: dict[str, tuple[float, list[str]]] = {}


def _declared_current_release() -> Optional[str]:
    """Read the producer-declared current release the consumer saved at update time."""
    try:
        text = config.CURRENT_RELEASE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


async def _releases_present(collection: str) -> list[str]:
    """Distinct release names in ``collection`` (cached briefly; the set is data)."""
    now = time.monotonic()
    hit = _release_present_cache.get(collection)
    if hit and now - hit[0] < _RELEASE_PRESENT_TTL:
        return hit[1]
    names = await _get_qdrant(collection).release_names()
    _release_present_cache[collection] = (now, names)
    return names


async def _resolve_release(
    release: Optional[str], collection: Optional[str] = None
) -> tuple[Optional[release_mod.ReleaseScope], Optional[str]]:
    """Resolve a tool call's release scope.

    Args:
        release: The caller's ``release`` argument.
        collection: The collection the call targets; a non-release-axis collection
            is inert.

    Returns:
        ``(scope, error)``. ``scope`` is None when the collection has no release
        axis. ``error`` is a message when no current release can be determined (the
        call must fail loudly rather than pick one).
    """
    collection = collection or config.DEFAULT_QDRANT_COLLECTION
    if collection not in config.RELEASE_AXIS_COLLECTIONS:
        return None, None
    if not hasattr(_get_qdrant(collection), "release_names"):
        return None, None  # a store backend without a release axis (neo4j): inert
    declared = _declared_current_release()
    need_present = release is not None or not (config.DEFAULT_RELEASE or declared)
    present: Optional[list[str]] = None
    if need_present:
        try:
            present = await _releases_present(collection)
        except Exception as exc:  # noqa: BLE001 - discovery failure must not guess a release
            if release is None and not (config.DEFAULT_RELEASE or declared):
                return None, f"cannot determine the current release: {exc}"
            present = None
    try:
        scope = release_mod.resolve_scope(
            release, env_default=config.DEFAULT_RELEASE, declared=declared, present=present
        )
    except release_mod.ReleaseUndeclared as exc:
        return None, str(exc)
    return scope, None


def _release_error_envelope(message: str) -> dict[str, Any]:
    """The loud enrich failure for an undeclared current release (never a guess)."""
    return {
        "vector_chunks": [],
        "kg_matches": [],
        "errors": {"release": message},
        "budget": {},
        "warnings": [],
        "grounding": {"tier": "none", "reasons": [message]},
    }


@mcp.tool
async def enrich(
    query: Annotated[str, Field(description="The user's natural-language question.")],
    entity_hints: Annotated[
        Optional[list[str]],
        Field(
            description="Entity names you (Claude) extracted from the query — e.g. "
            "['Workflow Studio', 'Process Automation Designer']. "
            "Pass these whenever possible; falls back to regex if None."
        ),
    ] = None,
    top_k: Annotated[
        int, Field(ge=1, le=50, description="Max vector chunks to return (may return fewer).")
    ] = 5,
    edge_budget: Annotated[
        int,
        Field(
            ge=1,
            le=200,
            description="TOTAL KG edges across the whole response, allocated "
            "across matched concepts. Truncation is explicit — see each "
            "match's truncation object and suggest hint. Relevance-aware "
            "selection makes a larger budget productive up to ~60 (measured "
            "gold-recall 0.186->0.281 as edge_budget went 20->60); past that "
            "point the response ceiling increasingly trims the larger "
            "allocation, REDUCING relevance (0.281->0.225 by edge_budget=120). "
            "The default of 60 already sits at that peak, so raising it adds "
            "latency without adding relevant edges — prefer lowering top_k "
            "for stronger KG grounding instead.",
        ),
    ] = 60,
    predicates: Annotated[
        Optional[list[str]],
        Field(
            description="Relationship predicate filter (case-insensitive). "
            "Leave null unless you have already called kg_schema — guessed "
            "names are validated and flagged in warnings."
        ),
    ] = None,
    coverage_only: Annotated[
        bool,
        Field(
            description="Exclude a KG edge whose provenance is entirely the "
            "pre-v3 PDF-corpus backfill ('pdf-legacy'), never an edge with no "
            "provenance at all. Defaults True because the vector half already "
            "covers that corpus — set False to see PDF-only-attested edges too."
        ),
    ] = True,
    release: Annotated[
        Optional[str],
        Field(
            description="Docs release to scope to (e.g. 'australia'). Omit for the "
            "CURRENT release; 'all' spans every release. An unknown release returns "
            "no results plus a warning listing the releases present. Cite the "
            "returned release for version-sensitive claims. Graph data from the "
            "Zurich PDF corpus is public in every release and always included."
        ),
    ] = None,
) -> dict[str, Any]:
    """Default starting tool: budgeted parallel vector search + KG concept match.

    Always uses the default `technology` collection for its vector half and
    the shared ServiceNow KG for its entity half.

    Returns structured JSON ({vector_chunks, kg_matches, errors, budget,
    warnings, grounding}) — no synthesis. Claude does all reasoning over the
    returned data.

    `grounding` labels what the response actually contains, classified after
    all trimming: `tier` is "ok" (retrieval landed and, when the query named
    an identifier, that identifier appears in the returned content), "weak"
    (something came back but is thin — e.g. the asked-for identifier is
    missing from every chunk and edge quote), or "none" (nothing came back
    at all); `reasons` explains why whenever `tier` is not "ok". On
    grounding.tier "none" or "weak", say what was not found rather than
    answering from prior knowledge — never present an identifier that is
    not in the returned content.

    Grounding: each `kg_matches[].variants[0]` carries `source_documents` +
    `releases` (+ `degree`); each `kg_matches[].edges[]` carries
    `source_quote` (verbatim, citable), `confidence`, `extraction_type`, and
    `releases`. Cite the `source_quote` for any relationship you use, treat
    inferred/low-confidence edges as tentative, and scope version-sensitive
    claims to `releases`.

    Responses are budget-bounded: kg_matches groups entity variants into
    concepts (variants[0] = best-ranked); each match's `truncation` reports
    {truncated, available, returned}; when truncated, `suggest` gives the
    kg_neighbors/kg_path drill-down. A server-side token ceiling keeps the
    response within the client cap (or flags it loudly in `warnings` in the
    rare case per-concept floors force a small overflow). Relevance-aware
    selection (PR 3) makes a larger edge_budget productive up to ~60
    (measured: mean gold-recall@budget 0.186 -> 0.268 -> 0.281 as
    edge_budget went 20 -> 40 -> 60 at top_k=5) — the default. Past ~60 it
    REDUCES relevance under the response ceiling (0.281 -> 0.248 -> 0.225 at
    80 / 120) rather than merely plateauing: a larger allocation increasingly
    competes with itself for the same token space (see
    mcp/tests/gold/PR6-EVIDENCE.md). For stronger KG grounding prefer
    LOWERING top_k rather than raising edge_budget past the default.

    The vector half (`vector_chunks`) is hybrid: a dense lane is filtered by
    the server-configured score threshold and, when the lexical chunk_text
    index is ready, fused via reciprocal-rank fusion with a lexical
    MatchText lane per identifier-like token found in the query. Weak
    matches are dropped rather than padded back in, so `vector_chunks` MAY
    number fewer than `top_k`.

    Args:
        query: The user's natural-language question.
        entity_hints: Entity names pre-extracted by Claude from the query.
        top_k: Maximum number of vector chunks to return (1-50); the actual
            count may be lower once the score threshold and dedup are
            applied.
        edge_budget: Total KG edge slots to split across matched concepts
            (1-200, default 60).
        predicates: Optional relationship predicate filter. Unknown
            predicates (per kg_schema) are flagged in warnings, not rejected.
        coverage_only: Exclude pdf-legacy-only KG edges (default True). No
            effect on a v2-shaped graph, which has no provenance to exclude.

        release: Docs release to scope to. None (default) means the CURRENT release —
            the one the producer declared (saved at update time), the
            EMBEDDINGTON_DEFAULT_RELEASE override, or the only release present. "all"
            spans every release. An unknown release returns an empty result plus a
            warning listing the releases present. When several releases are present and
            none is declared, a default call returns an error naming the fixes rather
            than guessing. The response reports release_applied and release_source.
    Returns:
        dict with keys vector_chunks, kg_matches, errors, budget, warnings,
        grounding.
    """
    scope, release_error = await _resolve_release(release)
    if release_error:
        return _release_error_envelope(release_error)
    if _lexical_status != "ready":
        await _maybe_reprobe()

    server_warnings: list[str] = list(scope.warnings) if scope else []
    stale_notice = _consume_stale_notice()
    if stale_notice:
        server_warnings.append(stale_notice)
    norm_predicates: Optional[list[str]] = None
    if predicates:
        norm_predicates = [p.upper() for p in predicates]
        known = _get_known_predicates()
        if known is not None:
            unknown = [p for p in norm_predicates if p not in known]
            if unknown:
                server_warnings.append(
                    f"unknown predicates (call kg_schema): {sorted(p.lower() for p in unknown)}"
                )
    result = await _enrich_impl(
        query=query,
        entity_hints=entity_hints,
        top_k=top_k,
        edge_budget=edge_budget,
        predicates=norm_predicates,
        embedding_client=_get_embed(),
        qdrant_client=_get_qdrant(),
        arango_client=_get_arango(),
        max_response_tokens=config.MAX_RESPONSE_TOKENS,
        diversity_quota_fraction=config.DIVERSITY_QUOTA_FRACTION,
        score_threshold=config.SCORE_THRESHOLD,
        lexical_ready=(_lexical_status == "ready"),
        coverage_only=coverage_only,
        release=scope.applied if scope else None,
    )
    if scope:
        result.update(scope.envelope())
        result["release_lanes"] = ["vector", "kg"]
    result["warnings"] = server_warnings + result["warnings"]
    if _lexical_status != "ready" and not any(
        "lexical lane degraded" in w for w in result["warnings"]
    ):
        result["warnings"].append("lexical lane degraded — chunk_text index not ready")
    return result


@mcp.tool
async def vector_search(
    query: Annotated[str, Field(description="Search query.")],
    collection: Annotated[
        Optional[str],
        Field(
            description="Which Qdrant collection to search. "
            "Defaults to 'technology' (the ServiceNow MD corpus). "
            "Only allowlisted collections are accepted; unknown names return an error."
        ),
    ] = None,
    limit: Annotated[int, Field(ge=1, le=50)] = 10,
    release: Annotated[
        Optional[str],
        Field(
            description="Docs release to scope to (e.g. 'australia'). Omit for the "
            "CURRENT release; 'all' spans every release. An unknown release returns "
            "no results plus a warning listing the releases present. Cite the "
            "returned release for version-sensitive claims."
        ),
    ] = None,
) -> dict[str, Any]:
    """Raw vector search against an allowlisted Qdrant collection.

    The query is embedded with the encoder matching the target collection.
    Unknown collections are rejected before any client is constructed — the
    allowlist is the only Qdrant scope guard in v1 (see spec §5).

    Hybrid retrieval (spec §5 PR 4, issue #38): the dense lane is filtered by
    the server-configured score threshold and, when the lexical chunk_text
    index is ready, fused via reciprocal-rank fusion with a lexical
    MatchText lane per identifier-like token found in the query. Weak
    matches are dropped rather than padded back in, so this call MAY return
    fewer than `limit` results.

    Args:
        query: Natural-language search query to embed and search.
        collection: Allowlisted collection name; defaults to technology (m3).
        limit: Maximum number of results to return (1-50); the actual count
            may be lower once the score threshold and dedup are applied.

        release: Docs release to scope to. None (default) means the CURRENT release —
            the one the producer declared (saved at update time), the
            EMBEDDINGTON_DEFAULT_RELEASE override, or the only release present. "all"
            spans every release. An unknown release returns an empty result plus a
            warning listing the releases present. When several releases are present and
            none is declared, a default call returns an error naming the fixes rather
            than guessing. The response reports release_applied and release_source.
    Returns:
        dict with keys results, count, collection, warnings, and optional
        error. `warnings` carries the exact string "lexical lane degraded —
        chunk_text index not ready" whenever the chunk_text index isn't
        ready, on every return path (success, error, and unknown
        collection); empty list otherwise.
    """
    collection = collection or config.DEFAULT_QDRANT_COLLECTION
    if collection not in config.ALLOWED_QDRANT_COLLECTIONS:
        server_warnings: list[str] = []
        if _lexical_status != "ready":
            server_warnings.append("lexical lane degraded — chunk_text index not ready")
        return {
            "results": [],
            "count": 0,
            "collection": collection,
            "error": f"unknown collection '{collection}'; allowed: "
            f"{sorted(config.ALLOWED_QDRANT_COLLECTIONS)}",
            "warnings": server_warnings,
        }
    scope, release_error = await _resolve_release(release, collection)
    if release_error:
        return {
            "results": [],
            "count": 0,
            "collection": collection,
            "error": release_error,
            "warnings": [],
        }
    if _lexical_status != "ready":
        await _maybe_reprobe()
    server_warnings = list(scope.warnings) if scope else []
    if _lexical_status != "ready":
        server_warnings.append("lexical lane degraded — chunk_text index not ready")
    index = config.ALLOWED_QDRANT_COLLECTIONS[collection]
    result = await _hybrid_vector_side(
        query,
        limit,
        _get_embed(index),
        _get_qdrant(collection),
        score_threshold=config.SCORE_THRESHOLD,
        lexical_ready=(_lexical_status == "ready"),
        release=scope.applied if scope else None,
    )
    envelope = scope.envelope() if scope else {}
    if result["error"]:
        return {
            "results": [],
            "count": 0,
            "collection": collection,
            "error": result["error"],
            "warnings": server_warnings,
            **envelope,
        }
    if scope and scope.applied is not None and not result["chunks"] and scope.warnings == ():
        server_warnings.append(
            f"release filter {scope.applied!r} removed every result; "
            "retry with release='all' to see other releases"
        )
    return {
        "results": result["chunks"],
        "count": len(result["chunks"]),
        "collection": collection,
        "warnings": server_warnings,
        **envelope,
    }


@mcp.tool
async def kg_find_entities(
    text: Annotated[str, Field(description="Text to fuzzy-match against entity names.")],
    limit: Annotated[int, Field(ge=1, le=50)] = 10,
    release: Annotated[
        Optional[str],
        Field(
            description="Docs release to scope to (e.g. 'australia'). Omit for the "
            "CURRENT release; 'all' spans every release. An unknown release returns "
            "no results plus a warning listing the releases present. Cite the "
            "returned release for version-sensitive claims. Graph data from the "
            "Zurich PDF corpus is public in every release and always included."
        ),
    ] = None,
) -> dict[str, Any]:
    """Find KG entities whose name contains `text`.

    Args:
        text: Text to fuzzy-match (case-insensitive) against entity names.
        limit: Maximum number of entities to return (1-50).

        release: Docs release to scope to. None (default) means the CURRENT release —
            the one the producer declared (saved at update time), the
            EMBEDDINGTON_DEFAULT_RELEASE override, or the only release present. "all"
            spans every release. An unknown release returns an empty result plus a
            warning listing the releases present. When several releases are present and
            none is declared, a default call returns an error naming the fixes rather
            than guessing. The response reports release_applied and release_source.
    Returns:
        dict with keys entities (list), count, and optional error. Each entity
        is `{id, name, type, source_documents, releases}` — source_documents
        (first 5) for citation, releases for version context.
    """
    scope, release_error = await _resolve_release(release)
    if release_error:
        return {"entities": [], "count": 0, "error": release_error}
    try:
        kw = {"release": scope.applied} if scope and scope.applied is not None else {}
        entities = _get_arango().find_entities(text=text, limit=limit, **kw)
        envelope = scope.envelope() if scope else {}
        warnings = list(scope.warnings) if scope else []
        return {"entities": entities, "count": len(entities), "warnings": warnings, **envelope}
    except ArangoError as exc:
        return {"entities": [], "count": 0, "error": str(exc)}


@mcp.tool
async def kg_get_entity(
    entity_id: Annotated[
        str,
        Field(description="Full document ID, e.g. '<entities-collection>/abc' (see kg_schema)."),
    ],
) -> dict[str, Any]:
    """Fetch a full entity document by its _id.

    Args:
        entity_id: Full ArangoDB document ID (collection/key format).

    Returns:
        dict with key entity (doc or None) and optional error.
    """
    try:
        entity = _get_arango().get_entity(entity_id)
        if entity is None:
            return {"entity": None, "error": "entity not found"}
        return {"entity": entity}
    except ArangoError as exc:
        return {"entity": None, "error": str(exc)}


@mcp.tool
async def kg_neighbors(
    entity_id: Annotated[str, Field(description="Full document ID.")],
    depth: Annotated[int, Field(ge=1, le=3, description="Traversal depth (capped at 3).")] = 1,
    types: Annotated[
        Optional[list[str]],
        Field(
            description="Optional list of relationship predicates to filter by. "
            "Call kg_schema first to discover what predicates exist."
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(
            ge=1,
            le=500,
            description="Cap on raw traversal rows (pre-dedup). Default 100 "
            "keeps responses under Claude Code's tool-result cap. Raise "
            "explicitly for broad exploration.",
        ),
    ] = 100,
    coverage_only: Annotated[
        bool,
        Field(
            description="Exclude an edge whose provenance is entirely the "
            "pre-v3 PDF-corpus backfill ('pdf-legacy'), never an edge with no "
            "provenance at all. Defaults False — unlike enrich, an explicit "
            "neighbors lookup returns everything attested by default."
        ),
    ] = False,
    release: Annotated[
        Optional[str],
        Field(
            description="Docs release to scope to (e.g. 'australia'). Omit for the "
            "CURRENT release; 'all' spans every release. An unknown release returns "
            "no results plus a warning listing the releases present. Cite the "
            "returned release for version-sensitive claims. Graph data from the "
            "Zurich PDF corpus is public in every release and always included."
        ),
    ] = None,
) -> dict[str, Any]:
    """Return connected entities + edges around `entity_id`.

    Depth=2 traversal of high-degree hub entities can produce 80KB+ of
    JSON, which Claude Code dumps to a file-fallback path and pushes the
    consumer into jq-extraction mode. Default `limit=100` keeps the
    response readable inline; narrow further with `types` for predicate
    filtering.

    Grounding: each edge carries `source_quote` (verbatim, citable),
    `source_document`, `confidence`, `extraction_type` ("explicit"/"inferred"),
    and `releases`. When you use a relationship in an answer, cite its
    `source_quote`, treat inferred or low-confidence edges as tentative, and
    scope version-sensitive claims to the edge's `releases`.

    `truncation` reports whether `limit` cut off the raw traversal
    (`truncated`), the true depth-1 edge count when `types` was given
    (`available` — an extra count_edges query, which only counts immediate
    neighbors; it is populated only for depth-1 predicate-filtered calls,
    where count_edges gives an exact basis, and is otherwise null — both
    when `types` is omitted and when `depth` > 1, since a depth-1 count
    isn't a meaningful ceiling for a multi-hop `returned`), and how many
    edges this call actually returned (`returned`).

    Args:
        entity_id: Full ArangoDB document ID to traverse from.
        depth: Traversal depth, 1-3.
        types: Optional relationship predicate filter list.
        limit: Max raw traversal rows (1-500, default 100).
        coverage_only: Exclude pdf-legacy-only edges (default False). No
            effect on a v2-shaped graph.

        release: Docs release to scope to. None (default) means the CURRENT release —
            the one the producer declared (saved at update time), the
            EMBEDDINGTON_DEFAULT_RELEASE override, or the only release present. "all"
            spans every release. An unknown release returns an empty result plus a
            warning listing the releases present. When several releases are present and
            none is declared, a default call returns an error naming the fixes rather
            than guessing. The response reports release_applied and release_source.
    Returns:
        dict with keys nodes, edges, truncation, and optional error. Node
        dicts carry `releases` for per-entity version context.
    """
    scope, release_error = await _resolve_release(release)
    if release_error:
        return {
            "nodes": [],
            "edges": [],
            "truncation": {"truncated": False, "available": None, "returned": 0},
            "error": release_error,
        }
    kw = {"release": scope.applied} if scope and scope.applied is not None else {}
    try:
        result = _get_arango().neighbors(
            entity_id, depth=depth, types=types, limit=limit, coverage_only=coverage_only, **kw
        )
    except ArangoError as exc:
        return {
            "nodes": [],
            "edges": [],
            "truncation": {"truncated": False, "available": None, "returned": 0},
            "error": str(exc),
        }
    fetched = result.pop("fetched", 0)
    available = None
    if (types or kw) and depth == 1:
        # Best-effort: count_edges is a secondary enrichment query — its
        # failure must not discard the neighbors() payload we already have.
        try:
            available = _get_arango().count_edges(entity_id, types, **kw)
        except ArangoError:
            available = None
    result["truncation"] = {
        "truncated": fetched >= limit,
        "available": available,
        "returned": len(result["edges"]),
    }
    if scope:
        result.update(scope.envelope())
        result["warnings"] = list(scope.warnings)
    return result


@mcp.tool
async def kg_path(
    from_id: Annotated[str, Field(description="Source entity _id.")],
    to_id: Annotated[str, Field(description="Target entity _id.")],
    max_hops: Annotated[int, Field(ge=1, le=6, description="Max path length.")] = 4,
    coverage_only: Annotated[
        bool,
        Field(
            description="Drop a candidate path if ANY of its edges has "
            "provenance entirely 'pdf-legacy' (never a path over an edge "
            "with no provenance at all). Defaults False."
        ),
    ] = False,
    release: Annotated[
        Optional[str],
        Field(
            description="Docs release to scope to (e.g. 'australia'). Omit for the "
            "CURRENT release; 'all' spans every release. An unknown release returns "
            "no results plus a warning listing the releases present. Cite the "
            "returned release for version-sensitive claims. Graph data from the "
            "Zurich PDF corpus is public in every release and always included."
        ),
    ] = None,
) -> dict[str, Any]:
    """Find the shortest connection between two known entities.

    Use this when you have two specific entity IDs and want to understand
    how they're related (e.g. "how does plugin X reach table Y?"). For
    open-ended neighborhood exploration use ``kg_neighbors`` instead.
    Returns ``{nodes:[], edges:[]}`` if no path exists within ``max_hops``.

    Abstention (measured, not advisory): the server now enumerates candidate
    paths, drops any routed through a Release node (release co-occurrence is
    not a relationship — labeled bad 5/5), and refuses to return a path whose
    intermediate vertices include a hub above degree 1000 (hub-mediated paths
    were labeled bad ~86%). When every candidate is suppressed the response is
    ``{nodes: [], edges: [], abstained: true, reason, hubs}`` — report that as
    the answer, naming the hub(s) in ``hubs`` if useful; do not retry with a
    larger ``max_hops`` to make something appear. ``no_path`` is likewise a
    legitimate answer. A returned path is one over specific predicates with no
    hub in the middle, so it is worth stating as a relationship.

    Grounding: path edges carry `source_quote` (verbatim, citable),
    `extraction_type`, and `releases` (but not `confidence`). Cite the quote,
    treat inferred edges as tentative, and scope claims to `releases`.

    Args:
        from_id: Source entity ArangoDB document ID.
        to_id: Target entity ArangoDB document ID.
        max_hops: Maximum number of hops to search (1-6).
        coverage_only: Drop a pdf-legacy-only-attested path (default False).
            No effect on a v2-shaped graph.

        release: Docs release to scope to. None (default) means the CURRENT release —
            the one the producer declared (saved at update time), the
            EMBEDDINGTON_DEFAULT_RELEASE override, or the only release present. "all"
            spans every release. An unknown release returns an empty result plus a
            warning listing the releases present. When several releases are present and
            none is declared, a default call returns an error naming the fixes rather
            than guessing. The response reports release_applied and release_source.
    Returns:
        dict with keys nodes, edges, optional no_path flag, optional
        abstained/reason/hubs, and optional error.
    """
    scope, release_error = await _resolve_release(release)
    if release_error:
        return {"nodes": [], "edges": [], "error": release_error}
    kw = {"release": scope.applied} if scope and scope.applied is not None else {}
    try:
        result = _get_arango().shortest_path(
            from_id, to_id, max_hops=max_hops, coverage_only=coverage_only, **kw
        )
        out = result if result is not None else {"nodes": [], "edges": [], "no_path": True}
        if scope:
            out.update(scope.envelope())
            out["warnings"] = list(scope.warnings)
        return out
    except ArangoError as exc:
        return {"nodes": [], "edges": [], "error": str(exc)}


@mcp.tool
async def kg_schema() -> dict[str, Any]:
    """Discover entity types and relationship predicates in the ServiceNow KG.

    Call this FIRST before ``kg_neighbors`` whenever you want to filter
    traversal by predicate — without it, predicate filters are guesswork
    and unfiltered neighborhood retrievals can balloon past the consumer
    tool-result cap.

    Returns:
        dict with keys entity_types (list), predicates (list), kg_schema (the
        active schema name, e.g. "v2") and optional error. On an Arango
        error this never degrades into a 200-shaped payload without the
        error key -- entity_types comes back empty instead.
    """
    try:
        result = _get_arango().schema()
        result["kg_schema"] = config.KG_SCHEMA
        return result
    except ArangoError as exc:
        return {
            "entity_types": [],
            "predicates": [],
            "kg_schema": config.KG_SCHEMA,
            "error": str(exc),
        }


@mcp.tool
async def embeddington_status() -> dict[str, Any]:
    """Report whether embeddington's local stack is up, and how to fix it if not.

    Always answers, even in limited mode, and never raises. Arango is reported as
    last known (it is not probed here).

    Returns:
        dict with keys schema (1), mode ("full" | "limited"), reasons (list of str),
        services (qdrant/embed/arango -> ok/down/not-restored/warn/unknown),
        install_path, version, last_update, staleness (each None when unavailable, and
        always None unless the installer manages this clone: the records belong to the
        installer's clone, not to whatever deployment is answering), and fix (list of
        runnable commands or instructions; empty in full mode).
    """
    install_path = version = last_update = staleness = None
    managed = _consumer_managed()
    if managed:
        try:
            record_mod = _import_from_repo("installer.install_record")
            if record_mod is not None:
                install_path = record_mod.pointer_path().read_text().strip() or None
        except Exception:  # noqa: BLE001 — status must answer even with no breadcrumb
            pass
        try:
            update = _import_from_repo("installer.update_record")
            if update is not None:
                rec = update.read_record()
                if rec:
                    last_update = rec.get("at")
                    version = rec.get("version")
                staleness = update.staleness(rec)[0]
        except Exception:  # noqa: BLE001
            pass

    fix: list[str] = []
    if _mode == "limited":
        if managed:
            fix = ["embeddington start"]
        else:
            fix = [_unreachable_fix()]
    return {
        "schema": 1,
        "mode": _mode,
        "reasons": list(_limited_reasons),
        "services": dict(_service_state),
        "install_path": install_path,
        "version": version,
        "last_update": last_update,
        "staleness": staleness,
        "fix": fix,
    }


# --- Entry point ----------------------------------------------------------


def _is_loopback_host(url: str) -> bool:
    """True iff the URL's host is a loopback literal.

    Used to gate the remote-root refusal below: a bare hostname check, not a
    security boundary — it cannot see through an SSH tunnel (a tunnel
    presents as loopback on the client side even though Arango is remote).
    That residual is accepted; the gate exists to catch the common
    misconfiguration (BYO-prod Arango + default root creds), not to defeat a
    deliberately tunneled setup.

    Args:
        url: The Arango endpoint URL (e.g. "http://localhost:8529").

    Returns:
        True if the URL's hostname is a loopback literal.
    """
    host = urlparse(url).hostname or ""
    return host in ("localhost", "127.0.0.1", "::1")


def main() -> None:
    """Start the embeddington MCP server after running isolation sanity checks.

    Raises:
        SystemExit: If ARANGO_PASSWORD is missing, ARANGO_USER=root is used
            against a non-loopback ARANGO_URL without an explicit opt-in, or
            the isolation check fails.
    """
    if not config.ARANGO_PASSWORD:
        raise SystemExit(
            "Missing required env var: ARANGO_PASSWORD must be set "
            "(via claude_desktop_config.json or .env). "
            "See README.md for setup instructions."
        )

    if (
        config.ARANGO_USER == "root"
        and not _is_loopback_host(config.ARANGO_URL)
        and os.environ.get("EMBEDDINGTON_ALLOW_REMOTE_ROOT") != "1"
    ):
        raise SystemExit(
            "Refusing to start: ARANGO_USER=root against a remote Arango "
            f"({config.ARANGO_URL}). Use the scoped read-only user (kg_servicenow_ro) "
            "for remote/production stores. To deliberately accept the risk, set "
            "EMBEDDINGTON_ALLOW_REMOTE_ROOT=1."
        )

    # Sanity check before exposing tools
    asyncio.run(_isolation_sanity_check())

    # The sanity check ran inside its own asyncio.run() loop, which is now
    # closed. Any httpx.AsyncClient the singletons created during the check
    # is bound to that closed loop; reusing it on the first MCP request
    # raises "Event loop is closed". Discard the lazy singletons so the
    # first real request rebuilds them on FastMCP's running loop.
    global _embed_clients, _qdrant_clients
    _embed_clients = {}
    _qdrant_clients = {}

    _run_server()


def _run_server() -> None:
    """Start the FastMCP server on the env-selected transport.

    Reads ``EMBEDDINGTON_MCP_TRANSPORT`` to pick between the default stdio
    transport (used by Claude Code / claudegraph stdio consumers) and
    streamable-http (used by network-exposed deployments like the jailed
    hermes-kg-mcp service). Split out of ``main()`` so the transport-dispatch
    logic can be unit-tested without exercising the startup sanity checks.
    """
    transport = os.environ.get("EMBEDDINGTON_MCP_TRANSPORT", "stdio")
    if transport == "streamable-http":
        host = os.environ.get("EMBEDDINGTON_MCP_HOST", "0.0.0.0")
        port = int(os.environ.get("EMBEDDINGTON_MCP_PORT", "9000"))
        logger.info("Starting embeddington MCP (streamable-http on %s:%s)", host, port)
        mcp.run(transport="streamable-http", host=host, port=port)
    else:
        logger.info("Starting embeddington MCP (stdio)")
        mcp.run()


if __name__ == "__main__":
    main()
