"""The path-entry applier: preview, is_done and apply against a profile under tmp_path."""

import json

import pytest

from installer import path_shim
from installer.engine import changes
from installer.engine.appliers import PathEntry
from installer.engine.levels import Level
from installer.errors import SetupError

BLOCK_B = f"{path_shim.PROFILE_MARKER}\n{path_shim.PROFILE_EXPORT}\n".encode()
STAMP = "20261205120000"  # FIXED_NOW in the engine conftest


def _profile(ctx):
    return ctx.home / ".zshrc"  # SHELL=/bin/zsh on linux


def test_path_entry_is_registered_as_preview_first():
    change = changes.REGISTRY["path-entry"]
    assert isinstance(change, PathEntry)
    assert change.kind == "path-entry" and change.level is Level.PREVIEW_FIRST


def test_preview_names_profile_lines_backup_and_undo(ctx_factory):
    ctx = ctx_factory()
    profile = _profile(ctx)
    profile.write_bytes(b"export A=1\nalias x=y\n")
    preview = PathEntry().preview(ctx, {})
    backup = f"{profile}.embeddington-bak-{STAMP}"
    assert str(profile) in preview.title
    assert preview.before == [f"{profile} has 2 lines and no embeddington PATH lines."]
    assert preview.after == [path_shim.PROFILE_MARKER, path_shim.PROFILE_EXPORT]
    assert preview.backup == backup
    assert preview.steps == [
        f"Back up {profile} to {backup}.",
        f"Append the two lines to the end of {profile}.",
    ]
    assert "Delete those two lines" in preview.undo and backup in preview.undo
    assert preview.to_dict() == {
        "title": preview.title,
        "before": preview.before,
        "after": preview.after,
        "steps": preview.steps,
        "backup": backup,
        "undo": preview.undo,
    }


def test_preview_for_a_missing_profile_has_no_backup(ctx_factory):
    ctx = ctx_factory()
    profile = _profile(ctx)
    preview = PathEntry().preview(ctx, {})
    assert preview.before == [f"{profile} doesn't exist yet."]
    assert preview.backup is None
    assert preview.steps == [f"Create {profile} holding the two lines."]
    assert "Delete those two lines" in preview.undo


def test_preview_never_carries_profile_content(ctx_factory):
    ctx = ctx_factory()
    _profile(ctx).write_text("export SOME_TOKEN=CANARY-profile-value\n")
    doc = json.dumps(PathEntry().preview(ctx, {}).to_dict())
    assert "CANARY" not in doc


def test_profile_follows_shell_and_platform(ctx_factory):
    ctx = ctx_factory(env={"SHELL": "/bin/bash"}, platform="darwin")
    assert str(ctx.home / ".bash_profile") in PathEntry().preview(ctx, {}).title


def test_is_done_when_the_block_is_there_or_the_dir_is_on_path(ctx_factory):
    ctx = ctx_factory()
    assert PathEntry().is_done(ctx, {}) is False
    _profile(ctx).write_bytes(BLOCK_B)
    assert PathEntry().is_done(ctx, {}) is True
    on_path = ctx_factory(env={"PATH": str(path_shim.shim_dir(ctx.home))})
    _profile(ctx).unlink()
    assert PathEntry().is_done(on_path, {}) is True


def test_apply_backs_up_appends_and_names_the_backup(ctx_factory):
    ctx = ctx_factory()
    profile = _profile(ctx)
    profile.write_bytes(b"export A=1")
    result = PathEntry().apply(ctx, {})
    backup = f"{profile}.embeddington-bak-{STAMP}"
    assert profile.read_bytes() == b"export A=1\n" + BLOCK_B
    assert backup in result and "\n" not in result
    assert PathEntry().is_done(ctx, {}) is True


def test_apply_failure_is_emb82_naming_the_backup(ctx_factory, monkeypatch):
    ctx = ctx_factory()
    profile = _profile(ctx)
    profile.write_text("x\n")
    backup = profile.with_name(f".zshrc.embeddington-bak-{STAMP}")

    def half_done(p, *, now=None):
        backup.write_text("x\n")
        raise path_shim.ProfileEditError(PermissionError("Permission denied"), backup)

    monkeypatch.setattr(path_shim, "add_profile_block", half_done)
    with pytest.raises(SetupError) as exc:
        PathEntry().apply(ctx, {})
    assert exc.value.code == "EMB-82"
    assert str(backup) in exc.value.friendly + exc.value.fix


@pytest.mark.parametrize("shell", ["/usr/bin/fish", ""])
def test_unsupported_shell_is_emb72(ctx_factory, shell):
    ctx = ctx_factory(env={"SHELL": shell})
    with pytest.raises(SetupError) as exc:
        PathEntry().preview(ctx, {})
    assert exc.value.code == "EMB-72"
    assert path_shim.PROFILE_EXPORT in exc.value.fix


def test_path_entry_takes_no_params(ctx_factory):
    with pytest.raises(SetupError) as exc:
        PathEntry().preview(ctx_factory(), {"profile": "/etc/passwd"})
    assert exc.value.code == "EMB-72"


def test_fingerprint_is_sha256_of_the_before_lines():
    import hashlib

    preview = changes.Preview("t", ["a", "b"], ["c"], [], None, "u")
    assert changes.fingerprint(preview) == hashlib.sha256(b"a\nb").hexdigest()


@pytest.mark.parametrize("kind", ["Path_Entry", "path entry", "../x", "-x", ""])
def test_register_refuses_a_kind_ids_cannot_be_built_from(kind):
    class Odd:
        level = Level.PREVIEW_FIRST

    odd = Odd()
    odd.kind = kind
    with pytest.raises(ValueError):
        changes.register(odd)
    assert kind not in changes.REGISTRY


def test_a_commented_out_line_is_a_change_in_the_preview_too(ctx_factory):
    """`is_done` says there is something to do, so the preview must show it."""
    ctx = ctx_factory()
    profile = _profile(ctx)
    profile.write_text(f"{path_shim.PROFILE_MARKER}\n# {path_shim.PROFILE_EXPORT}\n")
    change = PathEntry()
    assert not change.is_done(ctx, {})
    assert len(change.preview(ctx, {}).steps) == 2
