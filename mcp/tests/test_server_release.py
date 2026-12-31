"""Tool-level release scoping (issue #154): vector + KG lanes, fail-loud current.

Also (issue #179): which release an unfiltered call searched, the newest release the
install doesn't hold, the single-release feed's retirement, half-added releases, and the
legacy-releases setting re-read from mcp/.env while the server runs.
"""

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import server as srv


async def _noop(*a, **k):
    return None


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Two releases present, no declaration, mocked clients."""
    embed = AsyncMock()
    embed.embed = AsyncMock(return_value=[0.1] * 4)
    qdrant = AsyncMock()
    qdrant.search = AsyncMock(
        return_value=[{"id": "1", "score": 0.9, "text": "t", "source": "s", "metadata": {}}]
    )
    qdrant.release_names = AsyncMock(return_value=["australia", "brazil"])
    arango = MagicMock()
    arango.find_entities = MagicMock(return_value=[])
    arango.neighbors = MagicMock(return_value={"nodes": [], "edges": [], "fetched": 0})
    arango.count_edges = MagicMock(return_value=0)
    arango.shortest_path = MagicMock(return_value=None)
    monkeypatch.setattr(srv, "_get_embed", lambda *a, **k: embed)
    monkeypatch.setattr(srv, "_get_qdrant", lambda *a, **k: qdrant)
    monkeypatch.setattr(srv, "_get_arango", lambda *a, **k: arango)
    monkeypatch.setattr(srv, "_maybe_reprobe", _noop)
    monkeypatch.setattr(srv, "_lexical_status", "ready")
    monkeypatch.setattr(srv.config, "DEFAULT_RELEASE", None)
    monkeypatch.setattr(srv.config, "CURRENT_RELEASE_FILE", tmp_path / "current_release")
    srv._release_present_cache.clear()
    return qdrant, arango, tmp_path / "current_release"


def _declare(path, name):
    path.write_text(name + "\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_default_uses_declared_current_on_every_vector_lane(world):
    qdrant, _, f = world
    _declare(f, "australia")
    out = await srv.vector_search(query="sys_id business rule")
    assert out["release_applied"] == "australia" and out["release_source"] == "manifest"
    assert qdrant.search.await_args_list
    assert all(c.kwargs.get("release") == "australia" for c in qdrant.search.await_args_list)


@pytest.mark.asyncio
async def test_explicit_release_beats_declared(world):
    qdrant, _, f = world
    _declare(f, "australia")
    out = await srv.vector_search(query="q", release="brazil")
    assert out["release_applied"] == "brazil"
    assert all(c.kwargs.get("release") == "brazil" for c in qdrant.search.await_args_list)


@pytest.mark.asyncio
async def test_all_adds_no_release_condition(world):
    qdrant, _, f = world
    _declare(f, "australia")
    out = await srv.vector_search(query="q", release="all")
    assert out["release_applied"] == "all"
    assert all("release" not in c.kwargs for c in qdrant.search.await_args_list)


@pytest.mark.asyncio
async def test_unknown_release_warns_listing_present_and_does_not_raise(world):
    out = await srv.vector_search(query="q", release="zzz")
    assert "Releases present: australia, brazil" in " ".join(out["warnings"])


@pytest.mark.asyncio
async def test_several_releases_and_no_declaration_fails_loudly_on_every_tool(world):
    _, arango, _ = world
    v = await srv.vector_search(query="q")
    assert v["results"] == [] and "release=" in v["error"]
    e = await srv.enrich(query="q", entity_hints=["x"])
    assert "release" in e["errors"] and e["vector_chunks"] == []
    k = await srv.kg_find_entities(text="x")
    assert "error" in k
    n = await srv.kg_neighbors(entity_id="entities/1")
    assert "error" in n
    p = await srv.kg_path(from_id="a/1", to_id="a/2")
    assert "error" in p
    arango.find_entities.assert_not_called()


@pytest.mark.asyncio
async def test_env_all_keeps_the_cross_release_default(world, monkeypatch):
    """The maintainer's local instance: release=None still spans releases."""
    qdrant, arango, f = world
    _declare(f, "australia")
    monkeypatch.setattr(srv.config, "DEFAULT_RELEASE", "all")
    out = await srv.vector_search(query="q")
    assert out["release_applied"] == "all" and out["release_source"] == "env"
    assert all("release" not in c.kwargs for c in qdrant.search.await_args_list)
    await srv.kg_find_entities(text="x")
    assert "release" not in arango.find_entities.call_args.kwargs


@pytest.mark.asyncio
async def test_sole_release_needs_no_declaration(world):
    qdrant, _, _ = world
    qdrant.release_names = AsyncMock(return_value=["australia"])
    out = await srv.vector_search(query="q")
    assert (out["release_applied"], out["release_source"]) == ("australia", "sole-release")


@pytest.mark.asyncio
async def test_kg_tools_receive_the_release(world):
    _, arango, f = world
    _declare(f, "brazil")
    await srv.kg_find_entities(text="x")
    assert arango.find_entities.call_args.kwargs["release"] == "brazil"
    await srv.kg_neighbors(entity_id="entities/1", types=["USES"])
    assert arango.neighbors.call_args.kwargs["release"] == "brazil"
    assert arango.count_edges.call_args.kwargs["release"] == "brazil"
    await srv.kg_path(from_id="a/1", to_id="a/2")
    assert arango.shortest_path.call_args.kwargs["release"] == "brazil"


@pytest.mark.asyncio
async def test_enrich_reports_release_and_lanes(world):
    _, arango, f = world
    _declare(f, "brazil")
    arango.find_entities = MagicMock(return_value=[])
    out = await srv.enrich(query="q", entity_hints=["x"])
    assert out["release_applied"] == "brazil" and out["release_lanes"] == ["vector", "kg"]
    assert arango.find_entities.call_args.kwargs["release"] == "brazil"


@pytest.mark.asyncio
async def test_non_release_collection_is_inert(world, monkeypatch):
    qdrant, _, _ = world
    monkeypatch.setitem(srv.config.ALLOWED_QDRANT_COLLECTIONS, "extra", "technology")
    out = await srv.vector_search(query="q", collection="extra", release="brazil")
    assert "release_applied" not in out and out["warnings"] == []
    assert all("release" not in c.kwargs for c in qdrant.search.await_args_list)
    qdrant.release_names.assert_not_called()


@pytest.mark.asyncio
async def test_discovery_failure_never_guesses_a_release(world):
    qdrant, _, _ = world
    qdrant.release_names = AsyncMock(side_effect=RuntimeError("boom"))
    out = await srv.vector_search(query="q")
    assert out["results"] == [] and "cannot determine the current release" in out["error"]


