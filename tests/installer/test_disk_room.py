"""How much free disk an install is asked for, and who is asked for more (#224)."""

import types

import pytest

from consumer import state_paths
from consumer.releases import state as release_state
from installer import cli, disk_room, preflight
from tests.installer.conftest import FakeHttp, FakeRun

GB = 2**30


def _disk_row(free_gb, limits):
    rows = preflight.run_preflight(
        FakeRun(),
        FakeHttp(),
        disk_path="/",
        version_info=(3, 12, 4),
        disk_usage=lambda _p: types.SimpleNamespace(free=int(free_gb * GB)),
        connect=lambda _p: False,
        disk_limits=limits,
    )
    return next(r for r in rows if r.name == "disk")


def test_a_first_install_on_a_mac_needs_more_than_an_update_or_linux():
    mac = disk_room.limits("darwin", holds_data=False)
    assert (mac.refuse_gb, mac.want_gb) == (15, 35)
    others = [("darwin", True), ("linux", False), ("linux", True), ("wsl2", False)]
    for platform, holds_data in others:
        got = disk_room.limits(platform, holds_data=holds_data)
        assert (got.refuse_gb, got.want_gb) == (3, 12), (platform, holds_data)


def test_the_mac_run_that_filled_the_disk_is_refused_and_the_one_that_fitted_is_not():
    """One release: 14 GB ran out with the runtime already set up; 35 from nothing left 5."""
    mac = disk_room.limits("darwin", holds_data=False)
    ran_out = _disk_row(14, mac)
    assert not ran_out.ok
    assert ran_out.detail == "14 GB free (a first install can take 30; it needs at least 15)"
    assert ran_out.fix == "Free up at least 15 GB (35+ recommended) and re-run."
    fitted = _disk_row(35, mac)
    assert fitted.ok and not fitted.warn
    tight = _disk_row(20, mac)
    assert (
        tight.ok
        and tight.warn
        and tight.detail == "20 GB free (a first install can take 30; want 35+)"
    )


def test_free_space_is_never_rounded_up_past_a_limit():
    """14.9 GB must not read "15 GB free (needs at least 15)"."""
    assert _disk_row(14.9, disk_room.limits("darwin", holds_data=False)).detail.startswith("14 GB")


def test_an_install_holds_data_once_it_has_a_cursor_or_a_release(tmp_path):
    env, home = {"EMBEDDINGTON_HOME": str(tmp_path / "s")}, tmp_path
    state_dir = state_paths.resolve_state_dir(env, home)
    state_dir.mkdir()
    assert disk_room.holds_data(env, home) is False
    release_state.save(state_dir, release_state.ReleaseState())  # an add that never finished
    assert disk_room.holds_data(env, home) is False
    release_state.state_path(state_dir).write_text("{not json")  # damaged: don't add a refusal
    assert disk_room.holds_data(env, home) is True
    release_state.state_path(state_dir).unlink()
    state_paths.default_cursor_path(env, home).write_text("x")
    assert disk_room.holds_data(env, home) is True


@pytest.mark.parametrize(("holds_data", "want"), [(False, (15, 35)), (True, (3, 12))])
def test_the_wizard_asks_for_the_limits_that_fit_this_machine(
    monkeypatch, tmp_path, holds_data, want
):
    """Reads a real state folder: a faked `holds_data` once hid a crash on every install."""
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path))
    if holds_data:
        (tmp_path / ".cursor").write_text("x")
    seen = {}
    monkeypatch.setattr(cli.preflight, "run_preflight", lambda *a, **kw: seen.update(kw) or [])
    monkeypatch.setattr(cli.disk_room, "this_platform", lambda: "darwin")
    cli._production_deps(tmp_path, types.SimpleNamespace(), FakeRun())["run_preflight"](None)
    assert (seen["disk_limits"].refuse_gb, seen["disk_limits"].want_gb) == want


def test_the_gate_gives_the_rows_own_fix():
    from rich.console import Console

    row = _disk_row(14, disk_room.limits("darwin", holds_data=False))
    with pytest.raises(cli.errors.SetupError) as caught:
        cli._gate_preflight(Console(quiet=True), [row])
    assert caught.value.code == "EMB-15"
    assert caught.value.fix == "Free up at least 15 GB (35+ recommended) and re-run."
