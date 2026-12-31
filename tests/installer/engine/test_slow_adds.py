"""A slow add keeps speaking (#253): every way to add a release, with time passing inside a phase.

The stores and the feed are the fakes of ``tests.releases.fixtures``; the phases' thread pauses
on a `PassingTime`, which a slow op moves on while the add waits for it.
"""

import dataclasses
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from rich.console import Console

from consumer.lexical_index import LexicalIndexError
from consumer.releases import add as add_mod
from consumer.releases import migrate as migrate_mod
from consumer.releases import state as state_mod
from installer import command, waiting
from installer.engine import release_changes
from installer.engine.context import EngineContext
from tests.installer.closable_pipe import PipeConsole
from tests.installer.engine.test_release_changes import (
    B_DOWNLOAD,
    sized_legacy,
    sized_stack,
    use,
)
from tests.installer.passing_time import PassingTime

ROOT = Path(__file__).resolve().parents[3]
RESTORING = "Restoring the graph into a staging database and checking it..."
MERGING = "Merging it into your stores and checking every other release..."
INDEXES = "Recorded. Making sure the search indexes exist..."
KEYWORDS = "Filling the keyword search lane..."


@pytest.fixture
def time(monkeypatch):
    return PassingTime().patch(monkeypatch)


def slow(recorder, op, time, seconds, *, error=None):
    """Make the fake ``op`` take ``seconds``, then do what it did, or raise ``error``."""
    does = getattr(recorder, op)

    def slowly(*args, **kwargs):
        time.passes(seconds)
        if error is not None:
            raise error
        return does(*args, **kwargs)

    setattr(recorder, op, slowly)


def said(ctx):
    return ctx.console.file.getvalue().splitlines()


def repeats(lines):
    return [line for line in lines if line.startswith(("Still ", waiting.SLOWER))]


def after(lines, line):
    """The line said right after ``line``."""
    return lines[lines.index(line) + 1]


def test_a_fast_add_says_what_it_always_did(ctx_factory, tmp_path, monkeypatch):
    use(monkeypatch, sized_stack(tmp_path, "a"))
    ctx = ctx_factory()
    release_changes.ReleaseAdd().apply(ctx, {"release": "b"})
    lines = said(ctx)
    assert lines[0].startswith("Adding b: 609 MB to download, about 5 minutes in all")
    assert [line.split()[0] for line in lines[1:3]] == ["Downloading", "Downloading"]
    assert lines[3:] == ["Unpacking the graph...", RESTORING, MERGING, INDEXES, KEYWORDS]


def test_a_slow_restore_says_that_it_still_runs(ctx_factory, tmp_path, monkeypatch, time):
    stack = sized_stack(tmp_path, "a")
    slow(stack.recorder, "restore_arango_dump", time, 95)
    use(monkeypatch, stack)
    ctx = ctx_factory()
    release_changes.ReleaseAdd().apply(ctx, {"release": "b"})
    lines = said(ctx)
    at = lines.index(RESTORING)
    assert lines[at : at + 5] == [
        RESTORING,
        "Still restoring and checking the graph: 30s so far.",
        "Still restoring and checking the graph: 1m 00s so far.",
        "Still restoring and checking the graph: 1m 30s so far.",
        MERGING,
    ]
    assert len(repeats(lines)) == 3
    assert not any(thread.is_alive() for thread in time.threads)


@pytest.mark.parametrize(
    ("op", "still"),
    [
        ("decompress", "Still unpacking the graph: 30s so far."),
        ("restore_arango_dump", "Still restoring and checking the graph: 30s so far."),
        ("ensure_named_graph", "Still merging it into your stores: 30s so far."),
        ("ensure_payload_indexes", "Still making sure the search indexes exist: 30s so far."),
        ("ensure_lexical_index", "Still filling the keyword search lane: 30s so far."),
    ],
)
def test_every_phase_has_its_words(ctx_factory, tmp_path, monkeypatch, time, op, still):
    stack = sized_stack(tmp_path, "a")
    slow(stack.recorder, op, time, 31)
    use(monkeypatch, stack)
    ctx = ctx_factory()
    release_changes.ReleaseAdd().apply(ctx, {"release": "b"})
    assert still in said(ctx)


