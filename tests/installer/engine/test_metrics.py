"""Tests for installer.engine.metrics: graph, container and volume numbers, no real runtime."""

import contextlib
import json
import os
import signal
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from qdrant_client.http.exceptions import UnexpectedResponse

from consumer import writers
from consumer.releases import state as state_mod
from installer import runner
from installer.engine import metrics, reading, release_changes
from installer.errors import SetupError
from installer.runner import RunResult
from tests.consumer.conftest import FakeArangoDb, FakeQdrantClient
from tests.installer.conftest import FakeRun, Hangs, StoreWire
from tests.installer.test_windows_side import small_drive
from tests.installer.test_windows_task import ENV

FIXTURES = Path(__file__).parent.parent / "fixtures" / "docker"


def _fixture(name):
    return (FIXTURES / name).read_text()


class RoutedRun(FakeRun):
    """Answers each docker command from a table keyed by its second/third word."""

    def __init__(self, table):
        super().__init__()
        self.table = table

    def __call__(self, cmd, **kw):
        super().__call__(cmd, **kw)
        return self.table[cmd[1] if cmd[1] != "system" else "df"]


def _stack_run():
    return RoutedRun(
        {
            "stats": RunResult(0, _fixture("stats.jsonl"), ""),
            "inspect": RunResult(0, "/consumer-qdrant-1 0\n/consumer-arango-1 4294967296\n", ""),
            "info": RunResult(0, "33608122368\n", ""),
            "df": RunResult(0, _fixture("system_df.jsonl"), ""),
        }
    )


def _disk(path):
    return SimpleNamespace(total=100, used=40, free=60)


@pytest.fixture
def stores(monkeypatch):
    """Fake stores wired in place of the real connection; returns the Arango fake db."""
    db = FakeArangoDb()
    db.collections["entities_v2"].update(
        {"a": {"_key": "a", "type": "tool"}, "b": {"_key": "b", "type": "tool"}}
    )
    db.collections["relationships_v2"]["r"] = {"_key": "r", "predicate": "uses"}
    qdrant = writers.QdrantConsumerWriter(FakeQdrantClient(), "technology")
    arango = writers.ArangoConsumerWriter(db)
    monkeypatch.setattr(
        release_changes, "connect_stores", lambda *_, **__: (SimpleNamespace(), qdrant, arango)
    )
    return db


def test_services_parsed_from_docker_stats(ctx_factory):
    ctx = ctx_factory(run=_stack_run())
    services = {s.name: s for s in metrics.read_services(ctx)}
    assert set(services) == {"qdrant", "arango", "embed"}
    arango = services["arango"]
    assert (arango.state, arango.mem_used_bytes, arango.mem_limit_bytes, arango.cpu_percent) == (
        "running",
        612 * 1024**2,
        4 * 1024**3,
        0.45,
    )
    assert services["qdrant"].mem_used_bytes == int(150.5 * 1024**2)
    # the container of someone else's project never counts; embed isn't running
    assert services["embed"] == metrics.ServiceUsage("embed", "down", None, None, None)
    assert ctx.run.calls[0]["cmd"] == ["docker", "stats", "--no-stream", "--format", "{{json .}}"]


def test_a_service_without_a_limit_has_none(ctx_factory):
    """`docker stats` prints the runtime's whole memory as the limit of a container with none."""
    ctx = ctx_factory(run=_stack_run())
    services = {s.name: s for s in metrics.read_services(ctx)}
    assert "31.3GiB" in _fixture("stats.jsonl")  # what qdrant's row says
    assert services["qdrant"].mem_limit_bytes is None
    assert services["arango"].mem_limit_bytes == 4 * 1024**3
    asked = [c["cmd"] for c in ctx.run.calls if c["cmd"][1] == "inspect"]
    assert len(asked) == 1 and set(asked[0][4:]) == {"consumer-qdrant-1", "consumer-arango-1"}


