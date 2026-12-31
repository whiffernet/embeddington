"""The desktop-config and memory-cap appliers, against configs and env files under tmp_path."""

import json
from argparse import Namespace
from pathlib import Path

import pytest

from installer import desktop
from installer.engine import changes, pending, settings, verbs
from installer.engine.appliers import DesktopConfig, MemoryCap
from installer.engine.levels import Level, Route
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun

STAMP = "20261205-120000"  # FIXED_NOW in the engine conftest
CANARY = "CANARYPASS"


def _config(ctx, servers=None):
    """Write a Desktop config holding ``servers`` and return its path."""
    path = ctx.home / desktop.CONFIG_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers or {}, "theme": "dark"}, indent=2) + "\n")
    return path


def _with_other(ctx):
    return _config(
        ctx,
        {"embeddington-prod": {"command": "x", "env": {"ARANGO_PASSWORD": CANARY}}},
    )


def _everything(ctx, tmp_path):
    """All the text the engine could have shown or stored: console, pending files, journal."""
    seen = [ctx.console.file.getvalue()]
    seen += [p.read_text() for p in (tmp_path / "state").rglob("*") if p.is_file()]
    return "\n".join(seen)


def test_appliers_are_registered_as_preview_first():
    assert isinstance(changes.REGISTRY["desktop-config"], DesktopConfig)
    assert isinstance(changes.REGISTRY["memory-cap"], MemoryCap)
    for kind in ("desktop-config", "memory-cap"):
        assert changes.REGISTRY[kind].level is Level.PREVIEW_FIRST


def test_desktop_preview_names_other_entries_by_key_only(ctx_factory, tmp_path, capsys):
    ctx = ctx_factory(platform="darwin", env={"CLAUDECODE": "1"})
    path = _with_other(ctx)
    preview = DesktopConfig().preview(ctx, {})
    assert CANARY not in json.dumps(preview.to_dict())
    assert any("embeddington-prod" in line for line in preview.before)
    assert any("embeddington-local" in line for line in preview.after)
    assert preview.backup == f"{path}.embeddington-backup-{STAMP}"
    assert preview.steps[0].startswith("Back up") and "embeddington-local" in preview.steps[1]
    assert preview.backup in preview.undo
    entry = pending.propose(ctx, "desktop-config", {}, why="wire Desktop")
    assert verbs.pending_verb(Namespace(all=False, json=True), ctx) == 0
    assert CANARY not in capsys.readouterr().out
    pending.render(ctx.console, DesktopConfig().preview(ctx, {}))
    assert entry.id and CANARY not in _everything(ctx, tmp_path)


def test_desktop_apply_backs_up_and_adds_only_our_key(ctx_factory, tmp_path):
    ctx = ctx_factory(platform="darwin", interactive=True, input_fn=lambda _p="": "y")
    path = _with_other(ctx)
    original = path.read_text()
    proposal = pending.propose(ctx, "desktop-config", {}, why="")
    done = pending.approve(ctx, proposal.id)
    assert done.status == "applied"
    data = json.loads(path.read_text())
    assert set(data["mcpServers"]) == {"embeddington-prod", desktop.DESKTOP_KEY}
    assert data["mcpServers"]["embeddington-prod"]["env"]["ARANGO_PASSWORD"] == CANARY
    assert data["theme"] == "dark"
    assert data["mcpServers"][desktop.DESKTOP_KEY] == desktop.desktop_entry(
        ctx.repo_root, home=ctx.home
    )
    backup = path.with_name(f"{path.name}.embeddington-backup-{STAMP}")
    assert backup.read_text() == original
    assert "Quit and reopen Claude Desktop to load it." in done.result
    assert CANARY not in _everything(ctx, tmp_path)
    assert DesktopConfig().is_done(ctx, {}) is True


@pytest.mark.parametrize("blank", ["", "  \n"])
def test_an_existing_blank_config_is_previewed_as_backed_up(ctx_factory, blank):
    """The file exists, so the apply backs it up: the preview must say so, and must not
    claim the file doesn't exist or that deleting it undoes the change."""
    ctx = ctx_factory(platform="darwin")
    path = ctx.home / desktop.CONFIG_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(blank)
    preview = DesktopConfig().preview(ctx, {})
    backup = f"{path}.embeddington-backup-{STAMP}"
    assert preview.backup == backup
    assert preview.steps[0].startswith("Back up") and backup in preview.undo
    assert not any("doesn't exist" in line for line in preview.before)
    assert "Delete" not in preview.undo
    result = DesktopConfig().apply(ctx, {})
    assert backup in result
    assert path.with_name(f"{path.name}.embeddington-backup-{STAMP}").read_text() == blank


