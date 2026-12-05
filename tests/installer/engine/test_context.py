"""Tests for EngineContext."""

from installer.engine.context import EngineContext


def test_state_dir_follows_the_env(ctx_factory, tmp_path):
    assert ctx_factory().state_dir() == tmp_path / "state"


def test_production_console_goes_to_stderr_only_in_json_mode(tmp_path):
    assert EngineContext.production(tmp_path, json_mode=True).console.stderr is True
    assert EngineContext.production(tmp_path).console.stderr is False


def test_production_reads_assume_yes_from_the_env(tmp_path, monkeypatch):
    monkeypatch.setenv("EMBEDDINGTON_YES", "1")
    assert EngineContext.production(tmp_path).assume_yes is True
    monkeypatch.delenv("EMBEDDINGTON_YES")
    assert EngineContext.production(tmp_path).assume_yes is False
    assert EngineContext.production(tmp_path, assume_yes=True).assume_yes is True


def test_now_is_timezone_aware(tmp_path):
    assert EngineContext.production(tmp_path).now().tzinfo is not None
