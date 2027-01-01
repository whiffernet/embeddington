"""Shared fixtures for the engine tests."""

import io
from datetime import datetime, timezone

import pytest
from rich.console import Console

from installer import windows_task
from installer.engine import changes, personal
from installer.engine.changes import Preview
from installer.engine.context import EngineContext
from installer.engine.levels import Level
from tests.installer.conftest import FakeHttp, FakeRun
from tests.installer.test_schedule_wsl2 import Wsl
from tests.installer.test_windows_task import ENV, NAME, REFUSED, switched_off

FIXED_NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def ctx_factory(tmp_path, monkeypatch):
    """Build an EngineContext on fakes: home=tmp/home, state=tmp/state, fixed clock.

    The env carries SHELL=/bin/zsh, PATH=/usr/bin and HOME=tmp/home unless ``env``
    overrides them, so nothing resolves against the real home or shell profile.
    ``console.file.getvalue()`` returns everything the engine printed; pass ``console`` to
    capture with a different Console (for example one that keeps escape sequences), and
    ``clock`` (a callable) instead of the fixed ``now`` for a clock that moves.
    """
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    # Whoever runs the tests must not change what a bundle hides.
    monkeypatch.setattr(personal, "_account", lambda: ("", ""))
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)

    def make(
        *,
        interactive=False,
        assume_yes=False,
        input_fn=None,
        env=None,
        run=None,
        now=FIXED_NOW,
        platform="linux",
        console=None,
        clock=None,
    ):
        full_env = {
            "EMBEDDINGTON_HOME": str(tmp_path / "state"),
            "SHELL": "/bin/zsh",
            "PATH": "/usr/bin",
            "HOME": str(home),
            **(env or {}),
        }
        return EngineContext(
            repo_root=tmp_path / "repo",
            run=run or FakeRun(),
            http_get=FakeHttp(),
            env=full_env,
            home=home,
            platform=platform,
            now=clock or (lambda: now),
            sleep=lambda _s: None,
            console=console or Console(file=io.StringIO(), width=200),
            interactive=interactive,
            assume_yes=assume_yes,
            input_fn=input_fn or (lambda _p="": ""),
            which=lambda _n: None,
            exists=lambda _p: False,
        )

    return make


class FakeChange:
    """A preview-first change that only records what it was asked to do."""

    kind = "fake-thing"
    level = Level.PREVIEW_FIRST

    def __init__(self):
        self.done = False
        self.applied = []

    def preview(self, ctx, params):
        return Preview(f"Fake {params}", ["before"], ["after"], ["step"], None, "undo it")

    def is_done(self, ctx, params):
        return self.done

    def apply(self, ctx, params):
        self.applied.append(params)
        self.done = True
        return "did it"


@pytest.fixture
def fake(monkeypatch):
    change = FakeChange()
    monkeypatch.setitem(changes.REGISTRY, change.kind, change)
    return change


@pytest.fixture
def wsl(ctx_factory):
    """Build an EngineContext on a WSL2, with its `Wsl` machine: ``wsl(state, tab)``."""

    def make(state="absent", tab="", *, time="07:30", interactive=True, env=ENV, **how):
        machine = Wsl(tab, **how)
        ctx = ctx_factory(run=machine, platform="wsl2", interactive=interactive, env=dict(env))
        if state != "absent":
            windows_task.install(
                machine.windows, "/old/emb", time=time, which=ctx.which, env=ctx.env, home=ctx.home
            )
        if state == "off":
            tasks = machine.windows.tasks
            tasks[NAME] = switched_off(tasks[NAME], "Settings")
        if state == "unknown":
            machine.windows.refuse = REFUSED
        windows_task.forget()
        return ctx, machine

    return make