@pytest.mark.asyncio
async def test_release_axis_follows_a_renamed_default_collection(world, monkeypatch):
    """Prod serves `technology_v2`: scoping must apply there, not only to 'technology'."""
    qdrant, arango, f = world
    _declare(f, "brazil")
    monkeypatch.setitem(srv.config.ALLOWED_QDRANT_COLLECTIONS, "technology_v2", "technology")
    monkeypatch.setattr(srv.config, "DEFAULT_QDRANT_COLLECTION", "technology_v2")
    monkeypatch.setattr(srv.config, "RELEASE_AXIS_COLLECTIONS", frozenset({"technology_v2"}))
    out = await srv.vector_search(query="q")
    assert out["release_applied"] == "brazil"
    assert all(c.kwargs.get("release") == "brazil" for c in qdrant.search.await_args_list)
    await srv.kg_find_entities(text="x")
    assert arango.find_entities.call_args.kwargs["release"] == "brazil"


def test_default_collection_is_on_the_release_axis_and_env_extends_it(monkeypatch):
    import importlib

    monkeypatch.setenv("EMBEDDINGTON_RELEASE_COLLECTIONS", " extra_a , extra_b ")
    cfg = importlib.reload(srv.config)
    try:
        assert cfg.DEFAULT_QDRANT_COLLECTION in cfg.RELEASE_AXIS_COLLECTIONS
        assert {"extra_a", "extra_b"} <= cfg.RELEASE_AXIS_COLLECTIONS
    finally:
        monkeypatch.delenv("EMBEDDINGTON_RELEASE_COLLECTIONS")
        importlib.reload(cfg)


# --- Which release an unfiltered search used, and when the feed retires (issue #179) -------

RELEASE_TOOLS = ("vector_search", "enrich", "kg_find_entities", "kg_neighbors", "kg_path")
ALL_TOOLS = RELEASE_TOOLS + ("kg_get_entity", "kg_schema", "embeddington_status")
NEWEST = "This install doesn't hold brazil, the newest release; searched australia."
RETIRING_2099 = (
    "This install follows the single-release feed, which stops updating on 2099-01-01. "
    "Run `embeddington releases migrate` to move to per-release feeds."
)


async def _call(tool, **kw):
    """Call ``tool`` with the arguments every test here uses (release omitted unless given)."""
    args = {
        "vector_search": {"query": "q"},
        "enrich": {"query": "q", "entity_hints": ["x"]},
        "kg_find_entities": {"text": "x"},
        "kg_neighbors": {"entity_id": "entities/1"},
        "kg_path": {"from_id": "a/1", "to_id": "a/2"},
        "kg_get_entity": {"entity_id": "entities/1"},
        "kg_schema": {},
        "embeddington_status": {},
    }[tool]
    return await getattr(srv, tool)(**args, **kw)


def _notes(out, needle):
    """The response's warnings that contain ``needle``."""
    return [w for w in out.get("warnings") or [] if needle in w]


@pytest.fixture
def install(world, monkeypatch, tmp_path):
    """An installer-managed clone whose state dir is ``tmp_path`` (world's current_release)."""
    qdrant, arango, current = world
    # Fresh dicts per call, as the real client returns them.
    arango.get_entity = MagicMock(side_effect=lambda _id: {"_id": _id, "name": "x"})
    arango.schema = MagicMock(side_effect=lambda: {"entity_types": [], "predicates": []})
    for attr, path in (
        ("STATE_DIR", tmp_path),
        ("NEWEST_RELEASE_FILE", tmp_path / "newest_release"),
        ("OFFERED_RELEASES_FILE", tmp_path / "releases" / "offered.json"),
        ("LEGACY_RETIRES_ON_FILE", tmp_path / "legacy_retires_on"),
    ):
        monkeypatch.setattr(srv.config, attr, path)
    monkeypatch.setattr(srv, "_consumer_managed", lambda: True)
    monkeypatch.setattr(srv, "_mode", "full")
    return SimpleNamespace(
        qdrant=qdrant,
        arango=arango,
        current=current,
        newest=tmp_path / "newest_release",
        retires_on=tmp_path / "legacy_retires_on",
        state=tmp_path,
    )


def _hold(state_dir, *names):
    """Write a release state holding ``names``, in the consumer's state.json format."""
    held = {
        n: {"name": n, "mode": "follow-current", "cursor": "c0", "last_update": None} for n in names
    }
    doc = {
        "schema": 1,
        "default_release": "current",
        "held": held,
        "migrated_at": "2026-12-01T00:00:00Z",
        "migrate_backup": "migrate-20261201",
        "undo_started": None,
    }
    (state_dir / "releases").mkdir(parents=True, exist_ok=True)
    (state_dir / "releases" / "state.json").write_text(json.dumps(doc), encoding="utf-8")


def _add_marker(state_dir, name):
    """The marker an add leaves while it runs (no ``op``)."""
    (state_dir / "releases").mkdir(parents=True, exist_ok=True)
    (state_dir / "releases" / f"{name}.restoring").write_text(
        json.dumps({"release": name, "started_at": "2026-12-01T00:00:00Z"}) + "\n"
    )


def _drop_marker(state_dir, name):
    """The marker a drop leaves while it runs."""
    (state_dir / "releases").mkdir(parents=True, exist_ok=True)
    (state_dir / "releases" / f"{name}.restoring").write_text(
        json.dumps({"op": "drop", "release": name, "started_at": "2026-12-01T00:00:00Z"}) + "\n"
    )


