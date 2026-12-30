"""Every request to ArangoDB waits long enough for a slow computer.

`python-arango` gives up after 60 seconds unless it is told otherwise, and a query over a whole
release's graph can take longer than that. These tests look at the limit each request really
gets, with the real client and no server.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from consumer import restore_ops, writers

URL = "http://127.0.0.1:1"
LOGIN = ("db", "root", "pw")
V2 = {
    "graph": "servicenow_graph_v2",
    "entities": "entities_v2",
    "relationships": "relationships_v2",
}


class _Asked(Exception):
    """Stops a request where it would leave the computer."""


@pytest.fixture
def limits(monkeypatch):
    """The time limits of the requests made, in order; each request raises `_Asked`."""
    import requests

    seen: list = []

    def request(_session, **kwargs):
        seen.append(kwargs["timeout"])
        raise _Asked

    monkeypatch.setattr(requests.Session, "request", request)
    return seen


CALLS = {
    "every edge": lambda: next(
        writers.ArangoConsumerWriter.connect(URL, "db", "root", "pw").iter_edges()
    ),
    "counting entities": lambda: writers.ArangoConsumerWriter.connect(
        URL, "db", "root", "pw"
    ).entity_count(),
    "the named graph": lambda: restore_ops.ensure_named_graph(URL, *LOGIN),
    "dropping a schema": lambda: restore_ops.drop_old_schema_collections(URL, *LOGIN, V2),
    "dropping a view": lambda: restore_ops.drop_search_view(URL, *LOGIN, "v"),
    "counting collections": lambda: restore_ops.collection_counts(URL, *LOGIN, ["entities_v2"]),
    "dropping a database": lambda: restore_ops.drop_database(URL, "staging", "root", "pw"),
}


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
def test_a_request_to_arangodb_may_take_half_an_hour(limits, call):
    with pytest.raises(_Asked):
        call()
    assert limits == [1800]


@pytest.fixture
def silence(monkeypatch):
    """A server that takes every request and never answers: the read limit of each, in order."""
    from urllib3.connectionpool import HTTPConnectionPool
    from urllib3.exceptions import ReadTimeoutError

    seen: list = []

    def no_answer(pool, _conn, _method, url, **how):
        seen.append(how["timeout"].read_timeout)
        raise ReadTimeoutError(pool, url, "Read timed out.")

    monkeypatch.setattr(HTTPConnectionPool, "_make_request", no_answer)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)  # the library waits between tries
    return seen


READS = {
    "counting entities": (lambda arango: arango.entity_count(), 60),
    "counting edges": (lambda arango: arango.edge_count(), 60),
    "a query": (lambda arango: arango.count_edges_with_release("a"), 120),
}


@pytest.mark.parametrize(("read", "seconds"), READS.values(), ids=READS.keys())
def test_a_read_with_a_limit_asks_once_and_says_that_it_ran_out(silence, read, seconds):
    """The library sends a GET twelve times, so the limit of one request is not that of a call."""
    from requests.exceptions import Timeout

    arango = writers.ArangoConsumerWriter.connect(URL, "db", "root", "pw", timeout=60)
    with pytest.raises(Timeout) as late:
        read(arango)
    assert silence == [seconds] and late.value.seconds == seconds


@pytest.fixture
def killed(monkeypatch):
    """A server that ends every query, as for ``maxRuntime``: the options of each, in order."""
    import io
    import json

    from urllib3.connectionpool import HTTPConnectionPool
    from urllib3.response import HTTPResponse

    seen: list = []

    def answer(_pool, _conn, _method, _url, body=None, **_how):
        seen.append(json.loads(body).get("options", {}))
        doc = {"error": True, "code": 410, "errorNum": 1500, "errorMessage": "query killed"}
        return HTTPResponse(io.BytesIO(json.dumps(doc).encode()), status=410, preload_content=False)

    monkeypatch.setattr(HTTPConnectionPool, "_make_request", answer)
    return seen


def test_the_server_ends_a_query_before_the_reader_gives_up(killed):
    """Else it would go on with a query nobody waits for, once more for every refresh."""
    from requests.exceptions import Timeout

    arango = writers.ArangoConsumerWriter.connect(URL, "db", "root", "pw", timeout=60)
    with pytest.raises(Timeout) as late:
        arango.count_edges_with_release("a")
    assert [options["maxRuntime"] for options in killed] == [115]
    assert late.value.seconds == 115


def test_a_query_without_a_limit_may_run_on_and_its_end_is_the_servers_error(killed):
    from arango.exceptions import AQLQueryExecuteError

    with pytest.raises(AQLQueryExecuteError):
        writers.ArangoConsumerWriter.connect(URL, "db", "root", "pw").count_edges_with_release("a")
    assert "maxRuntime" not in killed[0]


def test_a_server_that_takes_no_connection_is_asked_once_too(monkeypatch):
    """A stuck server stops accepting. To the library that is a refusal, which it tries again."""
    from requests.exceptions import Timeout
    from urllib3.connectionpool import HTTPConnectionPool
    from urllib3.exceptions import ConnectTimeoutError

    seen: list = []

    def no_connection(_pool, conn, _method, _url, **how):
        seen.append(how["timeout"].connect_timeout)
        raise ConnectTimeoutError(conn, "timed out")

    monkeypatch.setattr(HTTPConnectionPool, "_make_request", no_connection)
    with pytest.raises(Timeout):
        writers.ArangoConsumerWriter.connect(URL, "db", "root", "pw", timeout=60).entity_count()
    assert seen == [60]


def test_a_connection_that_breaks_off_is_not_tried_again(monkeypatch):
    """It may break off late, and then a second try could take the whole limit once more."""
    from urllib3.connectionpool import HTTPConnectionPool
    from urllib3.exceptions import ProtocolError

    seen: list = []

    def broken(_pool, _conn, method, _url, **_how):
        seen.append(method)
        raise ProtocolError("Connection aborted.")

    monkeypatch.setattr(HTTPConnectionPool, "_make_request", broken)
    with pytest.raises(ConnectionError):
        writers.ArangoConsumerWriter.connect(URL, "db", "root", "pw", timeout=60).entity_count()
    assert len(seen) == 1


def test_without_a_limit_of_its_own_a_call_is_repeated_as_before(silence):
    with pytest.raises(ConnectionError):
        writers.ArangoConsumerWriter.connect(URL, "db", "root", "pw").entity_count()
    assert len(silence) > 1 and set(silence) == {1800}


def test_no_other_code_makes_its_own_connection():
    """A client made anywhere else would have the library's 60 seconds again."""
    consumer = Path(writers.__file__).parent
    made = [
        f"{path.relative_to(consumer)}: {line.strip()}"
        for path in sorted(consumer.rglob("*.py"))
        for line in path.read_text().splitlines()
        if re.search(r"\bArangoClient\(", line)
    ]
    assert len(made) == 1 and made[0].startswith("writers.py: "), made
