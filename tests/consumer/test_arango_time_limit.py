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
