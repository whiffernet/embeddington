"""What an update leaves behind for the receipt, ``embeddington status`` and ``releases list``.

The run's result survives a copy and a pickle with its warnings; a failure records which
module its error came from (so a store client's ``ConnectionError`` is never read back as the
standard one) and how many runs in a row failed the same way (R34); an index warning carries a
short message beside its sentence; and the migrate backups nobody names any more are pruned.
Every store is a fake (``fx.Stack``), so nothing reaches a network or a container.
"""

import copy
import json
import os
import pickle
import time
from datetime import datetime, timedelta

import pytest

from consumer import lexical_index
from consumer.releases import migrate as migrate_mod
from consumer.releases import state
from consumer.releases.drop import backups_dir
from consumer.releases.update import Proposal, ReleaseOutcome, UpdateRun
from tests.releases import fixtures as fx
from tests.releases.test_add import INDEX_WARNINGS
from tests.releases.test_update import _index, _stack, _update

WARNING = INDEX_WARNINGS["ensure_lexical_index"]


def _run():
    return UpdateRun(
        [ReleaseOutcome("a", "updated", 2)],
        [Proposal("release-add", "b", "Beta is available")],
        [WARNING],
    )


# --- UpdateRun keeps its warnings through copy, pickle, repr and == ---


def _pickled(run):
    # Round-trips an object this test just built; nothing untrusted is ever unpickled.
    return pickle.loads(pickle.dumps(run))  # nosemgrep


@pytest.mark.parametrize("clone", [copy.copy, copy.deepcopy, _pickled])
def test_an_update_run_survives_a_copy_and_a_pickle_with_its_warnings(clone):
    run = _run()

    got = clone(run)

    assert isinstance(got, UpdateRun)
    assert (got.outcomes, got.proposals, got.warnings) == (run[0], run[1], [WARNING])
    outcomes, proposals = got  # still unpacks as the pair
    assert outcomes == run.outcomes and proposals == run.proposals


def test_an_update_run_shows_and_compares_its_warnings():
    run = _run()
    quiet = UpdateRun(run.outcomes, run.proposals)

    assert "warnings=" in repr(run) and "keyword search" in repr(run)
    assert run != quiet  # the same pair, different warnings
    assert run == UpdateRun(list(run.outcomes), list(run.proposals), [WARNING])
    assert run == (run.outcomes, run.proposals)  # against a plain pair, the pair decides


# --- a failure records where its error came from ---


class _StoreConnectionError(Exception):
    """A store client's own error that happens to share a standard library name."""


_StoreConnectionError.__name__ = "ConnectionError"
_StoreConnectionError.__qualname__ = "ConnectionError"
_StoreConnectionError.__module__ = "requests.exceptions"


class _Failing:
    """A fetcher that raises ``error`` for one release's manifest and serves the rest."""

    def __init__(self, inner, release, error):
        self.inner, self.release, self.error = inner, release, error
        self.requested = inner.requested

    def get(self, url):
        if f"/download/feed-{self.release}/manifest.json" in url:
            self.requested.append(url)
            raise self.error
        return self.inner.get(url)

    def download(self, url, dest):
        return self.inner.download(url, dest)


def _fail(stack, release, error):
    return _update(stack, _index("a", "a", "b"), fetcher=_Failing(stack.fetcher(), release, error))


def test_a_failure_records_the_module_of_an_error_that_is_not_a_builtin(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="pinned")

    _fail(stack, "b", _StoreConnectionError("connection refused by the store"))

    last = state.load(stack.state_dir).held["b"].last_update
    assert last["error_code"] == "ConnectionError"
    assert last["error_module"] == "requests.exceptions"


def test_a_builtin_failure_records_only_its_name(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="pinned")

    _fail(stack, "b", ConnectionError("network is unreachable"))

    last = state.load(stack.state_dir).held["b"].last_update
    assert last["error_code"] == "ConnectionError" and "error_module" not in last


# --- R34: the same failure on consecutive runs is counted ---


