"""Shared pytest fixtures for embeddington tests."""

import sys

import pytest


@pytest.fixture(autouse=True)
def _safe_env(monkeypatch, tmp_path):
    """Default safe env values so unit tests never accidentally call out.

    Tests that need real env (integration/isolation) override these
    explicitly via monkeypatch.setenv().

    Note: config.py reads env vars at module import time. monkeypatch.setenv
    only affects code that calls os.environ.get() AFTER this fixture runs —
    so tests that import config constants directly (e.g. config.ARANGO_URL)
    see whatever value was set when config first loaded, not the patched one.
    For those cases, use monkeypatch.setattr("config.X", ...).
    """
    monkeypatch.setenv("QDRANT_URL", "http://test-qdrant:6333")
    monkeypatch.setenv("ARANGO_URL", "http://test-arango:8529")
    monkeypatch.setenv("ARANGO_DATABASE", "test_knowledge_graph")
    monkeypatch.setenv("ARANGO_USER", "test-user")
    monkeypatch.setenv("ARANGO_PASSWORD", "test-pw")
    monkeypatch.setenv("EMBED_URL", "http://test-embed/embed")
    # The ClientRecorder middleware writes <state dir>/mcp_clients.json on every handshake;
    # keep tests off the real state dir.
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path))
    # Release scoping: config resolves DEFAULT_RELEASE and CURRENT_RELEASE_FILE at import,
    # before this fixture runs, so a host's EMBEDDINGTON_DEFAULT_RELEASE or a real
    # current_release file would rescope every default call. Clear both: the env (for
    # tests that reload config) and the values config already holds.
    no_release_file = tmp_path / "no_current_release"
    monkeypatch.delenv("EMBEDDINGTON_DEFAULT_RELEASE", raising=False)
    monkeypatch.setenv("EMBEDDINGTON_CURRENT_RELEASE_FILE", str(no_release_file))
    import config

    monkeypatch.setattr(config, "DEFAULT_RELEASE", None)
    monkeypatch.setattr(config, "CURRENT_RELEASE_FILE", no_release_file)
    # The other state-dir files the server reads on every call (issue #179) resolve at
    # import too; point them, and the dir itself, at tmp_path like EMBEDDINGTON_HOME.
    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(config, "NEWEST_RELEASE_FILE", tmp_path / "newest_release")
    monkeypatch.setattr(config, "OFFERED_RELEASES_FILE", tmp_path / "releases" / "offered.json")
    monkeypatch.setattr(config, "LEGACY_RETIRES_ON_FILE", tmp_path / "legacy_retires_on")
    # Every tool call re-reads EMBEDDINGTON_LEGACY_RELEASES from mcp/.env when the file
    # changes, and assigns config.LEGACY_PUBLIC_RELEASES outside monkeypatch. Start each test
    # from the unset default (restored after it, whatever a call assigned) and point the
    # server at a tmp file that doesn't exist, so the real mcp/.env never rescopes a test.
    monkeypatch.delenv("EMBEDDINGTON_LEGACY_RELEASES", raising=False)
    monkeypatch.setattr(config, "LEGACY_PUBLIC_RELEASES", config.parse_legacy_releases(None))
    server = sys.modules.get("server")
    if server is not None:  # a test that imports it later makes no tool call (no wrapper runs)
        monkeypatch.setattr(server, "_ENV_PATH", tmp_path / "mcp.env")
        monkeypatch.setattr(server, "_legacy_env_signature", None)
        monkeypatch.setattr(server, "_legacy_env_warning", None)