# Unfiltered calls whose source is the manifest say when the newest release isn't held.


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", RELEASE_TOOLS)
async def test_an_unfiltered_call_says_the_install_does_not_hold_the_newest_release(install, tool):
    install.qdrant.release_names = AsyncMock(return_value=["australia"])
    _declare(install.current, "australia")
    install.newest.write_text("brazil\n")
    out = await _call(tool)
    assert (out["release_applied"], out["release_source"]) == ("australia", "manifest")
    assert out["warnings"].count(NEWEST) == 1
    assert len(_notes(out, "newest release")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", RELEASE_TOOLS)
async def test_no_newest_warning_when_the_install_holds_the_newest_release(install, tool):
    """A user who chose australia as the default while holding brazil hears nothing."""
    _declare(install.current, "australia")
    install.newest.write_text("brazil\n")
    out = await _call(tool)
    assert out["release_applied"] == "australia"
    assert _notes(out, "newest release") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", RELEASE_TOOLS)
async def test_no_newest_warning_on_a_filtered_call(install, tool):
    install.qdrant.release_names = AsyncMock(return_value=["australia"])
    _declare(install.current, "australia")
    install.newest.write_text("brazil\n")
    for release in ("australia", "all"):
        out = await _call(tool, release=release)
        assert out["release_source"] == "explicit"
        assert _notes(out, "newest release") == []


@pytest.mark.asyncio
async def test_no_newest_warning_when_the_default_comes_from_the_env_override(install, monkeypatch):
    install.qdrant.release_names = AsyncMock(return_value=["australia"])
    _declare(install.current, "australia")
    install.newest.write_text("brazil\n")
    monkeypatch.setattr(srv.config, "DEFAULT_RELEASE", "australia")
    out = await srv.vector_search(query="q")
    assert out["release_source"] == "env"
    assert _notes(out, "newest release") == []


@pytest.mark.asyncio
async def test_no_newest_warning_for_a_sole_release_default(install):
    """No current_release saved: the sole release present is used, not the manifest's."""
    install.qdrant.release_names = AsyncMock(return_value=["australia"])
    install.newest.write_text("brazil\n")
    out = await srv.vector_search(query="q")
    assert out["release_source"] == "sole-release"
    assert _notes(out, "newest release") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, "", "\n"])
async def test_no_newest_warning_without_a_newest_release(install, content):
    install.qdrant.release_names = AsyncMock(return_value=["australia"])
    _declare(install.current, "australia")
    if content is not None:
        install.newest.write_text(content)
    out = await srv.vector_search(query="q")
    assert out["release_source"] == "manifest"
    assert _notes(out, "newest release") == []


@pytest.mark.asyncio
async def test_the_newest_release_is_read_on_every_call(install):
    install.qdrant.release_names = AsyncMock(return_value=["australia"])
    _declare(install.current, "australia")
    assert _notes(await srv.vector_search(query="q"), "newest release") == []
    install.newest.write_text("brazil\n")
    assert (await srv.vector_search(query="q"))["warnings"].count(NEWEST) == 1
    install.newest.write_text("australia\n")
    assert _notes(await srv.vector_search(query="q"), "newest release") == []


@pytest.mark.asyncio
async def test_a_failed_release_lookup_drops_the_newest_warning_not_the_call(install):
    """The default is declared, so the call itself never needs the release list."""
    install.qdrant.release_names = AsyncMock(side_effect=RuntimeError("facet down"))
    _declare(install.current, "australia")
    install.newest.write_text("brazil\n")
    out = await srv.vector_search(query="q")
    assert out["release_applied"] == "australia" and "error" not in out
    assert out["count"] == 1
    assert _notes(out, "newest release") == []


@pytest.mark.asyncio
async def test_no_newest_warning_for_a_deployment_the_installer_does_not_manage(
    install, monkeypatch
):
    """The state dir belongs to the installer's clone, not to a hand-pointed deployment."""
    monkeypatch.setattr(srv, "_consumer_managed", lambda: False)
    install.qdrant.release_names = AsyncMock(return_value=["australia"])
    _declare(install.current, "australia")
    install.newest.write_text("brazil\n")
    out = await srv.vector_search(query="q")
    assert out["release_source"] == "manifest"
    assert _notes(out, "newest release") == []


# Legacy installs hear on every response when their feed retires (R95: and hold no releases).


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ALL_TOOLS)
async def test_a_legacy_install_hears_when_its_feed_retires_on_every_tool(install, tool):
    _declare(install.current, "brazil")
    install.retires_on.write_text("2099-01-01\n")
    out = await _call(tool)
    assert out["warnings"].count(RETIRING_2099) == 1
    assert len(_notes(out, "releases migrate")) == 1


@pytest.mark.asyncio
async def test_a_retired_feed_is_reported_as_stopped(install):
    _declare(install.current, "brazil")
    install.retires_on.write_text("2000-01-01\n")
    out = await srv.kg_schema()
    assert out["warnings"] == [
        "This install follows the single-release feed, which stopped updating on 2000-01-01. "
        "Run `embeddington releases migrate` to move to per-release feeds."
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ALL_TOOLS)
async def test_no_retirement_warning_on_an_install_that_holds_releases(install, tool):
    """R95: the retires-on file can outlive a migrate; holding a release means migrated."""
    _declare(install.current, "brazil")
    _hold(install.state, "brazil")
    install.retires_on.write_text("2099-01-01\n")
    out = await _call(tool)
    assert _notes(out, "single-release feed") == []


@pytest.mark.asyncio
async def test_no_retirement_warning_while_the_release_state_holds_nothing(install):
    """R99: a migrate that saved its state but holds nothing yet is a release install."""
    _declare(install.current, "brazil")
    _hold(install.state)
    install.retires_on.write_text("2099-01-01\n")
    assert "warnings" not in await srv.kg_schema()
    assert _notes(await srv.vector_search(query="q"), "single-release feed") == []
    assert "legacy_feed_retires_on" not in await srv.embeddington_status()


# The doctor's view of each state dir, computed by installer/state.py in its own process:
# inside this one, mcp/qdrant_client.py shadows the qdrant_client package the installer needs.
_DOCTOR_VIEW = """
import json, sys
from installer import state
out = {}
for folder in sys.argv[2:]:
    fields = state._release_fields({"EMBEDDINGTON_HOME": folder}, sys.argv[1])
    out[folder] = None if fields.get("release_install") else fields.get("retires_on")
print(json.dumps(out))
"""