def test_a_missing_config_is_previewed_as_created(ctx_factory):
    ctx = ctx_factory(platform="darwin")
    path = ctx.home / desktop.CONFIG_RELPATH
    path.parent.mkdir(parents=True)  # Desktop has run, but wrote no config yet
    preview = DesktopConfig().preview(ctx, {})
    assert preview.before == [f"{path} doesn't exist yet."] and preview.backup is None
    assert preview.undo == f"Delete {path} (it didn't exist before)."
    DesktopConfig().apply(ctx, {})
    assert list(path.parent.glob("*.embeddington-backup-*")) == []


def test_desktop_apply_never_restarts_desktop(ctx_factory):
    run = FakeRun()
    ctx = ctx_factory(platform="darwin", run=run)
    _config(ctx)
    DesktopConfig().apply(ctx, {})
    assert run.calls == []


def test_desktop_apply_failure_is_emb82_and_names_the_backup(ctx_factory, monkeypatch):
    ctx = ctx_factory(platform="darwin")
    path = _with_other(ctx)

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(desktop.os, "replace", boom)
    with pytest.raises(SetupError) as exc:
        DesktopConfig().apply(ctx, {})
    assert exc.value.code == "EMB-82"
    assert str(path) in exc.value.friendly
    assert CANARY not in exc.value.friendly + exc.value.fix + str(exc.value)


def test_desktop_off_macos_is_emb72(ctx_factory):
    ctx = ctx_factory(platform="linux")
    with pytest.raises(SetupError) as exc:
        DesktopConfig().preview(ctx, {})
    assert exc.value.code == "EMB-72"
    assert "Claude Desktop isn't on this machine" in exc.value.friendly


def test_desktop_rejects_params_and_broken_config(ctx_factory):
    ctx = ctx_factory(platform="darwin")
    path = _config(ctx)
    with pytest.raises(SetupError) as exc:
        DesktopConfig().preview(ctx, {"x": "1"})
    assert exc.value.code == "EMB-72"
    path.write_text("{ not json " + CANARY)
    with pytest.raises(SetupError) as exc:
        DesktopConfig().preview(ctx, {})
    assert exc.value.code == "EMB-72" and CANARY not in exc.value.friendly


def test_desktop_is_done_follows_the_entry(ctx_factory):
    ctx = ctx_factory(platform="darwin")
    _config(ctx)
    assert DesktopConfig().is_done(ctx, {}) is False
    DesktopConfig().apply(ctx, {})
    assert DesktopConfig().is_done(ctx, {}) is True


@pytest.mark.parametrize("there", [True, False], ids=["another clone", "a folder that is gone"])
def test_an_entry_for_another_folder_is_pointed_here(ctx_factory, tmp_path, there):
    ctx = ctx_factory(platform="darwin")
    other = tmp_path / "other"
    if there:
        (other / "mcp").mkdir(parents=True)
        (other / "mcp" / "server.py").write_text("")
    path = _config(
        ctx, {"github": {"command": "npx"}, desktop.DESKTOP_KEY: desktop.desktop_entry(other)}
    )
    original = path.read_text()
    change = DesktopConfig()
    assert change.is_done(ctx, {}) is False

    preview = change.preview(ctx, {})
    assert preview.title == "Point Claude Desktop at this embeddington"
    assert f"embeddington-local is set to run the embeddington in {other}." in preview.before
    [now] = [line for line in preview.after if "runs this embeddington" in line]
    assert str(ctx.repo_root / "mcp" / "server.py") in now
    assert preview.steps[1].startswith("Point the embeddington-local entry at this embeddington;")
    assert preview.backup and preview.backup in preview.undo
    assert "Add" not in json.dumps(preview.to_dict())

    result = change.apply(ctx, {})
    assert "now runs this embeddington" in result and "Added" not in result
    servers = json.loads(path.read_text())["mcpServers"]
    assert servers[desktop.DESKTOP_KEY] == desktop.desktop_entry(ctx.repo_root, home=ctx.home)
    assert servers["github"] == {"command": "npx"}
    assert Path(preview.backup).read_text() == original
    assert change.is_done(ctx, {}) is True


def test_an_entry_that_may_be_ours_needs_no_change(ctx_factory, tmp_path):
    """One through a symlink to this clone, and a wrapper script nobody can look through."""
    ctx = ctx_factory(platform="darwin")
    ctx.repo_root.mkdir(exist_ok=True)
    (tmp_path / "link").symlink_to(ctx.repo_root)
    for spec in (desktop.desktop_entry(tmp_path / "link"), {"command": "/x/start-embeddington"}):
        _config(ctx, {desktop.DESKTOP_KEY: spec})
        assert DesktopConfig().is_done(ctx, {}) is True