def test_a_release_failing_the_same_way_again_counts_the_runs(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    same = lambda: _fail(stack, "b", TimeoutError("timed out"))  # noqa: E731

    same()
    assert "repeats" not in state.load(stack.state_dir).held["b"].last_update
    same()
    assert state.load(stack.state_dir).held["b"].last_update["repeats"] == 2
    same()
    assert state.load(stack.state_dir).held["b"].last_update["repeats"] == 3


def test_a_different_failure_or_a_success_starts_the_count_again(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    _fail(stack, "b", TimeoutError("timed out"))
    _fail(stack, "b", TimeoutError("timed out"))

    _fail(stack, "b", ConnectionError("refused"))  # another error: a new run of failures
    assert "repeats" not in state.load(stack.state_dir).held["b"].last_update

    _fail(stack, "b", ConnectionError("refused"))
    assert state.load(stack.state_dir).held["b"].last_update["repeats"] == 2
    _update(stack, _index("a", "a", "b"))  # b goes through
    assert "repeats" not in state.load(stack.state_dir).held["b"].last_update
    _fail(stack, "b", ConnectionError("refused"))
    assert "repeats" not in state.load(stack.state_dir).held["b"].last_update


def test_the_failure_message_is_one_short_line_without_url_credentials(tmp_path):
    stack = _stack(tmp_path, a="follow-current", b="pinned")
    long = "refused by https://user:CANARY-secret@example.test/x\n" + "y" * 900

    _fail(stack, "b", ConnectionError(long))

    message = state.load(stack.state_dir).held["b"].last_update["message"]
    assert "CANARY" not in message and "\n" not in message
    assert message.startswith("refused by https://***@example.test/x")
    assert len(message) <= 300


# --- index warnings carry a short message beside the sentence ---


def test_an_index_warning_carries_a_short_redacted_message(tmp_path):
    stack = fx.Stack(tmp_path)

    def broken():
        raise lexical_index.LexicalIndexError(
            "scroll failed at http://admin:CANARY-pw@127.0.0.1:9/collections: 503\nretry later"
        )

    stack.recorder.ensure_lexical_index = broken
    result = stack.add("a", mode="follow-current")

    assert result.warnings == [WARNING]  # the sentence is unchanged
    detail = result.warnings[0].detail
    assert detail.startswith("scroll failed at http://***@127.0.0.1:9/collections: 503")
    assert "CANARY" not in detail and "\n" not in detail

    run = _update(stack, stack.index)  # the update's own fill fails the same way
    assert run.warnings == [WARNING] and run.warnings[0].detail == detail


# --- the migrate backups nobody names any more are pruned ---

LATER = lambda days: (  # noqa: E731
    lambda: (datetime.fromisoformat(fx.NOW) + timedelta(days=days)).isoformat()
)


def _backup(state_dir, name, created=fx.NOW):
    folder = backups_dir(state_dir) / name
    folder.mkdir(parents=True)
    (folder / "backup.json").write_text(json.dumps({"schema": 1, "created": created}))
    (folder / "snapshot.bin").write_bytes(b"x" * 10)
    return folder


def test_a_backup_no_state_names_is_pruned_once_it_is_14_days_old(tmp_path):
    state_dir = tmp_path / "state"
    kept = _backup(state_dir, "migrate-2026-12-07T12-00-00+00-00")  # an undo kept it

    assert migrate_mod.prune_unnamed_backups(state_dir, LATER(13)) == []
    assert kept.is_dir()

    lines = migrate_mod.prune_unnamed_backups(state_dir, LATER(14))

    assert not kept.exists()
    assert lines == [
        "Removed the backup migrate-2026-12-07T12-00-00+00-00 from 2026-12-07, which no "
        "migrate uses any more."
    ]


def test_an_orphan_beside_a_migrated_state_is_pruned_and_the_named_backup_kept(tmp_path):
    stack = _stack(tmp_path, a="follow-current")
    named = _backup(stack.state_dir, "migrate-2026-12-07T12-00-00+00-00")
    current = state.load(stack.state_dir)
    current.migrate_backup = named.name  # an unfinished migrate's backup: never pruned
    state.save(stack.state_dir, current)
    orphan = _backup(stack.state_dir, "migrate-2026-11-01T00-00-00+00-00", "2026-11-01T00:00:00")

    lines = migrate_mod.prune_unnamed_backups(stack.state_dir, LATER(1))

    assert not orphan.exists() and named.is_dir()
    assert [line.split()[3] for line in lines] == [orphan.name]


def test_a_backup_a_kill_left_half_written_is_removed(tmp_path):
    state_dir = tmp_path / "state"
    part = backups_dir(state_dir) / "migrate-2026-12-07T12-00-00+00-00.part"
    part.mkdir(parents=True)

    lines = migrate_mod.prune_unnamed_backups(state_dir, LATER(0))

    assert not part.exists()
    assert lines == [
        "Removed migrate-2026-12-07T12-00-00+00-00.part, a backup a stopped migrate left "
        "half written."
    ]


def test_a_backup_without_a_readable_date_is_aged_by_its_folder(tmp_path):
    state_dir = tmp_path / "state"
    folder = _backup(state_dir, "migrate-x")
    (folder / "backup.json").write_text("not json")
    old = time.time() - 15 * 86400
    os.utime(folder, (old, old))

    assert migrate_mod.prune_unnamed_backups(
        state_dir, lambda: datetime.now().astimezone().isoformat()
    )
    assert not folder.exists()


def test_prune_touches_nothing_else_and_writes_nothing_on_a_bare_install(tmp_path):
    state_dir = tmp_path / "state"
    journal = backups_dir(state_dir) / "drop-a-2026-12-07T12-00-00+00-00.jsonl.zst"
    journal.parent.mkdir(parents=True)
    journal.write_bytes(b"j")
    stray = backups_dir(state_dir) / "notes.txt"
    stray.write_text("mine")

    assert migrate_mod.prune_unnamed_backups(state_dir, LATER(400)) == []
    assert journal.exists() and stray.exists()
    bare = tmp_path / "bare"
    assert migrate_mod.prune_unnamed_backups(bare, LATER(400)) == []
    assert not bare.exists()  # no lock file, no folder