def test_the_retirement_line_follows_the_doctors_legacy_rule(tmp_path, monkeypatch):
    """R99: the line shows exactly when the doctor's feed row would (installer/state.py)."""
    monkeypatch.setattr(srv, "_consumer_managed", lambda: True)
    held = tmp_path / "held"
    _hold(held, "brazil")
    empty = tmp_path / "empty"
    _hold(empty)
    damaged = tmp_path / "damaged"
    (damaged / "releases").mkdir(parents=True)
    (damaged / "releases" / "state.json").write_text("{not json")
    moving = tmp_path / "moving"  # a migrate that stopped before it removed the cursor
    _hold(moving, "brazil")
    bare = tmp_path / "bare"  # nothing installed
    undated = tmp_path / "undated"  # an install whose feed names no date
    folders = [tmp_path / "legacy", held, empty, damaged, moving, bare, undated]
    for folder in folders:
        folder.mkdir(parents=True, exist_ok=True)
        if folder not in (moving, bare, undated):
            (folder / "legacy_retires_on").write_text("2099-01-01\n")
        if folder in (moving, undated):
            (folder / ".cursor").write_text("c0ffee\n")
    repo = Path(srv.__file__).resolve().parents[1]
    run = subprocess.run(
        [sys.executable, "-c", _DOCTOR_VIEW, str(tmp_path), *map(str, folders)],
        cwd=repo,
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "PYTHONPATH": str(repo)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    if run.returncode and "ModuleNotFoundError" in run.stderr:
        pytest.skip(f"installer is not importable here: {run.stderr.strip().splitlines()[-1]}")
    assert run.returncode == 0, run.stderr
    doctor = json.loads(run.stdout)
    seen = {}
    for folder in folders:
        monkeypatch.setattr(srv.config, "STATE_DIR", folder)
        monkeypatch.setattr(srv.config, "LEGACY_RETIRES_ON_FILE", folder / "legacy_retires_on")
        assert srv._legacy_feed_retires_on() == doctor[str(folder)], folder.name
        seen[folder.name] = doctor[str(folder)]
    assert seen == {
        "legacy": "2099-01-01",
        "held": None,
        "empty": None,
        "damaged": None,
        "moving": None,
        "bare": None,
        "undated": "2027-03-10",
    }


@pytest.mark.asyncio
async def test_no_retirement_warning_when_the_release_state_is_damaged(install):
    """Damaged state is a release install's (only a migrate writes it), as the doctor reads it."""
    _declare(install.current, "brazil")
    (install.state / "releases").mkdir(parents=True, exist_ok=True)
    (install.state / "releases" / "state.json").write_text("{not json")
    install.retires_on.write_text("2099-01-01\n")
    assert "warnings" not in await srv.kg_schema()


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, "", "\n"])
async def test_no_retirement_warning_without_a_date_or_a_cursor(install, content):
    _declare(install.current, "brazil")
    if content is not None:
        install.retires_on.write_text(content)
    out = await srv.kg_schema()
    assert "warnings" not in out
    assert out == {"entity_types": [], "predicates": [], "kg_schema": srv.config.KG_SCHEMA}


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, "", "\n"])
async def test_an_install_whose_feed_names_no_date_hears_the_built_in_one(install, content):
    """Issue 208. The wording depends on today, so only the date is asserted."""
    _declare(install.current, "brazil")
    (install.state / ".cursor").write_text("c0ffee\n")
    if content is not None:
        install.retires_on.write_text(content)
    assert len(_notes(await srv.kg_schema(), "updating on 2027-03-10.")) == 1
    status = await srv.embeddington_status()
    assert status["legacy_feed_retires_on"] == "2027-03-10"


@pytest.mark.asyncio
async def test_the_feeds_own_date_wins_over_the_built_in_one(install):
    _declare(install.current, "brazil")
    (install.state / ".cursor").write_text("c0ffee\n")
    install.retires_on.write_text("2099-01-01\n")
    assert (await srv.kg_schema())["warnings"] == [RETIRING_2099]


@pytest.mark.asyncio
async def test_the_retirement_date_is_read_on_every_call(install):
    _declare(install.current, "brazil")
    assert "warnings" not in await srv.kg_schema()
    install.retires_on.write_text("2099-01-01\n")
    assert (await srv.kg_schema())["warnings"] == [RETIRING_2099]
    install.retires_on.unlink()
    assert "warnings" not in await srv.kg_schema()


@pytest.mark.asyncio
async def test_no_retirement_warning_for_a_deployment_the_installer_does_not_manage(
    install, monkeypatch
):
    monkeypatch.setattr(srv, "_consumer_managed", lambda: False)
    install.retires_on.write_text("2099-01-01\n")
    assert "warnings" not in await srv.kg_schema()


# M7 / R96: a release not held whose ADD left its marker is never present nor a facet.


@pytest.mark.asyncio
async def test_a_half_added_release_is_not_listed_as_present(install):
    _hold(install.state, "brazil")
    _add_marker(install.state, "australia")
    out = await srv.vector_search(query="q", release="zzz")
    assert _notes(out, "Releases present:") == [
        "unknown release 'zzz': no results. Releases present: brazil"
    ]


@pytest.mark.asyncio
async def test_a_half_added_release_never_makes_the_default_ambiguous(install):
    """Without the hiding, two releases present and none declared would fail loudly."""
    _hold(install.state, "brazil")
    _add_marker(install.state, "australia")
    out = await srv.vector_search(query="q")
    assert (out["release_applied"], out["release_source"]) == ("brazil", "sole-release")


@pytest.mark.asyncio
async def test_an_unreadable_marker_counts_as_a_half_add(install):
    _hold(install.state, "brazil")
    (install.state / "releases" / "australia.restoring").write_text("{torn")
    out = await srv.vector_search(query="q", release="zzz")
    assert _notes(out, "Releases present:") == [
        "unknown release 'zzz': no results. Releases present: brazil"
    ]


@pytest.mark.asyncio
async def test_a_drop_marker_on_a_release_not_held_hides_nothing(install):
    """R67/R96: a drop saves the state only once the release is gone from both stores."""
    _hold(install.state, "brazil")
    _drop_marker(install.state, "australia")
    out = await srv.vector_search(query="q", release="zzz")
    assert _notes(out, "Releases present:") == [
        "unknown release 'zzz': no results. Releases present: australia, brazil"
    ]


@pytest.mark.asyncio
async def test_a_held_release_with_an_add_marker_stays_present(install):
    """A killed re-add of a held release is reported by the update, never hidden here."""
    _hold(install.state, "australia", "brazil")
    _add_marker(install.state, "australia")
    out = await srv.vector_search(query="q", release="zzz")
    assert _notes(out, "Releases present:") == [
        "unknown release 'zzz': no results. Releases present: australia, brazil"
    ]


@pytest.mark.asyncio
async def test_a_damaged_release_state_hides_nothing(install):
    """Which releases are held is unknown, so no marker can be called a half add."""
    (install.state / "releases").mkdir(parents=True, exist_ok=True)
    (install.state / "releases" / "state.json").write_text("{not json")
    _add_marker(install.state, "australia")
    out = await srv.vector_search(query="q", release="zzz")
    assert _notes(out, "Releases present:") == [
        "unknown release 'zzz': no results. Releases present: australia, brazil"
    ]


@pytest.mark.asyncio
async def test_markers_hide_nothing_for_a_deployment_the_installer_does_not_manage(
    install, monkeypatch
):
    monkeypatch.setattr(srv, "_consumer_managed", lambda: False)
    _hold(install.state, "brazil")
    _add_marker(install.state, "australia")
    out = await srv.vector_search(query="q", release="zzz")
    assert _notes(out, "Releases present:") == [
        "unknown release 'zzz': no results. Releases present: australia, brazil"
    ]