def _env(ctx, text="ARANGO_ROOT_PASSWORD=CANARYPASS\nARANGO_MEMORY_CAP=2G\n"):
    path = ctx.repo_root / "consumer" / ".env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_memory_cap_preview_apply_and_undo_note(ctx_factory, tmp_path):
    run = FakeRun()
    ctx = ctx_factory(run=run)
    env = _env(ctx)
    change = MemoryCap()
    preview = change.preview(ctx, {"value": "4G"})
    assert preview.before == ["ARANGO_MEMORY_CAP is 2G."]
    assert preview.after == ["ARANGO_MEMORY_CAP is 4G."]
    assert preview.backup is None
    assert any("docker compose up -d" in s and "arango" in s for s in preview.steps)
    assert "2G" in preview.undo
    assert CANARY not in json.dumps(preview.to_dict())
    assert change.is_done(ctx, {"value": "4G"}) is False
    message = change.apply(ctx, {"value": "4G"})
    assert "4G" in message and "2G" in message
    assert "ARANGO_MEMORY_CAP=4G" in env.read_text()
    assert "ARANGO_ROOT_PASSWORD=CANARYPASS" in env.read_text()
    assert run.calls[-1]["cmd"][:3] == ["docker", "compose", "up"]
    assert run.calls[-1]["cwd"] == ctx.repo_root / "consumer"
    assert change.is_done(ctx, {"value": "4G"}) is True


def test_memory_cap_compose_failure_says_the_key_was_changed(ctx_factory):
    run = FakeRun([RunResult(1, "", "port in use")] * 4)
    ctx = ctx_factory(run=run)
    env = _env(ctx)
    with pytest.raises(SetupError) as exc:
        MemoryCap().apply(ctx, {"value": "4G"})
    assert "ARANGO_MEMORY_CAP=4G" in env.read_text()
    text = exc.value.friendly + " " + exc.value.fix
    assert "already" in text and "2G" in text and "4G" in text
    assert CANARY not in text + str(exc.value.evidence)


def test_memory_cap_with_no_usable_password_stops_before_compose(ctx_factory):
    """compose_up checks the password first (issue 193): an empty one is EMB-33, and
    compose never runs, so no store is created with an empty root password."""
    run = FakeRun()
    ctx = ctx_factory(run=run)
    env = _env(ctx, "ARANGO_ROOT_PASSWORD=\nARANGO_MEMORY_CAP=2G\n")
    with pytest.raises(SetupError) as exc:
        MemoryCap().apply(ctx, {"value": "4G"})
    assert exc.value.code == "EMB-33" and run.calls == []
    assert "ARANGO_MEMORY_CAP=4G" in env.read_text()
    assert "already changed to 4G" in exc.value.friendly


def test_memory_cap_in_an_env_that_is_not_text_changes_nothing(ctx_factory):
    run = FakeRun()
    ctx = ctx_factory(run=run)
    env = _env(ctx)
    env.write_bytes(b"# caf\xe9\n")
    with pytest.raises(SetupError) as exc:
        MemoryCap().apply(ctx, {"value": "4G"})
    assert exc.value.code == "EMB-82" and "Nothing was changed" in exc.value.friendly
    assert env.read_bytes() == b"# caf\xe9\n" and run.calls == []


def test_memory_cap_unset_key_undo_and_preview(ctx_factory):
    ctx = ctx_factory()
    _env(ctx, "OTHER=1\n")
    preview = MemoryCap().preview(ctx, {"value": "3G"})
    assert preview.before == ["ARANGO_MEMORY_CAP isn't set."]
    assert "Remove" in preview.undo


@pytest.mark.parametrize("params", [{}, {"value": "lots"}, {"value": "4G", "x": "1"}])
def test_memory_cap_rejects_bad_params(ctx_factory, params):
    ctx = ctx_factory()
    _env(ctx)
    with pytest.raises(SetupError) as exc:
        MemoryCap().preview(ctx, params)
    assert exc.value.code == "EMB-72"


def test_memory_cap_queued_when_unattended(ctx_factory):
    run = FakeRun()
    ctx = ctx_factory(run=run, assume_yes=True)
    env = _env(ctx)
    outcome = settings.set_value(ctx, "stack.arango_memory_cap", "4G")
    assert outcome.route is Route.QUEUE and outcome.proposal_id
    assert "ARANGO_MEMORY_CAP=2G" in env.read_text()
    assert run.calls == []
    entry = pending.get(ctx, outcome.proposal_id)
    assert (entry.kind, entry.params) == ("memory-cap", {"value": "4G"})
