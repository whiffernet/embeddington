"""Run `arangodump` and `arangorestore` for real, against a throwaway ArangoDB.

Skipped unless EMBEDDINGTON_IT_ARANGO_URL and EMBEDDINGTON_IT_ARANGO_PASSWORD (its root's) are
both set. The server has to ask for a login, or a wrong password would go unnoticed. The user
and the database made here are removed again. Never point it at a stack you keep.
"""

import os
import threading
import uuid
from pathlib import Path

import pytest

from consumer import restore_ops

URL = os.environ.get("EMBEDDINGTON_IT_ARANGO_URL")
ROOT_PASSWORD = os.environ.get("EMBEDDINGTON_IT_ARANGO_PASSWORD")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (URL and ROOT_PASSWORD),
        reason="set EMBEDDINGTON_IT_ARANGO_URL and EMBEDDINGTON_IT_ARANGO_PASSWORD",
    ),
]

# Everything a configuration file could take for something else.
MARK = "canary7f3a"
ODD = f"#{MARK} @HOME@ ;=\"'\\ $HOME ${{HOME}} %20 @@ [log] =@"


@pytest.fixture
def login():
    """(system database as root, a new user's name, a database that user may write to)."""
    from arango import ArangoClient

    system = ArangoClient(hosts=URL).db("_system", username="root", password=ROOT_PASSWORD)
    name = f"it_{uuid.uuid4().hex[:10]}"
    system.create_user(name, ODD)
    system.update_permission(name, "rw", "_system")  # --create-database asks for it
    system.create_database(name)
    system.update_permission(name, "rw", name)
    try:
        yield ArangoClient(hosts=URL).db(name, username=name, password=ODD), name
    finally:
        system.delete_database(name)
        system.delete_user(name)


class _ProcessList:
    """Every command line on this machine that holds the mark, while it is watched."""

    def __enter__(self):
        self.seen, self.looks, self._stop = [], 0, threading.Event()
        self._thread = threading.Thread(target=self._watch)
        self._thread.start()
        return self

    def _watch(self):
        while not self._stop.is_set():
            self.looks += 1
            for file in Path("/proc").glob("[0-9]*/cmdline"):
                try:
                    text = file.read_bytes()
                except OSError:
                    continue  # it has ended
                if MARK.encode() in text:
                    self.seen.append(text)

    def __exit__(self, *_exc):
        self._stop.set()
        self._thread.join()


def test_a_dump_restored_over_a_changed_database_replaces_it(login, tmp_path):
    db, name = login
    things = db.create_collection("entities_v3")
    things.insert_many([{"_key": "a", "v": "dumped"}, {"_key": "b", "v": "dumped"}])
    with _ProcessList() as watched:
        dump = restore_ops.dump_arango_database(URL, name, name, ODD, tmp_path / "dump")
        things.update({"_key": "a", "v": "changed"})
        things.insert({"_key": "only-here"})
        restore_ops.restore_arango_dump(URL, name, name, ODD, dump)
    after = {d["_key"]: d["v"] for d in db.collection("entities_v3")}
    assert after == {"a": "dumped", "b": "dumped"}  # replaced: neither merged nor kept
    assert watched.looks > 3 and watched.seen == []


def test_a_wrong_password_gives_the_tools_reason_and_not_the_password(login, tmp_path):
    _db, name = login
    with pytest.raises(RuntimeError) as exc:
        restore_ops.dump_arango_database(URL, name, name, f"{ODD}{MARK}2", tmp_path / "dump")
    assert "Could not connect" in str(exc.value) and MARK not in str(exc.value)