@pytest.mark.asyncio
async def test_a_deployment_the_installer_does_not_manage_gets_none_of_the_install_notes(
    install, monkeypatch
):
    """R98 (1): every new state-dir read is gated, so its files change nothing there."""
    monkeypatch.setattr(srv, "_consumer_managed", lambda: False)
    install.qdrant.release_names = AsyncMock(return_value=["australia", "brazil"])
    _declare(install.current, "australia")
    install.newest.write_text("tokyo\n")
    (install.state / "releases").mkdir(parents=True, exist_ok=True)
    (install.state / "releases" / "offered.json").write_text(
        json.dumps([{"name": "tokyo", "label": "Tokyo", "status": "current", "held": False}])
    )
    install.retires_on.write_text("2099-01-01\n")  # no state.json: shaped like a legacy install
    _add_marker(install.state, "brazil")
    for tool in ALL_TOOLS:
        out = await _call(tool)
        for note in ("newest release", "single-release feed", "EMBEDDINGTON_LEGACY_RELEASES"):
            assert _notes(out, note) == [], (tool, note)
    status = await srv.embeddington_status()
    assert "releases" not in status and "legacy_feed_retires_on" not in status
    out = await srv.vector_search(query="q", release="zzz")  # the marker hides nothing
    assert _notes(out, "Releases present:") == [
        "unknown release 'zzz': no results. Releases present: australia, brazil"
    ]


def _finds_brazil(kw):
    """Whether a store holding only brazil's data answers a call with these kwargs.

    Like the real stores: a filter on brazil finds it, and so does no filter at all (a
    ``release`` of None, or none passed), which searches every release's data.
    """
    return kw.get("release") in ("brazil", None)


def _only_brazil_has_data(install):
    """Clients whose data is all in release ``brazil`` (half-added or held)."""
    chunk = {"id": "b1", "score": 0.9, "text": "brazil-only", "source": "s", "metadata": {}}
    install.qdrant.search = AsyncMock(
        side_effect=lambda *a, **kw: [dict(chunk)] if _finds_brazil(kw) else []
    )
    entity = {"_id": "entities/b", "name": "brazil-only"}
    install.arango.find_entities = MagicMock(
        side_effect=lambda *a, **kw: [dict(entity)] if _finds_brazil(kw) else []
    )


def _store_calls(install):
    """Every call the tool made to a store client that searches by release."""
    return [
        *install.qdrant.search.call_args_list,
        *install.arango.find_entities.call_args_list,
        *install.arango.neighbors.call_args_list,
        *install.arango.count_edges.call_args_list,
        *install.arango.shortest_path.call_args_list,
    ]


def _forget_calls(install):
    """Clear the store clients' call records, keeping what they answer."""
    for mock in (
        install.qdrant.search,
        install.arango.find_entities,
        install.arango.neighbors,
        install.arango.count_edges,
        install.arango.shortest_path,
    ):
        mock.reset_mock()


def _withheld_filters_only(install):
    """Every store call filtered on ``""``: none unfiltered (None or no ``release``)."""
    calls = _store_calls(install)
    assert calls, "the tool never asked a store"
    assert [c.kwargs.get("release", "<none passed>") for c in calls] == [""] * len(calls)


def _release_filters(install):
    """Every ``release`` filter the call handed to a store client."""
    return [c.kwargs["release"] for c in _store_calls(install) if "release" in c.kwargs]


def _as_named(out, name):
    """``out`` as JSON with the release name the caller passed replaced by ``name``."""
    return json.dumps(out, sort_keys=True, default=str).replace("zzz", name)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", RELEASE_TOOLS)
async def test_a_half_added_release_named_by_the_caller_is_searched_like_a_missing_one(
    install, tool
):
    """R100: no results, the usual not-present warning, and nothing from its partial data."""
    _only_brazil_has_data(install)
    _hold(install.state, "australia")
    _add_marker(install.state, "brazil")
    missing = await _call(tool, release="zzz")
    _forget_calls(install)
    out = await _call(tool, release="brazil")
    _withheld_filters_only(install)
    assert _notes(out, "Releases present:") == [
        "unknown release 'brazil': no results. Releases present: australia"
    ]
    assert (out["release_applied"], out["release_source"]) == ("brazil", "explicit")
    assert _as_named(out, "brazil") == _as_named(missing, "brazil")
    assert "brazil-only" not in json.dumps(out, default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["vector_search", "kg_find_entities"])
async def test_a_release_whose_add_finished_is_searched_by_name(install, tool):
    """The control for the test above: the same clients do return brazil's data once held."""
    _only_brazil_has_data(install)
    _hold(install.state, "australia", "brazil")
    out = await _call(tool, release="brazil")
    assert _release_filters(install) == ["brazil"]
    assert "brazil-only" in json.dumps(out, default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["vector_search", "kg_find_entities"])
async def test_the_fake_stores_answer_an_unfiltered_call_with_every_release(install, tool):
    """The fakes above behave like real stores: no release filter finds brazil's data."""
    _only_brazil_has_data(install)
    _hold(install.state, "australia")
    _add_marker(install.state, "brazil")
    out = await _call(tool, release="all")
    assert _store_calls(install) and _release_filters(install) == []
    assert "brazil-only" in json.dumps(out, default=str)


@pytest.mark.asyncio
async def test_a_default_release_override_naming_a_half_added_release_finds_nothing(
    install, monkeypatch
):
    """The env override can name a half-added release too; its partial data stays out."""
    monkeypatch.setattr(srv.config, "DEFAULT_RELEASE", "brazil")
    _only_brazil_has_data(install)
    _hold(install.state, "australia")
    _add_marker(install.state, "brazil")
    out = await srv.vector_search(query="q")
    assert (out["release_applied"], out["release_source"]) == ("brazil", "env")
    _withheld_filters_only(install)
    assert out["count"] == 0


@pytest.mark.asyncio
async def test_the_newest_warning_counts_a_half_added_newest_release_as_not_held(install):
    _hold(install.state, "australia")
    _add_marker(install.state, "brazil")
    _declare(install.current, "australia")
    install.newest.write_text("brazil\n")
    out = await srv.vector_search(query="q")
    assert out["warnings"].count(NEWEST) == 1


@pytest.mark.asyncio
async def test_half_added_releases_are_hidden_without_the_consumer_package(install, monkeypatch):
    """The server's own venv can't import consumer.releases.state; the hiding must not need it."""
    monkeypatch.setattr(srv, "_import_from_repo", lambda module: None)
    _hold(install.state, "brazil")
    _add_marker(install.state, "australia")
    out = await srv.vector_search(query="q", release="zzz")
    assert _notes(out, "Releases present:") == [
        "unknown release 'zzz': no results. Releases present: brazil"
    ]