def test_each_download_names_its_file(ctx_factory, tmp_path, monkeypatch, time):
    stack = sized_stack(tmp_path, "a")
    slow(stack.recorder, "download", time, 31)
    use(monkeypatch, stack)
    ctx = ctx_factory()
    release_changes.ReleaseAdd().apply(ctx, {"release": "b"})
    lines = said(ctx)
    starts = [line for line in lines if line.startswith("Downloading ")]
    assert len(starts) == 2
    for start in starts:
        file = start.removeprefix("Downloading ").removesuffix("...")
        assert after(lines, start) == f"Still downloading {file}: 30s so far."


def test_the_structure_of_a_first_release_has_its_words(ctx_factory, tmp_path, monkeypatch, time):
    stack = sized_stack(tmp_path)
    slow(stack.recorder, "restore_arango_dump", time, 31)
    use(monkeypatch, stack)
    ctx = ctx_factory()
    release_changes.ReleaseAdd().apply(ctx, {"release": "a"})
    assert (
        after(said(ctx), "Creating the graph's structure...")
        == "Still creating the graph's structure: 30s so far."
    )


def test_the_checks_and_the_merge_belong_to_the_phase_they_are_in(
    ctx_factory, tmp_path, monkeypatch, time
):
    """An add asks the disk and the stores many times in a phase: its time goes on."""
    stack = sized_stack(tmp_path, "a")
    use(monkeypatch, stack)
    for name in ("_check_staged_graph", "_check_points", "_merge_entities", "_merge_edges"):
        slow(add_mod_for(monkeypatch, name), name, time, 20)
    ctx = ctx_factory()
    release_changes.ReleaseAdd().apply(ctx, {"release": "b"})
    assert repeats(said(ctx)) == [
        "Still restoring and checking the graph: 30s so far.",
        "Still merging it into your stores: 30s so far.",
    ]


def add_mod_for(monkeypatch, name):
    """The add's module, with ``name`` put back after the test."""
    monkeypatch.setattr(add_mod, name, getattr(add_mod, name))
    return add_mod


def test_newer_updates_after_the_keyword_lane_are_not_called_the_keyword_lane(
    ctx_factory, tmp_path, monkeypatch, time
):
    stack = sized_stack(tmp_path, "a")
    use(monkeypatch, stack)
    slow(add_mod_for(monkeypatch, "apply_chain"), "apply_chain", time, 31)
    ctx = ctx_factory()
    release_changes.ReleaseAdd().apply(ctx, {"release": "b"})
    assert after(said(ctx), KEYWORDS) == "Still applying the newer data updates: 30s so far."


def test_an_add_goes_on_speaking_after_a_keyword_lane_that_failed(
    ctx_factory, tmp_path, monkeypatch, time
):
    """That failure is only a warning, and the newer updates still follow."""
    stack = sized_stack(tmp_path, "a")
    slow(stack.recorder, "ensure_lexical_index", time, 1, error=LexicalIndexError("no answer"))
    use(monkeypatch, stack)
    slow(add_mod_for(monkeypatch, "apply_chain"), "apply_chain", time, 31)
    ctx = ctx_factory()
    release_changes.ReleaseAdd().apply(ctx, {"release": "b"})
    assert after(said(ctx), KEYWORDS) == "Still applying the newer data updates: 30s so far."


@pytest.mark.parametrize("where", ["in the restore", "in its checks"])
@pytest.mark.parametrize("error", [RuntimeError("the store broke"), KeyboardInterrupt()])
def test_an_add_that_stops_in_a_phase_says_nothing_more(
    ctx_factory, tmp_path, monkeypatch, time, error, where
):
    """Not even while it cleans up after itself, which can take a while too."""
    stack = sized_stack(tmp_path, "a")
    if where == "in the restore":
        slow(stack.recorder, "restore_arango_dump", time, 45, error=error)
    else:
        slow(add_mod_for(monkeypatch, "_check_points"), "_check_points", time, 45, error=error)
    does, drops = stack.recorder.drop_database, []

    def drop(db):
        drops.append(db)
        if len(drops) > 1:  # the first is before the restore
            time.passes(90)
        does(db)

    stack.recorder.drop_database = drop
    use(monkeypatch, stack)
    ctx = ctx_factory()
    with pytest.raises(BaseException) as raised:
        release_changes.ReleaseAdd().apply(ctx, {"release": "b"})
    assert error in (raised.value, raised.value.__cause__)
    assert len(drops) == 2
    assert said(ctx)[-2:] == [RESTORING, "Still restoring and checking the graph: 30s so far."]
    assert not any(thread.is_alive() for thread in time.threads)


