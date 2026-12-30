"""Qdrant client for embeddington.

v1: code-level scoping only. The collection name is hardcoded at construction
time and never accepted from external input. No JWT in v1 (see spec §5 for the
deferral rationale and the future JWT-enabled version); an API key is sent when
one is set or Qdrant asks for it.

Also exposes a read-only ``chunk_text_status`` probe used by the lexical
search lane. The ``chunk_text`` payload field and its full-text index are
built by the consumer install/update flow (`consumer/lexical_index.py`),
never by this client — this module issues no Qdrant writes.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Generator
from typing import Any, Optional

import httpx

try:
    from .probe import RETRYABLE_TRANSPORT_ERRORS, closed_without_answer, probe_with_retry
except ImportError:  # pragma: no cover — flat-layout import fallback
    from probe import (  # type: ignore[no-redef,import-not-found] # noqa: F401
        RETRYABLE_TRANSPORT_ERRORS,
        closed_without_answer,
        probe_with_retry,
    )

logger = logging.getLogger("embeddington.qdrant")

__all__ = [
    "QdrantError",
    "QdrantSearchClient",
    "RETRYABLE_TRANSPORT_ERRORS",
]


class QdrantError(Exception):
    """Raised on any Qdrant HTTP failure."""


def build_must(match_text: Optional[str] = None, release: Optional[str] = None) -> list[dict]:
    """Compose the Qdrant ``must`` conditions for a search.

    The lexical and release conditions share one ``must`` array: assigning over the
    filter would silently drop one of them (a dropped lexical condition degrades to an
    unfiltered dense search; a dropped release condition leaks other releases).

    Args:
        match_text: Lexical ``chunk_text`` text to match, if any.
        release: Release name to match on the ``release`` payload field, if any.

    Returns:
        The list of conditions (empty when neither applies).
    """
    must: list[dict] = []
    if match_text:
        must.append({"key": "chunk_text", "match": {"text": match_text}})
    if release is not None:
        must.append({"key": "release", "match": {"value": release}})
    return must


def _extract_payload_text(payload: dict[str, Any]) -> str:
    """Return the chunk's prose text from a Qdrant payload.

    Prefers the top-level ``text`` field. Falls back to parsing the
    stringified ``_node_content`` blob that LlamaIndex stores when a
    collection is ingested through the LlamaIndex Qdrant adapter — the
    actual chunk text lives inside that blob's ``text`` key, and the
    top-level ``text`` is empty.

    Args:
        payload: The ``payload`` dict from a Qdrant point result.

    Returns:
        The chunk text, or an empty string if no text could be recovered.
    """
    text = payload.get("text")
    if text:
        return text
    blob = payload.get("_node_content")
    if not blob:
        return ""
    try:
        parsed = json.loads(blob) if isinstance(blob, str) else blob
    except (json.JSONDecodeError, TypeError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    return parsed.get("text", "") or ""


class _KeyAuth(httpx.Auth):
    """Sends the key, and asks for a newer one when Qdrant refuses it.

    The installer can give this install's Qdrant a key while this server is running, so the
    one it started with (often none) may be out of date. A refused request is asked again
    once, with the newest key, and that key is kept.
    """

    def __init__(
        self, key: Optional[str], newest: Optional[Callable[[], Optional[str]]] = None
    ) -> None:
        self._key = key
        self._newest = newest

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        # No credential means NO header, not an empty one: an empty api-key is rejected by an
        # authenticated Qdrant, while sending nothing is the supported keyless path.
        if self._key:
            request.headers["api-key"] = self._key
        response = yield request
        if response.status_code != 401 or self._newest is None:
            return
        newest = self._newest()
        if newest and newest != self._key:
            self._key = newest
            request.headers["api-key"] = newest
            yield request


class QdrantSearchClient:
    """Async Qdrant client scoped to a single collection.

    Args:
        url: Qdrant base URL (e.g. http://localhost:6333).
        collection: The single collection this client may read. Hardcoded
            into every request path; never overridden by callers.
        timeout: Request timeout in seconds.
        api_key: Optional Qdrant API key, for an instance that requires
            authentication. Absent, empty and whitespace-only are equivalent and
            send no ``api-key`` header at all, leaving a keyless install's
            requests byte-identical. Keyword-optional, so existing callers are
            unaffected.
        newest_key: Optional function that returns the key to try when Qdrant refuses a
            request (see `_KeyAuth`), or None when there is none.
        transport: Optional httpx transport (used by tests).
    """

    def __init__(
        self,
        url: str,
        collection: str,
        timeout: float = 30.0,
        api_key: Optional[str] = None,
        newest_key: Optional[Callable[[], Optional[str]]] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.collection = collection
        self.timeout = timeout
        # Normalised once, here, so every downstream check is a plain `is None`
        # and a whitespace-only value can never reach the wire as a credential.
        self.api_key = (api_key or "").strip() or None
        self._auth = _KeyAuth(self.api_key, newest_key)
        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.timeout,
                auth=self._auth,
                transport=self._transport,
            )
        return self._client

    async def _ask(self, method: str, path: str, **options: Any) -> httpx.Response:
        """Send a request, and once more when the connection was closed without an answer.

        Qdrant refuses a request without its key before it has read the body. On a busy
        computer the body comes too late for it, and then it closes the connection without
        saying so: the same request with the key (`_KeyAuth`) goes out on it and is lost. The
        second time gets a connection of its own, and has the key from the start. Every
        request here only reads, so it doesn't matter if the first one did arrive.

        Args:
            method: The HTTP method.
            path: The path, from the leading slash on.
            **options: Passed on to httpx (``json``, ``timeout``).

        Returns:
            The response, whatever its status.

        Raises:
            httpx.HTTPError: On a transport failure.
        """
        client = await self._http()
        try:
            return await client.request(method, f"{self.url}{path}", **options)
        except httpx.HTTPError as exc:
            if not closed_without_answer(exc):
                raise
        return await client.request(method, f"{self.url}{path}", **options)

    async def search(
        self,
        vector: list[float],
        limit: int = 10,
        match_text: Optional[str] = None,
        release: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Search the scoped collection by vector similarity.

        Args:
            vector: Query embedding.
            limit: Max number of results.
            match_text: When given, restricts results to chunks whose
                ``chunk_text`` payload field contains this text (the lexical
                lane). Requires `chunk_text_status` to report "ready".
            release: When not None, restricts results to chunks whose ``release``
                payload field equals this value. None applies no release
                condition. The condition is COMPOSED into the same ``must`` array
                as the lexical condition; neither may replace the other.

        Returns:
            List of `{id, score, text, source, metadata}` dicts.

        Raises:
            QdrantError: On any non-200 response or transport failure.
        """
        path = f"/collections/{self.collection}/points/search"
        body: dict[str, Any] = {"vector": vector, "limit": limit, "with_payload": True}
        must = build_must(match_text=match_text, release=release)
        if must:
            body["filter"] = {"must": must}
        return await self._post_search(path, body)

    async def _post_search(self, path: str, body: dict) -> list[dict[str, Any]]:
        try:
            resp = await self._ask("POST", path, json=body)
        except httpx.HTTPError as exc:
            raise QdrantError(f"qdrant request failed: {exc}") from exc

        if resp.status_code != 200:
            raise QdrantError(f"qdrant returned {resp.status_code}: {resp.text[:200]}")

        data = resp.json()
        # Qdrant returns {"result": [...points], "status": "ok"} — `result` is
        # the list of points directly, NOT a dict with a "points" key.
        points = data.get("result", [])
        if not isinstance(points, list):
            points = []  # defensive: future Qdrant versions may change shape
        chunks: list[dict[str, Any]] = []
        for p in points:
            payload = p.get("payload", {}) or {}
            text = _extract_payload_text(payload)
            # Don't return chunks with no recoverable text — the consumer
            # would silently treat them as "no RAG content available".
            if not text:
                continue
            chunks.append(
                {
                    "id": str(p.get("id")),
                    "score": p.get("score", 0.0),
                    "text": text,
                    "source": (payload.get("source") or payload.get("file_name") or ""),
                    "metadata": {
                        k: v
                        for k, v in payload.items()
                        if k not in ("text", "_node_content", "chunk_text")
                    },
                }
            )
        return chunks

    async def probe_collection(
        self,
        collection: str,
        retries: int = 0,
        backoff: float = 1.0,
        timeout: Optional[float] = None,
        deadline: Optional[float] = None,
    ) -> tuple[bool, str]:
        """Probe whether the configured Qdrant URL can serve this collection.

        Backs the startup positive-reachability check in
        `_isolation_sanity_check`. The probe succeeds iff a /search call
        returns 200. In a future JWT-enabled version, it also serves as the
        isolation deny-check.

        Retries (with exponential backoff) apply ONLY to what `probe.never_answered`
        accepts — the request never reached a server or the server never
        answered, the fingerprint of a Qdrant host that is down or still
        starting up. Anything that produced a response, or that
        failed for a permanent reason (a typo'd URL scheme, a redirect loop),
        is reported on the first attempt: retrying cannot change the outcome
        and would only delay the error.

        The returned detail names the actual failure so an operator is not
        left guessing between "the host was down" and "the credential was
        rejected" — the two were indistinguishable in the 2026-08-27
        embeddington-prod incident, which is what made it expensive to
        diagnose.

        Args:
            collection: Collection name to probe.
            retries: Additional attempts after a retryable transport failure.
                0 (default) preserves single-shot behavior.
            backoff: Seconds to wait before the first retry; doubles on each
                subsequent attempt.
            timeout: Per-attempt timeout override. Defaults to the client's
                own timeout, which is sized for real queries and is usually
                far too long for a liveness probe.
            deadline: Total seconds to spend across all attempts. Retrying
                stops once the next backoff would exceed this, bounding the
                worst case regardless of `retries` — startup must not outlast
                the MCP client's own initialization timeout.

        Returns:
            ``(ok, detail)``. ``detail`` is an operator-facing explanation of
            the failure, and is empty when ``ok`` is True.
        """
        path = f"/collections/{collection}/points/search"
        request_timeout = self.timeout if timeout is None else timeout

        async def attempt() -> tuple[bool, str]:
            resp = await self._ask(
                "POST",
                path,
                json={"vector": [0.0] * 1024, "limit": 1},
                timeout=request_timeout,
            )
            if resp.status_code == 200:
                return True, ""
            return False, (
                f"{self.url} answered HTTP {resp.status_code} — collection "
                f"'{collection}' is missing, or the credential was rejected "
                f"(check QDRANT_API_KEY)"
            )

        return await probe_with_retry(
            attempt,
            target=self.url,
            what="Qdrant",
            retries=retries,
            backoff=backoff,
            deadline=deadline,
        )

    async def can_read_collection(
        self,
        collection: str,
        retries: int = 0,
        backoff: float = 1.0,
        timeout: Optional[float] = None,
        deadline: Optional[float] = None,
    ) -> bool:
        """Boolean form of `probe_collection`, for callers that want no detail.

        Args:
            collection: Collection name to probe.
            retries: See `probe_collection`.
            backoff: See `probe_collection`.
            timeout: See `probe_collection`.
            deadline: See `probe_collection`.

        Returns:
            True iff the collection is readable.
        """
        ok, _ = await self.probe_collection(
            collection,
            retries=retries,
            backoff=backoff,
            timeout=timeout,
            deadline=deadline,
        )
        return ok

    async def chunk_text_status(self) -> str:
        """State of the consumer-local chunk_text full-text index.

        Returns:
            "ready" if the ``chunk_text`` field is indexed and the
            collection status is green; "building" if the field exists but
            the collection isn't green yet; "absent" if the field doesn't
            exist; "unavailable" if the probe itself failed. Anything but
            "ready" means the lexical lane must degrade (spec §5 PR 4/§6).
        """
        try:
            resp = await self._ask("GET", f"/collections/{self.collection}")
        except httpx.HTTPError:
            return "unavailable"
        if resp.status_code != 200:
            return "unavailable"
        result = resp.json().get("result", {}) or {}
        schema = result.get("payload_schema", {}) or {}
        if "chunk_text" not in schema:
            return "absent"
        return "ready" if result.get("status") == "green" else "building"

    async def release_names(self, scroll_page: int = 1000, max_pages: int = 50) -> list[str]:
        """Return the distinct ``release`` values present in this collection.

        Uses the facet API (fast, needs a payload index on ``release``, which the
        consumer's restore/update flow creates). Without the index it falls back to a
        bounded scroll over payloads, which is slower: the cost is stated, not hidden.

        Args:
            scroll_page: Points per scroll page on the fallback path.
            max_pages: Page cap on the fallback path.

        Returns:
            Sorted release names (empty when the collection carries none).

        Raises:
            QdrantError: On a transport failure.
        """
        base = f"/collections/{self.collection}"
        try:
            resp = await self._ask("POST", f"{base}/facet", json={"key": "release", "limit": 1000})
        except httpx.HTTPError as exc:
            raise QdrantError(f"qdrant request failed: {exc}") from exc
        if resp.status_code == 200:
            hits = (resp.json().get("result") or {}).get("hits") or []
            return sorted({str(h["value"]) for h in hits if h.get("value") not in (None, "")})
        names: set[str] = set()
        offset = None
        for _ in range(max_pages):
            body: dict[str, Any] = {
                "limit": scroll_page,
                "with_payload": ["release"],
                "with_vector": False,
            }
            if offset is not None:
                body["offset"] = offset
            try:
                resp = await self._ask("POST", f"{base}/points/scroll", json=body)
            except httpx.HTTPError as exc:
                raise QdrantError(f"qdrant request failed: {exc}") from exc
            if resp.status_code != 200:
                raise QdrantError(f"qdrant returned {resp.status_code}: {resp.text[:200]}")
            result = resp.json().get("result") or {}
            for p in result.get("points") or []:
                value = (p.get("payload") or {}).get("release")
                if value:
                    names.add(str(value))
            offset = result.get("next_page_offset")
            if offset is None:
                break
        return sorted(names)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._client and not self._client.is_closed:
            await self._client.aclose()