@pytest.mark.parametrize(
    "answer",
    [
        RunResult(1, "/consumer-arango-1 4294967296\n", "No such object: consumer-qdrant-1"),
        RunResult(0, "/consumer-arango-1 4294967296\n/consumer-qdrant-1 <no value>\nodd\n", ""),
    ],
    ids=["one container just went away", "text that is no number"],
)
def test_a_limit_that_cannot_be_read_is_none(ctx_factory, answer):
    run = _stack_run()
    run.table["inspect"] = answer
    services = {s.name: s for s in metrics.read_services(ctx_factory(run=run))}
    assert services["arango"].mem_limit_bytes == 4 * 1024**3
    assert services["qdrant"].mem_limit_bytes is None
    assert services["qdrant"].mem_used_bytes == int(150.5 * 1024**2)


def test_no_running_service_means_no_question_about_limits(ctx_factory):
    ctx = ctx_factory(run=RoutedRun({"stats": RunResult(0, "", "")}))
    assert [s.state for s in metrics.read_services(ctx)] == ["down", "down", "down"]


def test_the_runtimes_whole_memory_is_told_once(ctx_factory, stores):
    doc = metrics.collect(ctx_factory(run=_stack_run()), disk_usage=_disk)
    assert doc["mem_total_bytes"] == 33608122368


@pytest.mark.parametrize(
    "answer", [RunResult(1, "", "no"), RunResult(0, "0\n", ""), RunResult(0, "x", "")]
)
def test_an_unknown_whole_memory_is_none_without_a_card(ctx_factory, stores, answer):
    run = _stack_run()
    run.table["info"] = answer
    doc = metrics.collect(ctx_factory(run=run), disk_usage=_disk)
    assert doc["mem_total_bytes"] is None and doc["unavailable"] == {}


def test_project_name_follows_compose_project_name(ctx_factory):
    ctx = ctx_factory(run=_stack_run(), env={"COMPOSE_PROJECT_NAME": "Other"})
    assert [s.state for s in metrics.read_services(ctx)] == ["down", "down", "down"]
    assert [v.name for v in metrics.read_volumes(ctx)] == ["other_data"]


def test_volumes_filtered_to_project(ctx_factory):
    ctx = ctx_factory(run=_stack_run())
    assert metrics.read_volumes(ctx) == [
        metrics.VolumeUsage("consumer_arango_data", 612 * 1000**2),
        metrics.VolumeUsage("consumer_embed_models", int(2.5 * 1024**3)),
        metrics.VolumeUsage("consumer_na", None),  # the runtime couldn't size it ("N/A")
        metrics.VolumeUsage("consumer_neg", None),  # ... or said "-1"
        metrics.VolumeUsage("consumer_qdrant_storage", int(1.2 * 1000**3)),
    ]
    assert ctx.run.calls[0]["cmd"] == ["docker", "system", "df", "-v", "--format", "{{json .}}"]


def test_volumes_one_per_line_format(ctx_factory):
    line = json.dumps(
        {"Name": "consumer_x", "Size": "10kB", "Labels": "com.docker.compose.project=consumer"}
    )
    run = RoutedRun({"df": RunResult(0, line + "\n", "")})
    assert metrics.read_volumes(ctx_factory(run=run)) == [metrics.VolumeUsage("consumer_x", 10000)]


def test_docker_down_marks_services_unavailable_not_raise(ctx_factory, stores):
    run = RoutedRun({"stats": RunResult(1, "", "cannot connect"), "df": RunResult(1, "", "no")})
    run.table["context"] = RunResult(1, "", "")
    doc = metrics.collect(ctx_factory(run=run), disk_usage=_disk)
    assert doc["services"] is None and doc["volumes"] is None and doc["mem_total_bytes"] is None
    assert doc["unavailable"]["services"]["code"] == "EMB-21"
    assert doc["unavailable"]["volumes"]["code"] == "EMB-21"
    assert doc["graph"] is not None and doc["disk_free_bytes"] == 60  # the rest still reads


def test_docker_missing_is_a_card_too(ctx_factory, stores):
    run = RoutedRun({"stats": RunResult(127, "", ""), "df": RunResult(127, "", "")})
    doc = metrics.collect(ctx_factory(run=run), disk_usage=_disk)
    assert doc["unavailable"]["services"]["code"] == "EMB-21"