@pytest.mark.parametrize("change", ["ReleaseAdd", "ReleaseReadd"])
def test_an_add_past_twice_its_estimate_says_so_once(
    ctx_factory, tmp_path, monkeypatch, time, change
):
    held = ("a",) if change == "ReleaseAdd" else ("a", "b")
    stack = sized_stack(tmp_path, *held)
    twice = 2 * B_DOWNLOAD / release_changes.BYTES_PER_SECOND
    slow(stack.recorder, "restore_arango_dump", time, twice - 20)
    slow(stack.recorder, "ensure_named_graph", time, 200)
    use(monkeypatch, stack)
    ctx = ctx_factory()
    getattr(release_changes, change)().apply(ctx, {"release": "b"})
    lines = said(ctx)
    assert lines.count(waiting.SLOWER) == 1
    assert after(lines, MERGING) == "Still merging it into your stores: 30s so far."
    assert after(lines, waiting.SLOWER) == "It is still working on it."
    assert lines[lines.index(MERGING) + 2] == waiting.SLOWER


@pytest.mark.parametrize("error", [RuntimeError("the feed broke"), KeyboardInterrupt()])
def test_a_download_that_stops_is_not_said_to_run_while_its_files_are_removed(
    ctx_factory, tmp_path, monkeypatch, time, error
):
    """No staging database is dropped here, so nothing else ends the phase before the end."""
    stack = sized_stack(tmp_path, "a")
    slow(stack.recorder, "download", time, 45, error=error)
    slow(add_mod_for(monkeypatch, "discard"), "discard", time, 90)
    use(monkeypatch, stack)
    ctx = ctx_factory()
    with pytest.raises(BaseException) as raised:
        release_changes.ReleaseAdd().apply(ctx, {"release": "b"})
    assert error in (raised.value, raised.value.__cause__)
    [still] = repeats(said(ctx))
    assert still.startswith("Still downloading ") and still.endswith(": 30s so far.")


def test_a_migrates_backups_say_that_they_still_run(ctx_factory, tmp_path, monkeypatch, time):
    """However long they take, no estimate covers them, so none is said to be exceeded."""
    stack, fakes = sized_legacy(tmp_path)
    slow(fakes, "snapshot", time, 700)
    slow(fakes, "dump", time, 700)
    use(monkeypatch, stack, fakes)
    ctx = ctx_factory()
    release_changes.ReleaseMigrate().apply(ctx, {"releases": "all"})
    lines = said(ctx)
    for start, still in (
        ("Backing up the Qdrant collection...", "Still backing up the Qdrant collection"),
        ("Backing up the graph...", "Still backing up the graph"),
    ):
        assert after(lines, start) == f"{still}: 30s so far."
        assert f"{still}: 11m 30s so far." in lines
    assert waiting.SLOWER not in lines


def test_a_backup_that_is_over_is_not_said_to_run(ctx_factory, tmp_path, monkeypatch, time):
    """After it come its checks and the removal of the single-release data."""
    stack, fakes = sized_legacy(tmp_path)
    check = migrate_mod._check_backup

    def slow_check(*args, **kwargs):
        time.passes(90)
        return check(*args, **kwargs)

    monkeypatch.setattr(migrate_mod, "_check_backup", slow_check)
    slow(fakes, "drop_kg", time, 90)
    slow(fakes, "drop_view", time, 90)
    use(monkeypatch, stack, fakes)
    ctx = ctx_factory()
    before = time.now
    release_changes.ReleaseMigrate().apply(ctx, {"releases": "all"})
    assert time.now - before >= 5 * 90
    lines = said(ctx)
    assert lines.count("Removing the single-release data...") == 1
    still = repeats(lines)  # the checks are quiet, and the removal is one phase
    assert len(still) == 4 * 90 // 30
    assert still[0] == "Still removing the single-release data: 30s so far."
    assert still[-1] == "Still removing the single-release data: 6m 00s so far."


