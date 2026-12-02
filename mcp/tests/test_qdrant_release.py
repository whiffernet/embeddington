"""Release filter composition and release discovery in the Qdrant client (issue #154)."""

import json

import httpx
import pytest
from qdrant_client import QdrantSearchClient, build_must


def _client(handler):
    return QdrantSearchClient("http://q:6333", "technology", transport=httpx.MockTransport(handler))


def test_build_must_composes_both_conditions_in_one_array():
    must = build_must(match_text="sys_id", release="brazil")
    assert {"key": "chunk_text", "match": {"text": "sys_id"}} in must
    assert {"key": "release", "match": {"value": "brazil"}} in must
    assert len(must) == 2


def test_build_must_no_conditions_is_empty():
    assert build_must() == []


def test_build_must_empty_release_still_filters():
    # "" is a real (matches-nothing) scope, not "no scope".
    assert build_must(release="") == [{"key": "release", "match": {"value": ""}}]


@pytest.mark.asyncio
async def test_search_sends_lexical_and_release_in_one_query():
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"result": []})

    await _client(handler).search([0.1], 5, match_text="tok", release="australia")
    must = seen["body"]["filter"]["must"]
    keys = {c["key"] for c in must}
    assert keys == {"chunk_text", "release"}


@pytest.mark.asyncio
async def test_search_without_release_is_byte_identical_to_before():
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"result": []})

    await _client(handler).search([0.1], 5)
    assert "filter" not in seen["body"]
    await _client(handler).search([0.1], 5, match_text="tok")
    assert seen["body"]["filter"] == {"must": [{"key": "chunk_text", "match": {"text": "tok"}}]}


@pytest.mark.asyncio
async def test_release_names_uses_facet():
    def handler(req):
        assert req.url.path.endswith("/facet")
        return httpx.Response(
            200,
            json={
                "result": {
                    "hits": [{"value": "brazil", "count": 3}, {"value": "australia", "count": 9}]
                }
            },
        )

    assert await _client(handler).release_names() == ["australia", "brazil"]


@pytest.mark.asyncio
async def test_release_names_falls_back_to_scroll_without_index():
    pages = iter(
        [
            {
                "points": [{"payload": {"release": "australia"}}, {"payload": {}}],
                "next_page_offset": 7,
            },
            {"points": [{"payload": {"release": "brazil"}}], "next_page_offset": None},
        ]
    )

    def handler(req):
        if req.url.path.endswith("/facet"):
            return httpx.Response(400, json={"status": {"error": "no index"}})
        return httpx.Response(200, json={"result": next(pages)})

    assert await _client(handler).release_names() == ["australia", "brazil"]