def _scenarios(root, state_mod):
    """Release-state dirs covering every rule the two readers must agree on."""

    def held_state(*names):
        return state_mod.ReleaseState(
            held={n: state_mod.HeldRelease(n, "follow-current", cursor="c0") for n in names}
        )

    legacy = root / "legacy"
    _add_marker(legacy, "australia")
    _drop_marker(legacy, "brazil")

    mixed = root / "mixed"
    state_mod.save(mixed, held_state("brazil"))
    _add_marker(mixed, "australia")
    _add_marker(mixed, "brazil")  # a held release's: the update reports it
    _drop_marker(mixed, "zurich")
    (mixed / "releases" / "tokyo.restoring").write_text("{torn")
    (mixed / "releases" / "Not_A_Name.restoring").write_text("{}")
    (mixed / "releases" / "yokohama.restoring").mkdir()

    migrating = root / "migrating"
    state_mod.save(migrating, held_state())
    _add_marker(migrating, "brazil")

    damaged = root / "damaged"
    (damaged / "releases").mkdir(parents=True)
    (damaged / "releases" / "state.json").write_text("{not json")
    _add_marker(damaged, "australia")

    future = root / "future"
    (future / "releases").mkdir(parents=True)
    (future / "releases" / "state.json").write_text(json.dumps({"schema": 2, "held": {}}))

    # Hand-written state.json shapes (the consumer never saves these), each beside an add
    # marker, so a reader that wrongly accepts or rejects one shows in the partial list.
    entry = {"name": "brazil", "mode": "pinned"}
    raw = {
        "no-held": {"schema": 1},
        "held-entry-not-object": {"schema": 1, "held": {"brazil": "follow-current"}},
        "held-entry-lacks-name": {"schema": 1, "held": {"brazil": {"mode": "pinned"}}},
        "held-entry-lacks-mode": {"schema": 1, "held": {"brazil": {"name": "brazil"}}},
        "bool-schema": {"schema": True, "held": {}},
        "held-not-object": {"schema": 1, "held": ["brazil"]},
        "not-an-object": [1],
        "name-differs-from-key": {"schema": 1, "held": {"brazil": {**entry, "name": "chile"}}},
        "unknown-mode": {"schema": 1, "held": {"brazil": {**entry, "mode": "sometimes"}}},
        "invalid-key": {"schema": 1, "held": {"Brazil": {**entry, "name": "Brazil"}}},
        "default-not-held": {"schema": 1, "held": {}, "default_release": "brazil"},
        "default-held": {"schema": 1, "held": {"brazil": entry}, "default_release": "brazil"},
        "undo-not-a-time": {"schema": 1, "held": {}, "undo_started": 5},
    }
    shaped = []
    for name, doc in raw.items():
        folder = root / name
        (folder / "releases").mkdir(parents=True)
        (folder / "releases" / "state.json").write_text(json.dumps(doc))
        _add_marker(folder, "australia")
        shaped.append(folder)
    return [legacy, mixed, migrating, damaged, future, *shaped]


def test_the_mcp_reads_the_release_state_as_the_consumer_does(tmp_path, monkeypatch):
    """The stdlib reader in server.py and consumer.releases.state agree on every rule."""
    state_mod = srv._import_from_repo("consumer.releases.state")
    if state_mod is None:
        pytest.skip("consumer is not importable here: no consumer package beside the server")
    monkeypatch.setattr(srv, "_consumer_managed", lambda: True)
    consumer, mcp = {}, {}
    for folder in _scenarios(tmp_path, state_mod):
        try:
            loaded = state_mod.load(folder)
        except state_mod.ReleaseStateError:
            consumer[folder.name] = ("unreadable", [])  # unknown holdings: hide nothing
        else:
            held = None if loaded is None else sorted(loaded.held)
            consumer[folder.name] = (held, state_mod.partial_releases_not_held(folder, loaded))
        monkeypatch.setattr(srv.config, "STATE_DIR", folder)
        try:
            mcp_held = srv._held_releases()
        except srv._ReleaseStateUnreadable:
            mcp[folder.name] = ("unreadable", srv._partial_releases())
        else:
            held = None if mcp_held is None else sorted(mcp_held)
            mcp[folder.name] = (held, srv._partial_releases())
    assert mcp == consumer
    assert consumer == {
        "legacy": (None, ["australia"]),
        "mixed": (["brazil"], ["australia", "tokyo"]),
        "migrating": ([], ["brazil"]),
        "damaged": ("unreadable", []),
        "future": ("unreadable", []),
        "no-held": ([], ["australia"]),
        "held-entry-not-object": ("unreadable", []),
        "held-entry-lacks-name": ("unreadable", []),
        "held-entry-lacks-mode": ("unreadable", []),
        "bool-schema": ("unreadable", []),
        "held-not-object": ("unreadable", []),
        "not-an-object": ("unreadable", []),
        "name-differs-from-key": ("unreadable", []),
        "unknown-mode": ("unreadable", []),
        "invalid-key": ("unreadable", []),
        "default-not-held": ("unreadable", []),
        "default-held": (["brazil"], ["australia"]),
        "undo-not-a-time": ("unreadable", []),
    }


# conftest isolation: a test that rescopes the legacy releases leaves nothing behind. These
# two run in file order: the first changes the setting the way a tool call does (a plain
# assignment, as _refresh_legacy_releases makes), the second must still see the default.
def test_a_legacy_releases_rescope_in_one_test_part_1_changes_the_setting(tmp_path, monkeypatch):
    env_file = tmp_path / "rescope.env"
    env_file.write_text("EMBEDDINGTON_LEGACY_RELEASES=\n")
    monkeypatch.setattr(srv, "_ENV_PATH", env_file)
    monkeypatch.setattr(srv, "_LEGACY_RELEASES_FROM_PROCESS_ENV", False)
    assert srv._refresh_legacy_releases() is None
    assert srv.config.LEGACY_PUBLIC_RELEASES == frozenset()


def test_a_legacy_releases_rescope_in_one_test_part_2_does_not_leak(tmp_path):
    """Every test starts from the unset default and never reads the real mcp/.env."""
    assert srv.config.LEGACY_PUBLIC_RELEASES == frozenset({"zurich"})
    assert srv._ENV_PATH == tmp_path / "mcp.env"
    assert not srv._ENV_PATH.exists()


# R94: EMBEDDINGTON_LEGACY_RELEASES is read per call, not once at import.

ZURICH_PUBLIC = 'p.origin == "pdf-legacy" AND LENGTH(INTERSECTION('


