"""A connection that is closed with no answer, against real sockets (issue 251).

Mock transports have no connections, so they can't show what these tests are about: Qdrant
closing one right after it refused a request, and a container runtime closing one because
nothing listens in the container yet.
"""

import asyncio
import contextlib
import json
import socket
import struct

import probe
import pytest
from embedding_client import EmbeddingClient
from qdrant_client import QdrantError, QdrantSearchClient

KEY = "CANARY-key"


@contextlib.asynccontextmanager
async def serving(talk):
    """A server on a free port; ``talk(reader, writer)`` is one connection. Yields its URL."""
    open_now = set()

    async def connection(reader, writer):
        open_now.add(asyncio.current_task())
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            await talk(reader, writer)
        writer.close()

    server = await asyncio.start_server(connection, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    finally:
        server.close()
        for task in open_now:
            task.cancel()


def refusing_qdrant(asked):
    """Qdrant 1.16 on a busy computer: it refuses a request without the key before the body is
    there, says nothing about closing the connection, and never answers on it again."""

    async def talk(reader, writer):
        while True:
            head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
            has_key = f"api-key: {KEY}".lower() in head
            asked.append(has_key)
            body = json.dumps({"result": {} if head.startswith("get") else []}).encode()
            status = "200 OK" if has_key else "401 Unauthorized"
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
            )
            await writer.drain()
            length = [line for line in head.splitlines() if line.startswith("content-length:")]
            await reader.readexactly(int(length[0].split(":")[1]) if length else 0)
            if not has_key:
                await reader.readuntil(b"\r\n\r\n")  # the request with the key: too late
                return

    return talk


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ask", "answer"),
    [
        (lambda c: c.search([0.1] * 1024), []),
        (lambda c: c.probe_collection("technology", timeout=5), (True, "")),
        (lambda c: c.chunk_text_status(), "absent"),
        (lambda c: c.release_names(), []),
    ],
    ids=["search", "probe", "index-status", "releases"],
)
async def test_the_request_with_the_key_survives_the_connection_that_was_refused(ask, answer):
    asked = []
    async with serving(refusing_qdrant(asked)) as url:
        client = QdrantSearchClient(url, "technology", newest_key=lambda: KEY)
        assert await ask(client) == answer
        await client.close()
    assert asked[0] is False and asked[-1] is True


def closing(connections, reset=False):
    """A container runtime with nothing listening in the container yet. It closes the
    connection, or resets it: both happen."""

    async def talk(reader, writer):
        connections.append(1)
        await reader.readuntil(b"\r\n\r\n")
        if reset:
            linger = struct.pack("ii", 1, 0)
            writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)

    return talk


@pytest.mark.asyncio
@pytest.mark.parametrize("reset", [False, True], ids=["closed", "reset"])
async def test_a_request_is_asked_twice_at_most(reset):
    connections = []
    async with serving(closing(connections, reset)) as url:
        with pytest.raises(QdrantError, match="request failed"):
            await QdrantSearchClient(url, "technology").search([0.1] * 4)
    assert len(connections) == 2


@pytest.mark.asyncio
async def test_the_slow_way_to_list_the_releases_survives_a_closed_connection_too():
    asked = []

    async def talk(reader, writer):
        while True:
            head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
            length = [line for line in head.splitlines() if line.startswith("content-length:")]
            await reader.readexactly(int(length[0].split(":")[1]))
            asked.append("facet" if "/facet " in head else "scroll")
            if asked[-1] == "scroll" and asked.count("scroll") == 1:
                return
            found = {"result": {"points": [{"payload": {"release": "zurich"}}]}}
            status, answer = ("200 OK", found) if asked[-1] == "scroll" else ("400 No index", {})
            body = json.dumps(answer).encode()
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
            )
            await writer.drain()

    async with serving(talk) as url:
        client = QdrantSearchClient(url, "technology")
        assert await client.release_names() == ["zurich"]
        await client.close()
    assert asked == ["facet", "scroll", "scroll"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ask",
    [
        lambda url: QdrantSearchClient(url, "technology").probe_collection("technology"),
        lambda url: EmbeddingClient(url, "m").probe(),
    ],
    ids=["qdrant", "embed"],
)
async def test_a_service_that_is_still_starting_counts_as_not_up_yet(ask):
    """So the server waits, or starts in limited mode, in place of refusing to start."""
    async with serving(closing([])) as url:
        ok, detail = await ask(url)
    assert not ok and probe.is_unreachable(detail) and probe.is_recoverable(detail)


@pytest.mark.asyncio
async def test_an_answer_in_another_protocol_still_stops_at_once():
    connections = []

    async def ssh(reader, writer):
        connections.append(1)
        writer.write(b"SSH-2.0-OpenSSH_9.6\r\n\r\n")
        await writer.drain()
        await reader.read()  # closing with something unread would be a reset, not an answer

    async with serving(ssh) as url:
        client = QdrantSearchClient(url, "technology")
        ok, detail = await client.probe_collection("technology", retries=3, backoff=0.0)
    assert not ok and "cannot be retried" in detail and not probe.is_recoverable(detail)
    assert len(connections) == 1


@pytest.mark.asyncio
async def test_a_slow_answer_is_not_asked_for_twice():
    """The person has waited the whole timeout already."""
    connections = []

    async def silent(reader, _writer):
        connections.append(1)
        await reader.read()

    async with serving(silent) as url:
        with pytest.raises(QdrantError):
            await QdrantSearchClient(url, "technology", timeout=0.2).search([0.1] * 4)
    assert len(connections) == 1