def test_qdrants_401_says_what_to_run(ctx_factory, stores, monkeypatch):
    def refuse(_self):
        raise UnexpectedResponse(401, "", b"Must provide an API key", httpx.Headers())

    monkeypatch.setattr(writers.QdrantConsumerWriter, "point_count", refuse)
    doc = metrics.collect(ctx_factory(run=_stack_run()), disk_usage=_disk)
    card = doc["unavailable"]["graph"]
    assert card["code"] == "EMB-33" and "Qdrant refused" in card["summary"]
    assert card["fix_command"] == "embeddington start"


def test_arango_401_marks_graph_unavailable_with_card(ctx_factory, stores):
    stores.server_error = (11, "not authorized to execute this request", 401)
    doc = metrics.collect(ctx_factory(run=_stack_run()), disk_usage=_disk)
    assert doc["graph"] is None
    card = doc["unavailable"]["graph"]
    assert card["code"] == "EMB-33" and "HTTP 401" in card["summary"] and card["fix"]
    assert "different ARANGO_ROOT_PASSWORD" not in card["summary"]  # nothing exported
    assert "not authorized" not in json.dumps(card)  # an exception's text may carry secrets
    assert doc["services"] and doc["volumes"]


def test_setup_error_becomes_its_own_card(ctx_factory, monkeypatch):
    def boom(*_, **__):
        raise SetupError("EMB-33", "no password", "set one")

    monkeypatch.setattr(release_changes, "connect_stores", boom)
    doc = metrics.collect(ctx_factory(run=_stack_run()), disk_usage=_disk)
    card = doc["unavailable"]["graph"]
    assert (card["code"], card["summary"], card["fix"]) == ("EMB-33", "no password", "set one")


def test_single_release_graph_counts(ctx_factory, stores):
    stores.collections["entities_v2"]["a"]["type"] = "tool"
    ctx = ctx_factory(run=_stack_run())
    [row] = metrics.read_graph(ctx)
    assert (row.release, row.entities, row.edges) == (None, 2, 1)
    assert row.types == [("tool", 2)] and row.predicates == [("uses", 1)]


def test_releases_install_gives_one_row_per_held_release(ctx_factory, stores):
    ctx = ctx_factory(run=_stack_run())
    state_mod.save(
        ctx.state_dir(),
        state_mod.ReleaseState(
            default_release="alpha",
            held={
                "alpha": state_mod.HeldRelease("alpha", "pinned"),
                "beta": state_mod.HeldRelease("beta", "follow-current"),
            },
        ),
    )
    stores.collections["entities_v2"]["a"]["releases"] = ["alpha"]
    stores.collections["entities_v2"]["b"]["releases"] = ["alpha", "beta"]
    rows = metrics.read_graph(ctx)
    assert [r.release for r in rows] == ["alpha", "beta"]
    assert [r.entities for r in rows] == [2, 1]
    assert rows[0].types == [("tool", 2)]


def test_who_left_during_one_count_of_a_release_waits_for_no_other(ctx_factory, monkeypatch):
    """Three counts and two queries for each release could take minutes."""
    asked, reader = [], reading.Reader()

    class Store:
        def __getattr__(self, name):
            return lambda *_args, **_how: asked.append(name) or reader.leave()

    held = SimpleNamespace(held={"alpha": None, "beta": None})
    monkeypatch.setattr(release_changes, "load_state", lambda _ctx: held)
    monkeypatch.setattr(release_changes, "connect_stores", lambda *_a, **_k: (0, Store(), Store()))
    with pytest.raises(reading.Left):
        metrics.collect(reader.context(ctx_factory(run=_stack_run())), disk_usage=_disk)
    assert asked == ["count_points_in_release"]


def test_metrics_json_is_one_document(ctx_factory, stores):
    doc = metrics.collect(ctx_factory(run=_stack_run()), disk_usage=_disk)
    again = json.loads(json.dumps(doc))
    assert list(again) == [
        "schema",
        "kind",
        "graph",
        "services",
        "mem_total_bytes",
        "volumes",
        "disk_free_bytes",
        "unavailable",
    ]
    assert again["schema"] == 1 and again["kind"] == "metrics" and again["unavailable"] == {}
    assert again["graph"][0]["types"] == [["tool", 2]]
    assert {s["name"] for s in again["services"]} == {"qdrant", "arango", "embed"}
    assert again["disk_free_bytes"] == 60