@pytest.fixture
def mcp_env(world, monkeypatch, tmp_path):
    """The server's mcp/.env is a temp file absent at startup; the key isn't in the process env."""
    path = tmp_path / "mcp.env"
    monkeypatch.setattr(srv, "_ENV_PATH", path)
    monkeypatch.setattr(srv, "_LEGACY_RELEASES_FROM_PROCESS_ENV", False)
    monkeypatch.setattr(srv, "_legacy_env_signature", None)
    monkeypatch.setattr(srv, "_legacy_env_warning", None)
    monkeypatch.setattr(srv.config, "LEGACY_PUBLIC_RELEASES", frozenset({"zurich"}))
    return path


@pytest.fixture
def real_kg(world, monkeypatch):
    """A real v3 ArangoKGClient whose database is a mock: the tools' AQL can be read back."""
    from arango_client import ArangoKGClient

    monkeypatch.setattr(srv.config, "KG_SCHEMA", "v3")
    kg = ArangoKGClient(
        url="http://test-arango:8529", database="test_kg", username="u", password="CANARY-pw"
    )
    kg._db = MagicMock()
    kg._db.aql.execute.side_effect = lambda *a, **k: iter([])
    monkeypatch.setattr(srv, "_get_arango", lambda *a, **k: kg)
    return kg


async def _brazil_neighbors_aql(kg):
    """The AQL a Brazil-scoped kg_neighbors call sends, and the call's response."""
    kg._db.aql.execute.reset_mock()
    out = await srv.kg_neighbors(entity_id="entities_v3/a", release="brazil")
    return "\n".join(c.args[0] for c in kg._db.aql.execute.call_args_list), out


@pytest.mark.asyncio
async def test_a_rewritten_mcp_env_rescopes_the_zurich_edges_without_a_restart(mcp_env, real_kg):
    mcp_env.write_text("OTHER=1\n")  # key unset: Zurich stays public in every release
    aql, _ = await _brazil_neighbors_aql(real_kg)
    assert ZURICH_PUBLIC in aql and '["zurich"]' in aql

    mcp_env.write_text(f"OTHER=1\n{srv.config.LEGACY_RELEASES_ENV_KEY}=\n")  # what a migrate writes
    aql, _ = await _brazil_neighbors_aql(real_kg)
    assert ZURICH_PUBLIC not in aql and "zurich" not in aql
    assert "@release IN" in aql

    mcp_env.write_text("OTHER=2\n")  # an undo removes the key again
    aql, _ = await _brazil_neighbors_aql(real_kg)
    assert ZURICH_PUBLIC in aql


@pytest.mark.asyncio
async def test_an_unchanged_mcp_env_is_not_read_again(mcp_env, real_kg, monkeypatch):
    mcp_env.write_text("EMBEDDINGTON_LEGACY_RELEASES=\n")
    await _brazil_neighbors_aql(real_kg)
    reads = []
    monkeypatch.setattr(srv, "dotenv_values", lambda *a, **k: reads.append(a) or {})
    aql, _ = await _brazil_neighbors_aql(real_kg)
    assert reads == [] and "zurich" not in aql


@pytest.mark.asyncio
async def test_a_legacy_value_from_the_process_env_outlives_mcp_env_rewrites(
    mcp_env, real_kg, monkeypatch
):
    """Claude's JSON config set the key: that value holds for the process's life."""
    monkeypatch.setattr(srv, "_LEGACY_RELEASES_FROM_PROCESS_ENV", True)
    monkeypatch.setattr(srv.config, "LEGACY_PUBLIC_RELEASES", frozenset())
    mcp_env.write_text("EMBEDDINGTON_LEGACY_RELEASES=zurich\n")
    aql, _ = await _brazil_neighbors_aql(real_kg)
    assert "zurich" not in aql
    mcp_env.write_text("OTHER=1\n")
    aql, out = await _brazil_neighbors_aql(real_kg)
    assert "zurich" not in aql
    assert _notes(out, "EMBEDDINGTON_LEGACY_RELEASES") == []


@pytest.mark.asyncio
async def test_an_invalid_legacy_value_keeps_the_last_good_one_and_says_so(mcp_env, real_kg):
    mcp_env.write_text("EMBEDDINGTON_LEGACY_RELEASES=\n")
    aql, out = await _brazil_neighbors_aql(real_kg)
    assert "zurich" not in aql and _notes(out, "EMBEDDINGTON_LEGACY_RELEASES") == []

    mcp_env.write_text("EMBEDDINGTON_LEGACY_RELEASES=zurich, not a name!\n")
    for _ in range(2):  # every response while the file holds the bad value
        aql, out = await _brazil_neighbors_aql(real_kg)
        assert "error" not in out
        assert "zurich" not in aql  # the last good value: none
        notes = _notes(out, "EMBEDDINGTON_LEGACY_RELEASES")
        assert len(notes) == 1 and str(mcp_env) in notes[0]
        assert "\n" not in notes[0]

    mcp_env.write_text("EMBEDDINGTON_LEGACY_RELEASES=zurich\n")
    aql, out = await _brazil_neighbors_aql(real_kg)
    assert ZURICH_PUBLIC in aql
    assert _notes(out, "EMBEDDINGTON_LEGACY_RELEASES") == []


def _import_server_in(tmp_path, env_file_text, legacy=None):
    """Import a copy of the server in a fresh interpreter beside ``env_file_text`` as mcp/.env.

    Returns:
        ``(pinned, legacy_public)``: whether the server says the key came from the process
        env, and the legacy releases config loaded.
    """
    here = Path(srv.__file__).resolve().parent
    clone = tmp_path / f"clone-{uuid.uuid4().hex[:6]}" / "mcp"
    clone.mkdir(parents=True)
    for py in here.glob("*.py"):
        shutil.copy(py, clone / py.name)
    (clone / ".env").write_text(env_file_text)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "EMBEDDINGTON_HOME": str(tmp_path),
    }
    if legacy is not None:
        env["EMBEDDINGTON_LEGACY_RELEASES"] = legacy
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import server; "
        "print(server._LEGACY_RELEASES_FROM_PROCESS_ENV, "
        "','.join(sorted(server.config.LEGACY_PUBLIC_RELEASES)))"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, str(clone)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    pinned, _, legacy_public = done.stdout.strip().splitlines()[-1].partition(" ")
    return pinned == "True", legacy_public


def test_the_process_env_is_checked_for_the_legacy_key_before_mcp_env_loads(tmp_path):
    assert _import_server_in(tmp_path, "EMBEDDINGTON_LEGACY_RELEASES=\n") == (False, "")
    assert _import_server_in(tmp_path, "EMBEDDINGTON_LEGACY_RELEASES=\n", legacy="zurich") == (
        True,
        "zurich",
    )
    assert _import_server_in(tmp_path, "OTHER=1\n") == (False, "zurich")


