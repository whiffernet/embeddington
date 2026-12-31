"""The app while a run goes on in the background: it says so, and starts none beside it."""

import contextlib
import fcntl
import json
import os

import pytest
from textual.widgets import Button

from installer import background
from installer.tui.bridge import EDITS_ASIDE
from installer.tui.control.releases import ReleasesTab
from installer.tui.demo import FakeBridge, FakeFlowRunner, result
from installer.tui.install import InstallFlow, RunScreen
from installer.tui.install.answers import Answers
from tests.installer.tui.conftest import mounted, press_within, run_app, wait_until
from tests.installer.tui.test_home import loaded, make_app, texts
from tests.installer.tui.test_install_run import run_host

GOING = {"flow": "update", "already_running": True}
STATUS_RUN = {"flow": "update", "state": "running", "step": "graph", "number": 4, "of": 7}
STOP_IT = "embeddington stop --background"


def going_bridge(**run):
    bridge = FakeBridge()
    bridge.background_data = dict(GOING)
    bridge.status_data["run"] = {**STATUS_RUN, **run}
    return bridge


def notes(app):
    return [n.message for n in app._notifications]


def test_home_says_that_a_run_is_going_and_how_to_stop_it():
    app, _, _ = make_app(bridge=going_bridge())

    async def scenario(pilot):
        home = await loaded(pilot, app)
        said = texts(home.query_one("#notes-fix"))
        assert "An update is running in the background, step 4 of 7 (graph)." in said
        assert STOP_IT in said

    run_app(app, scenario)


@pytest.mark.parametrize(
    "run",
    [
        {"state": "finished"},
        {"state": "stopped"},
        {"state": None},
        None,
        "odd",
    ],
    ids=["finished", "stopped", "unknown", "never", "not-a-document"],
)
def test_home_says_nothing_of_a_run_that_is_over(run):
    bridge = FakeBridge()
    bridge.status_data["run"] = {**STATUS_RUN, **run} if isinstance(run, dict) else run
    app, _, _ = make_app(bridge=bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert "in the background" not in texts(home)

    run_app(app, scenario)


@pytest.mark.parametrize("flow, said", [("install", "An install is"), (None, "A run is")])
def test_home_says_what_kind_of_run_it_is_as_far_as_it_is_known(flow, said):
    app, _, _ = make_app(bridge=going_bridge(flow=flow, step=None, number=None, of=None))

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert f"{said} running in the background. " in texts(home.query_one("#notes-fix"))

    run_app(app, scenario)


@pytest.mark.parametrize("how", ["update", "repair", "edits"])
def test_nothing_that_changes_the_install_starts_beside_it(how):
    """What was read last doesn't count: a run may have started since."""
    bridge = FakeBridge()
    if how == "edits":
        bridge.status_data["updates"]["code_stuck"] = "edits"
        bridge.add_proposal("edits-aside-1", EDITS_ASIDE, "Set your edits aside")
    runner = FakeFlowRunner([[result(0, {})]])
    app, _, _ = make_app(bridge=bridge, flows=runner)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        bridge.background_data = dict(GOING)
        if how == "update":
            await press_within(pilot, "u")
        elif how == "repair":
            home.query_one("#repair", Button).press()
        else:
            home.review_edits()
        await wait_until(pilot, lambda: any(STOP_IT in note for note in notes(app)))
        assert any("An update is running in the background" in note for note in notes(app))
        assert runner.runs == [] and not home.flow_running
        assert app.screen is home.screen, "a question or a review opened"
        # Once it is over, they work again.
        bridge.background_data = None
        if how == "update":
            await press_within(pilot, "u")
            await wait_until(pilot, lambda: runner.runs == [["update", "--yes", "--json"]])

    run_app(app, scenario)


def test_no_release_change_starts_beside_it():
    runner = FakeFlowRunner([[result(0, {})]])
    app, _, _ = make_app(bridge=going_bridge(), flows=runner)

    async def scenario(pilot):
        await loaded(pilot, app)
        app.screen.query_one(ReleasesTab)._begin("pin", "zurich", ["releases", "pin", "zurich"])
        await wait_until(pilot, lambda: any(STOP_IT in note for note in notes(app)))
        assert runner.runs == []

    run_app(app, scenario)


def test_a_health_check_only_looks_so_it_runs():
    runner = FakeFlowRunner([[result(0, {"healthy": True, "rows": []})]])
    app, _, _ = make_app(bridge=going_bridge(), flows=runner)

    async def scenario(pilot):
        await loaded(pilot, app)
        await press_within(pilot, "c")
        await wait_until(pilot, lambda: runner.runs == [["check", "--json"]])

    run_app(app, scenario)


def test_a_run_that_cannot_be_asked_about_stops_nothing():
    bridge = FakeBridge(fail={"background_run": "EMB-99"})
    runner = FakeFlowRunner([[result(0, {})]])
    app, _, _ = make_app(bridge=bridge, flows=runner)

    async def scenario(pilot):
        await loaded(pilot, app)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: len(runner.runs) == 1)

    run_app(app, scenario)


def test_the_install_does_not_start_beside_it_and_can_be_tried_again(tmp_path):
    bridge = going_bridge()
    runner = FakeFlowRunner([[result(3, {"ok": False, "receipt": ["Held."]})]], state_dir=tmp_path)
    app = run_host(runner, Answers({"runtime": "use"}), bridge=bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, "#run-card CardView"))
        assert isinstance(app.screen, RunScreen)
        said = texts(app.screen)
        assert "EMB-94" in said and STOP_IT in said
        assert "An update is running in the background" in said
        assert runner.runs == [] and list(tmp_path.iterdir()) == []
        bridge.background_data = None
        app.screen.query_one("#retry", Button).press()
        await wait_until(pilot, lambda: len(runner.runs) == 1)

    run_app(app, scenario)


@pytest.mark.parametrize("going", [True, False])
def test_the_install_flow_says_so_before_it_asks_anything(going):
    bridge = going_bridge() if going else FakeBridge()
    app, _, _ = make_app(bridge=bridge)
    app.start = "install"

    async def scenario(pilot):
        await wait_until(pilot, lambda: any(isinstance(s, InstallFlow) for s in app.screen_stack))
        await wait_until(pilot, lambda: ("background_run", ()) in bridge.calls)
        if going:
            await wait_until(pilot, lambda: any(STOP_IT in note for note in notes(app)))
        else:
            await wait_until(pilot, lambda: mounted(app.screen, "#next"))
            assert notes(app) == []

    run_app(app, scenario)


def test_the_bridge_asks_the_lock_itself(ctx_factory):
    from installer.tui.bridge import Bridge

    bridge = Bridge(ctx_factory())
    state = bridge.ctx.state_dir()
    assert bridge.background_run() is None
    place = background.folder(state)
    (place / "run.lock").write_text(json.dumps({"flow": "install", "started_at": "now"}))
    assert bridge.background_run() is None
    fd = os.open(place / "run.lock", os.O_RDONLY)
    with contextlib.closing(os.fdopen(fd)):
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert bridge.background_run()["flow"] == "install"