@pytest.mark.parametrize("op", ["snapshot", "dump"])
def test_a_backup_that_fails_is_not_said_to_run_while_it_is_removed(
    ctx_factory, tmp_path, monkeypatch, time, op
):
    stack, fakes = sized_legacy(tmp_path)
    slow(fakes, op, time, 45, error=RuntimeError("no room"))
    rmtree = migrate_mod.shutil.rmtree

    def slow_removal(*args, **kwargs):
        time.passes(90)
        return rmtree(*args, **kwargs)

    monkeypatch.setattr(migrate_mod.shutil, "rmtree", slow_removal)
    use(monkeypatch, stack, fakes)
    ctx = ctx_factory()
    before = time.now
    with pytest.raises(Exception, match="EMB-"):
        release_changes.ReleaseMigrate().apply(ctx, {"releases": "all"})
    assert time.now - before >= 45 + 90
    assert len(repeats(said(ctx))) == 1


def test_each_release_of_a_migrate_starts_at_zero_with_its_own_estimate(
    ctx_factory, tmp_path, monkeypatch, time
):
    stack, fakes = sized_legacy(tmp_path)
    slow(stack.recorder, "ensure_lexical_index", time, 700)
    use(monkeypatch, stack, fakes)
    ctx = ctx_factory()
    release_changes.ReleaseMigrate().apply(ctx, {"releases": "all"})
    lines = said(ctx)
    [second] = [i for i, line in enumerate(lines) if line.startswith("Adding b (2 of 2)")]
    for one in (lines[:second], lines[second:]):
        assert repeats(one)[0] == "Still filling the keyword search lane: 30s so far."
        assert one.count(waiting.SLOWER) == 1
    assert len(time.pauses) == 1


def test_between_two_releases_a_migrate_does_not_say_the_first_still_runs(
    ctx_factory, tmp_path, monkeypatch, time
):
    stack, fakes = sized_legacy(tmp_path)
    use(monkeypatch, stack, fakes)
    fetch = add_mod.fetch_feed_manifest

    def slow_fetch(*args, **kwargs):
        time.passes(90)
        return fetch(*args, **kwargs)

    monkeypatch.setattr(add_mod, "fetch_feed_manifest", slow_fetch)
    ctx = ctx_factory()
    release_changes.ReleaseMigrate().apply(ctx, {"releases": "all"})
    assert repeats(said(ctx)) == []