# The same scoping against a real Arango (any throwaway one).

IT_ARANGO_URL = os.environ.get("EMBEDDINGTON_IT_ARANGO_URL")


@pytest.mark.integration
@pytest.mark.skipif(not IT_ARANGO_URL, reason="set EMBEDDINGTON_IT_ARANGO_URL")
@pytest.mark.asyncio
async def test_a_pdf_legacy_zurich_edge_leaves_brazil_scope_when_mcp_env_says_none(
    world, mcp_env, monkeypatch
):
    from arango import ArangoClient
    from arango_client import ArangoKGClient

    monkeypatch.setattr(srv.config, "KG_SCHEMA", "v3")
    names = srv.config.kg_collections()
    client = ArangoClient(hosts=IT_ARANGO_URL)
    system = client.db("_system", username="root", password="")
    db_name = f"it_mcp_{uuid.uuid4().hex[:10]}"
    system.create_database(db_name)
    try:
        db = client.db(db_name, username="root", password="")
        db.create_collection(names["entities"])
        db.create_collection(names["relationships"], edge=True)
        db.create_graph(
            names["graph"],
            edge_definitions=[
                {
                    "edge_collection": names["relationships"],
                    "from_vertex_collections": [names["entities"]],
                    "to_vertex_collections": [names["entities"]],
                }
            ],
        )
        ents = db.collection(names["entities"])
        ents.insert({"_key": "a", "name": "A", "type": "Table", "releases": ["zurich"]})
        ents.insert({"_key": "b", "name": "B", "type": "Table", "releases": ["zurich"]})
        db.collection(names["relationships"]).insert(
            {
                "_key": "ab",
                "_from": f"{names['entities']}/a",
                "_to": f"{names['entities']}/b",
                "predicate": "USES",
                "confidence": 0.9,
                "releases": None,
                "origins": ["pdf-legacy"],
                "provenance": [{"origin": "pdf-legacy", "release": "zurich"}],
            }
        )
        kg = ArangoKGClient(url=IT_ARANGO_URL, database=db_name, username="root", password="")
        monkeypatch.setattr(srv, "_get_arango", lambda *a, **k: kg)
        start = f"{names['entities']}/a"

        mcp_env.write_text("OTHER=1\n")
        out = await srv.kg_neighbors(entity_id=start, release="brazil")
        assert [e["id"] for e in out["edges"]] == ["ab"]

        mcp_env.write_text("EMBEDDINGTON_LEGACY_RELEASES=\n")
        out = await srv.kg_neighbors(entity_id=start, release="brazil")
        assert out["edges"] == [] and "error" not in out

        out = await srv.kg_neighbors(entity_id=start, release="zurich")
        assert [e["id"] for e in out["edges"]] == ["ab"]
    finally:
        system.delete_database(db_name, ignore_missing=True)


# The release argument's description and the state-dir files the MCP reads.


@pytest.mark.asyncio
@pytest.mark.parametrize("name", RELEASE_TOOLS)
async def test_the_release_argument_says_what_an_unfiltered_call_searches(name):
    tool = await srv.mcp.get_tool(name)
    text = tool.parameters["properties"]["release"]["description"]
    assert (
        "Omit to search the install's default release, which is the newest release unless "
        "the user chose another" in text
    )
    assert "CURRENT release" not in text and "PDF" not in text
    if name != "vector_search":  # R98 (4): true with the legacy setting unset and empty
        assert (
            "By default, older shared graph data is included whatever release is in scope; "
            "an install that holds releases turns that off" in text
        )
    doc = " ".join((getattr(srv, name).__doc__ or "").split())  # Args, for code readers
    assert (
        "None (default) means the install's default release, which is the newest release "
        "unless the user chose another" in doc
    )
    assert "CURRENT release" not in doc


def test_the_state_dir_follows_the_consumer_ladder():
    cfg = srv.config
    assert cfg._default_state_dir({"EMBEDDINGTON_HOME": "/h", "XDG_DATA_HOME": "/x"}) == Path("/h")
    assert cfg._default_state_dir({"XDG_DATA_HOME": "/x"}) == Path("/x/embeddington")
    assert cfg._default_state_dir({}, home="/u") == Path("/u/.local/share/embeddington")
    assert cfg._default_current_release_path({"XDG_DATA_HOME": "/x"}) == Path(
        "/x/embeddington/current_release"
    )


def test_the_mcp_reads_the_release_files_where_the_consumer_writes_them(tmp_path):
    import importlib

    state = srv._import_from_repo("consumer.releases.state")
    index = srv._import_from_repo("consumer.releases.index")
    updater = srv._import_from_repo("consumer.updater")
    if state is None or index is None or updater is None:
        pytest.skip("consumer is not importable here: no consumer package beside the server")
    try:
        with pytest.MonkeyPatch.context() as env:
            env.setenv("EMBEDDINGTON_HOME", str(tmp_path / "home"))
            env.delenv("EMBEDDINGTON_CURRENT_RELEASE_FILE")
            cfg = importlib.reload(srv.config)

            def entry(name, status):
                return index.ReleaseEntry(name, name.title(), status, f"feed-{name}", 1, 2)

            idx = index.ReleaseIndex(
                "1.0", "brazil", (entry("brazil", "current"), entry("australia", "frozen"))
            )
            held = {"australia": state.HeldRelease("australia", "follow-current")}
            state.publish_search_defaults(tmp_path / "home", state.ReleaseState(held=held), idx)
            assert cfg.STATE_DIR == tmp_path / "home"
            assert cfg.CURRENT_RELEASE_FILE.read_text() == "australia\n"
            assert cfg.NEWEST_RELEASE_FILE.read_text() == "brazil\n"
            offered = json.loads(cfg.OFFERED_RELEASES_FILE.read_text())
            assert [(e["name"], e["held"]) for e in offered] == [
                ("brazil", False),
                ("australia", True),
            ]
            assert cfg.LEGACY_RETIRES_ON_FILE == tmp_path / "home" / updater.RETIRES_ON_FILE
            assert cfg.LEGACY_FEED_RETIRES_ON == updater.LEGACY_FEED_RETIRES_ON
            assert state.restoring_path(tmp_path / "home", "x").parent == cfg.STATE_DIR / "releases"
            assert state.state_path(tmp_path / "home").parent == cfg.STATE_DIR / "releases"
    finally:
        importlib.reload(srv.config)  # back to the env conftest set