@pytest.mark.parametrize(
    "text,expected",
    [("612MiB", 612 * 1024**2), ("4GiB", 4 * 1024**3), ("1.5kB", 1500), ("0B", 0), ("x", None)],
)
def test_parse_size(text, expected):
    assert metrics.parse_size(text) == expected


def test_arango_401_names_a_differing_exported_password(ctx_factory, stores):
    (ctx_factory().repo_root / "consumer").mkdir(parents=True)
    (ctx_factory().repo_root / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARYfile\n")
    stores.server_error = (11, "not authorized to execute this request", 401)
    ctx = ctx_factory(run=_stack_run(), env={"ARANGO_ROOT_PASSWORD": "CANARYother"})
    card = metrics.collect(ctx, disk_usage=_disk)["unavailable"]["graph"]
    assert (
        card["code"] == "EMB-33" and "exports a different ARANGO_ROOT_PASSWORD" in card["summary"]
    )
    assert "CANARY" not in json.dumps(card)


# ---- what hangs ends, and costs its own section only (#203) --------------------------------------


@pytest.fixture
def real_stores(tmp_path):
    """What a store connection reads before it asks: a stack with a password of its own."""
    env = tmp_path / "repo" / "consumer" / ".env"
    env.parent.mkdir(parents=True)
    env.write_text("ARANGO_ROOT_PASSWORD=pw\n")


SECTIONS = {"graph", "services", "volumes", "disk_free_bytes"}


@pytest.mark.parametrize(
    ("hung", "sections", "seconds"),
    [
        ("docker stats", {"services", "volumes"}, 30),
        ("docker inspect", {"services", "volumes"}, 30),
        ("docker info", {"volumes"}, 20),
        ("docker system df", {"volumes"}, 120),
    ],
)
def test_a_command_that_hangs_costs_its_section_and_the_runtimes_next_ones(
    ctx_factory, stores, hung, sections, seconds
):
    run = Hangs(_stack_run(), hung)
    doc = metrics.collect(ctx_factory(run=run), disk_usage=_disk)
    assert {name for name in SECTIONS if doc[name] is None} == sections
    assert set(doc["unavailable"]) == sections
    for card in doc["unavailable"].values():
        assert card["code"] == "EMB-21"
        assert f"didn't answer within {seconds} seconds ({hung})" in card["summary"]
        assert "try again" in card["fix"]
    assert run.calls[-1][0].startswith(hung)  # nothing more was asked of a runtime that hangs

    run.hung = ()
    again = metrics.collect(ctx_factory(run=run), disk_usage=_disk)
    assert again["unavailable"] == {} and all(again[section] for section in sections)


def test_every_command_has_a_limit_and_takes_its_children_along(ctx_factory, stores):
    run = Hangs(_stack_run())
    metrics.collect(ctx_factory(run=run), disk_usage=_disk)
    limits = {" ".join(cmd.split()[:2]): limit for cmd, limit, _own in run.calls}
    assert limits == {"docker stats": 30, "docker inspect": 30, "docker info": 20,
                      "docker system": 120}  # fmt: skip
    assert all(own for _cmd, _limit, own in run.calls)


@pytest.mark.parametrize("hung", ["Qdrant", "ArangoDB"])
def test_a_store_that_hangs_costs_the_graph_only(ctx_factory, real_stores, monkeypatch, hung):
    wire = StoreWire(monkeypatch, hung)
    doc = metrics.collect(ctx_factory(run=_stack_run()), disk_usage=_disk)
    assert set(doc["unavailable"]) == {"graph"} and doc["graph"] is None
    assert doc["services"] and doc["volumes"] and doc["disk_free_bytes"] == 60
    card = doc["unavailable"]["graph"]
    assert (card["code"], card["summary"]) == ("EMB-31", f"{hung} didn't answer within 60 seconds.")
    service = {"Qdrant": "qdrant", "ArangoDB": "arango"}[hung]
    assert "try again" in card["fix"]
    assert card["fix_command"] == f"embeddington logs --service {service}"
    assert wire.asked.count((hung, 60)) == 1  # not once more for each of the library's tries

    wire.hung = set()
    again = metrics.collect(ctx_factory(run=_stack_run()), disk_usage=_disk)
    assert again["unavailable"] == {}
    assert [(g["points"], g["entities"], g["edges"]) for g in again["graph"]] == [(3, 2, 2)]


def test_a_slow_query_gets_two_minutes_and_its_card_says_so(ctx_factory, real_stores, monkeypatch):
    wire = StoreWire(monkeypatch)
    metrics.collect(ctx_factory(run=_stack_run()), disk_usage=_disk)
    assert {limit for store, limit in wire.asked if store == "ArangoDB"} == {60, 120}

    wire.hung = {"ArangoDB queries"}
    doc = metrics.collect(ctx_factory(run=_stack_run()), disk_usage=_disk)
    summary = doc["unavailable"]["graph"]["summary"]
    assert summary == "ArangoDB didn't answer within 120 seconds."
    assert wire.asked.count(("ArangoDB", 120)) == 3  # two before; after the first wait no more


def test_the_release_changes_keep_the_long_limits(ctx_factory, real_stores, monkeypatch):
    wire = StoreWire(monkeypatch)
    _endpoints, qdrant, arango = release_changes.connect_stores(ctx_factory())
    wire.asked.clear()  # the library asks Qdrant for its version first
    qdrant.point_count()
    arango.entity_count()
    assert set(wire.asked) == {("Qdrant", 300), ("ArangoDB", 1800)}


def test_a_program_that_ran_out_is_gone_and_so_is_what_it_started(
    ctx_factory, stores, tmp_path, monkeypatch
):
    note = tmp_path / "pid"
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    helper = f"trap '' TERM; echo $$ > {note}.new; mv {note}.new {note}; exec sleep 60"
    docker.write_text(f'#!/bin/sh\nsh -c "{helper.replace("$", chr(92) + "$")}" &\nwait\n')
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(docker.parent), prepend=os.pathsep)
    waiting = subprocess.Popen.communicate

    def communicate(self, *args, timeout=None, **how):
        assert timeout is not None, "it would hang for good"
        deadline = time.monotonic() + 10
        while not note.exists():
            assert time.monotonic() < deadline, "the helper never started"
            time.sleep(0.01)
        return waiting(self, *args, timeout=0.1, **how)

    monkeypatch.setattr(subprocess.Popen, "communicate", communicate)
    try:
        with pytest.raises(runner.TimeoutExpired):
            reading.Reading(ctx_factory(run=runner.run)).ctx.run(["docker", "stats"])
        deadline = time.monotonic() + 5
        with pytest.raises(ProcessLookupError):
            while time.monotonic() < deadline:
                os.kill(int(note.read_text()), 0)
                time.sleep(0.02)
    finally:
        with contextlib.suppress(ProcessLookupError, FileNotFoundError):
            os.kill(int(note.read_text()), signal.SIGKILL)


def test_wsl2_counts_the_windows_drive_and_asks_once(ctx_factory, stores, monkeypatch):
    """The app reads the metrics at every refresh, each time through a limited `run` of its own."""
    played, docker = small_drive(monkeypatch), _stack_run()

    def run(cmd, *, among=None, **how):
        return (played if cmd[0].endswith("powershell.exe") else docker)(cmd, **how)

    ctx = ctx_factory(run=run, platform="wsl2", env=ENV)
    assert metrics.collect(ctx)["disk_free_bytes"] == 2 * 2**30
    assert metrics.collect(ctx)["disk_free_bytes"] == 2 * 2**30
    assert len(played.calls) == 1


def test_a_windows_that_does_not_answer_leaves_linux_number(ctx_factory, stores, monkeypatch):
    small_drive(monkeypatch)
    run = Hangs(_stack_run(), "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
    doc = metrics.collect(ctx_factory(run=run, platform="wsl2", env=ENV))
    assert doc["disk_free_bytes"] == 900 * 2**30 and doc["unavailable"] == {}