def with_its_pipe_closed(folder, at, *args):
    """Run closed_pipe_child with real pipes, and close the one it speaks to at the line ``at``.

    Returns:
        (its exit code, all of its stdout, or None when that is what was closed).
    """
    env = {k: v for k, v in os.environ.items() if k not in ("FORCE_COLOR", "TTY_COMPATIBLE")}
    env |= {"HOME": str(folder), "EMBEDDINGTON_HOME": str(folder / "state")}
    program = Path(__file__).with_name("closed_pipe_child.py")
    child = subprocess.Popen(
        [sys.executable, str(program), str(folder), *args],
        cwd=ROOT,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    limit = threading.Timer(60, child.kill)  # ends every read below, too
    limit.start()
    speaks = child.stderr if "--json" in args else child.stdout
    try:
        heard = []
        for line in speaks:
            heard.append(line.strip())
            if heard[-1] == at:
                break
        assert heard and heard[-1] == at, "\n".join(heard)
        speaks.close()
        child.stdin.write("closed\n")
        child.stdin.flush()
        if speaks is child.stderr:
            out = child.stdout.read()
        else:
            out = None
            child.stderr.read()
        code = child.wait()
    finally:
        limit.cancel()
        child.kill()
        child.wait()
        for pipe in (child.stdin, child.stdout, child.stderr):
            pipe.close()
    return code, out


def test_a_pipe_closed_in_the_last_phase_costs_neither_the_add_nor_the_document(tmp_path):
    code, out = with_its_pipe_closed(tmp_path, KEYWORDS, "add", "--json")
    assert code == 0
    doc = json.loads(out)
    assert doc["status"] == "applied" and "Added b" in doc["result"]
    assert sorted(state_mod.load(tmp_path / "state").held) == ["a", "b"]


@pytest.mark.parametrize("flags", [(), ("--json",)], ids=["plain", "json"])
def test_a_pipe_closed_in_a_backup_stops_a_migrate_before_it_removes_anything(tmp_path, flags):
    code, _out = with_its_pipe_closed(tmp_path, "Backing up the graph...", "migrate", *flags)
    end = json.loads((tmp_path / "end.json").read_text(encoding="utf-8"))
    assert "dump" in end["ops"]
    assert not {"drop_kg", "drop_view", "qdrant.delete_collection"} & set(end["ops"])
    assert end["points"] == end["points_before"] > 0
    assert code == 1


def test_a_pipe_closed_in_one_add_of_a_migrate_stops_it_before_the_next(
    ctx_factory, tmp_path, monkeypatch, time
):
    stack, fakes = sized_legacy(tmp_path)
    console = PipeConsole()
    console.closes_during(stack.recorder, "ensure_lexical_index", time)
    use(monkeypatch, stack, fakes)
    fetched = []
    fetch = add_mod.fetch_feed_manifest

    def noted(client, entry):
        fetched.append(entry.name)
        return fetch(client, entry)

    monkeypatch.setattr(add_mod, "fetch_feed_manifest", noted)
    with pytest.raises(SystemExit):
        release_changes.ReleaseMigrate().apply(ctx_factory(console=console), {"releases": "all"})
    assert fetched == ["a"]  # the next one's "Adding b" line would have stopped it, too
    assert sorted(state_mod.load(stack.state_dir).held) == ["a"]


def test_a_pipe_closed_as_the_merge_begins_stops_a_readd_before_it_removes_the_old_data(
    ctx_factory, tmp_path, monkeypatch, time
):
    stack = sized_stack(tmp_path, "a", "b")
    console = PipeConsole()
    console.closes_during(stack.recorder, "ensure_named_graph", time)
    use(monkeypatch, stack)
    removed = []
    monkeypatch.setattr(add_mod, "_remove_leftovers", lambda *a: removed.append(a))
    with pytest.raises(SystemExit):
        release_changes.ReleaseReadd().apply(ctx_factory(console=console), {"release": "b"})
    assert removed == []


def test_an_ops_own_exit_stays_as_it_is(ctx_factory, tmp_path, monkeypatch, time):
    """Also when the thread keeps one of its own."""
    stack = sized_stack(tmp_path, "a")
    console, own = PipeConsole(), SystemExit(7)

    def leaves(*_args, **_kwargs):
        raise own

    stack.recorder.restore_arango_dump = leaves
    console.closes_during(stack.recorder, "restore_arango_dump", time)
    use(monkeypatch, stack)
    with pytest.raises(SystemExit) as raised:
        release_changes.ReleaseAdd().apply(ctx_factory(console=console), {"release": "b"})
    assert raised.value is own


def test_repeats_stay_out_of_a_json_document(ctx_factory, tmp_path, monkeypatch, time, capfd):
    """The console is the production one under --json: it writes to the real stderr."""
    stack = sized_stack(tmp_path, "a")
    slow(stack.recorder, "restore_arango_dump", time, 61)
    use(monkeypatch, stack)

    def production(cls, repo_root, *, assume_yes=False, json_mode=False):
        console = Console(stderr=json_mode)
        ctx = ctx_factory(interactive=True, input_fn=lambda *_: "y", console=console)
        return dataclasses.replace(ctx, assume_yes=assume_yes)

    monkeypatch.setattr(EngineContext, "production", classmethod(production))
    code = command.main(["releases", "add", "b", "--json"], input_fn=lambda *_: "y")
    sys.stdout.flush()
    out, err = capfd.readouterr()
    assert code == 0 and json.loads(out)["status"] == "applied"
    assert "Still restoring and checking the graph: 1m 00s so far." in err
