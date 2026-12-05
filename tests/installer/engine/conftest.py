"""Shared fixtures for the engine tests."""

import io
from datetime import datetime, timezone

import pytest
from rich.console import Console

from installer.engine.context import EngineContext
from tests.installer.conftest import FakeHttp, FakeRun

FIXED_NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def ctx_factory(tmp_path, monkeypatch):
    """Build an EngineContext on fakes: home=tmp/home, state=tmp/state, fixed clock."""
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))

    def make(*, interactive=False, assume_yes=False, input_fn=None, env=None, run=None):
        full_env = {"EMBEDDINGTON_HOME": str(tmp_path / "state"), **(env or {})}
        return EngineContext(
            repo_root=tmp_path / "repo",
            run=run or FakeRun(),
            http_get=FakeHttp(),
            env=full_env,
            home=tmp_path / "home",
            platform="linux",
            now=lambda: FIXED_NOW,
            sleep=lambda _s: None,
            console=Console(file=io.StringIO(), width=200),
            interactive=interactive,
            assume_yes=assume_yes,
            input_fn=input_fn or (lambda _p="": ""),
            which=lambda _n: None,
            exists=lambda _p: False,
        )

    return make
