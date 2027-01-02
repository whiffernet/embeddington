"""The runtime-install applier: previews the exact commands, refuses what it can't do."""

import dataclasses

import pytest

from installer.engine import appliers, changes
from installer.engine.appliers import RuntimeInstall
from installer.engine.levels import Level
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun

UBUNTU = 'ID=ubuntu\nID_LIKE="debian"\n'
BREW = "/opt/homebrew/bin/brew"


class Machine(FakeRun):
    """No docker answers until ``up`` is set; install commands are recorded."""

    def __init__(self, install_rc=0):
        super().__init__()
        self.up, self.install_rc = False, install_rc

    def __call__(self, cmd, **kw):
        super().__call__(cmd, **kw)
        if cmd[:2] in (["brew", "install"], ["sudo", "apt-get"]):
            self.up = self.install_rc == 0
            return RunResult(self.install_rc, "", "boom" if self.install_rc else "")
        if cmd[0] == "/usr/bin/docker" and "info" in cmd:
            return RunResult(0, "27.1\n", "") if self.up else RunResult(1, "", "down")
        if cmd[:2] == ["/usr/bin/docker", "context"]:
            return RunResult(0, "default\ttrue\n", "")
        return RunResult(1, "", "")


def _ctx(ctx_factory, *, platform="darwin", brew=True, run=None):
    ctx = ctx_factory(platform=platform, run=run or Machine())
    return dataclasses.replace(
        ctx,
        which=lambda n: BREW if (n == "brew" and brew) else None,
        exists=lambda p: str(p) in ("/usr/bin/docker", "/Applications/OrbStack.app"),
    )


def test_runtime_install_is_registered_preview_first():
    change = changes.REGISTRY["runtime-install"]
    assert change.kind == "runtime-install" and change.level is Level.PREVIEW_FIRST


def test_runtime_install_preview_lists_exact_commands(ctx_factory, monkeypatch):
    mac = dataclasses.replace(_ctx(ctx_factory), exists=lambda _p: False)
    mac = RuntimeInstall().preview(mac, {"runtime": "orbstack"})
    assert mac.steps == ["brew install --cask orbstack"]
    assert mac.undo == "brew uninstall --cask orbstack"
    monkeypatch.setattr(appliers, "_read_os_release", lambda: UBUNTU)
    bare = dataclasses.replace(_ctx(ctx_factory, platform="linux"), exists=lambda _p: False)
    linux = RuntimeInstall().preview(bare, {"runtime": "docker-engine"})
    assert linux.steps == ["sudo apt-get install -y docker.io docker-compose-v2"]
    assert "sudo apt-get remove -y docker.io docker-compose-v2" in linux.undo


def test_runtime_install_refused_without_brew(ctx_factory):
    mac = dataclasses.replace(_ctx(ctx_factory, brew=False), exists=lambda _p: False)
    with pytest.raises(SetupError) as err:
        RuntimeInstall().preview(mac, {"runtime": "orbstack"})
    assert err.value.code == "EMB-72" and "Homebrew" in err.value.friendly


def test_runtime_install_refused_on_unknown_distro(ctx_factory, monkeypatch):
    monkeypatch.setattr(appliers, "_read_os_release", lambda: "ID=plan9\n")
    with pytest.raises(SetupError) as err:
        RuntimeInstall().preview(_ctx(ctx_factory, platform="linux"), {"runtime": "docker-engine"})
    assert err.value.code == "EMB-72"


def test_runtime_install_colima_is_guide_only(ctx_factory):
    ctx = _ctx(ctx_factory)
    with pytest.raises(SetupError) as err:
        RuntimeInstall().preview(ctx, {"runtime": "colima"})
    assert err.value.code == "EMB-72"
    assert "Colima is a short manual install" in err.value.friendly
    assert err.value.fix == (
        "Run brew install colima docker docker-compose docker-buildx; add Homebrew's "
        "cliPluginsExtraDirs caveat to ~/.docker/config.json; run colima start --cpu 4 "
        "--memory 8; then re-run the installer."
    )
    with pytest.raises(SetupError) as err2:
        RuntimeInstall().apply(ctx, {"runtime": "colima"})
    assert err2.value.code == "EMB-72"
    assert not any("brew" in c["cmd"] for c in ctx.run.calls)


@pytest.mark.parametrize(
    ("params", "platform"),
    [
        ({}, "darwin"),
        ({"runtime": "podman"}, "darwin"),
        ({"runtime": "orbstack", "x": "1"}, "darwin"),
        ({"runtime": "docker-engine"}, "darwin"),
        ({"runtime": "orbstack"}, "linux"),
    ],
)
def test_runtime_install_bad_params_are_emb72(ctx_factory, params, platform):
    with pytest.raises(SetupError) as err:
        RuntimeInstall().preview(_ctx(ctx_factory, platform=platform), params)
    assert err.value.code == "EMB-72"


def test_runtime_install_applies_and_streams(ctx_factory):
    run = Machine()
    ctx = _ctx(ctx_factory, run=run)
    change = RuntimeInstall()
    assert not change.is_done(ctx, {"runtime": "orbstack"})
    msg = change.apply(ctx, {"runtime": "orbstack"})
    call = next(c for c in run.calls if c["cmd"][:2] == ["brew", "install"])
    assert call["cmd"] == ["brew", "install", "--cask", "orbstack"] and call["stream"] is True
    assert "OrbStack" in msg


def test_runtime_install_failure_is_a_setup_error(ctx_factory):
    with pytest.raises(SetupError) as err:
        RuntimeInstall().apply(
            _ctx(ctx_factory, run=Machine(install_rc=1)), {"runtime": "orbstack"}
        )
    assert err.value.code == "EMB-22"


def test_runtime_install_is_done_when_a_supported_runtime_answers(ctx_factory):
    run = Machine()
    run.up = True
    ctx = _ctx(ctx_factory, run=run)
    assert RuntimeInstall().is_done(ctx, {"runtime": "orbstack"})


def test_on_wsl2_docker_desktop_is_the_other_choice(ctx_factory, monkeypatch):
    monkeypatch.setattr(appliers, "_read_os_release", lambda: UBUNTU)
    ctx = dataclasses.replace(_ctx(ctx_factory, platform="wsl2"), exists=lambda _p: False)
    before = RuntimeInstall().preview(ctx, {"runtime": "docker-engine"}).before
    assert before[-1] == (
        "Docker Desktop on Windows with WSL integration works too, if you'd rather use that."
    )
