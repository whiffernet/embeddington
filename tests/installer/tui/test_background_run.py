"""The app while a run goes on in the background: it says so, and starts none beside it."""

import contextlib
import fcntl
import json
import os
import threading
from pathlib import Path

import pytest
from textual.widgets import Button, Input

from installer import background
from installer.tui.beside import beside_run
from installer.tui.bridge import EDITS_ASIDE, Bridge, BridgeError, make_card
from installer.tui.control import home as home_tab
from installer.tui.control.claude import ClaudeTab
from installer.tui.control.pending import PendingTab
from installer.tui.control.releases import ReleasesTab
from installer.tui.demo import FakeBridge, FakeFlowRunner, result
from installer.tui.install import InstallFlow, RunScreen
from installer.tui.install.answers import Answers
from installer.tui.review import ReviewModal
from tests.installer.test_uninstall_beside_a_run import held
from tests.installer.tui.conftest import (
    focus_and_press,
    mounted,
    on_top,
    press_within,
    reads_in_flight,
    run_app,
    wait_until,
)
from tests.installer.tui.test_edits_in_the_way import EDITS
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


@pytest.mark.parametrize("how", ["update", "repair"])
def test_nothing_that_changes_the_install_starts_beside_it(how):
    """What was read last doesn't count: a run may have started since."""
    bridge = FakeBridge()
    runner = FakeFlowRunner([[result(0, {})]])
    app, _, _ = make_app(bridge=bridge, flows=runner)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        bridge.background_data = dict(GOING)
        if how == "update":
            await press_within(pilot, "u")
        else:
            home.query_one("#repair", Button).press()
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


# ---- what became of it ---------------------------------------------------------------------

GO_ON = "embeddington update --background"
FAILED = {"ok": False, "exit_code": 1, "errors": [{"code": "EMB-31", "summary": "No answer."}]}


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(home_tab, "RUN_LOOK_SECONDS", 0.05)


@pytest.mark.parametrize(
    "ended, said",
    [
        ({"state": "finished", "result": {"ok": True, "exit_code": 0}}, "has finished."),
        (
            {"state": "finished", "result": {"ok": True, "exit_code": 3}},
            "has finished. Something waits for you: see Pending.",
        ),
        ({"state": "finished", "result": FAILED}, "failed. EMB-31: No answer."),
        (
            {"state": "finished", "result": {"error": {"code": "EMB-73", "summary": "Odd."}}},
            "failed. EMB-73: Odd.",
        ),
        ({"state": "finished", "result": {"ok": False}}, "failed. Its log: ~/run.log"),
        (
            {"state": "stopped", "go_on_with": GO_ON},
            f"stopped before it finished. To go on with it: {GO_ON}",
        ),
        ({"state": None, "result": "odd"}, "is over. How it ended can't be told. Its log: "),
    ],
    ids=["done", "waiting", "failed", "refused", "no-reason", "stopped", "unknown"],
)
def test_home_says_what_became_of_it_without_a_key(quick, ended, said):
    bridge = going_bridge(started_at="2026-12-31T10:00:00+00:00", log="~/run.log")
    app, _, _ = make_app(bridge=bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        notes_ = home.query_one("#notes-fix")
        assert "is running in the background" in texts(notes_)
        await wait_until(pilot, lambda: not reads_in_flight(app))
        reads, looks = len(called(bridge, "status")), len(called(bridge, "background_run"))
        await wait_until(pilot, lambda: len(called(bridge, "background_run")) > looks + 1)
        assert len(called(bridge, "status")) == reads, "read again only once it is over"
        bridge.status_data["run"] |= ended
        bridge.background_data = None
        await wait_until(pilot, lambda: f"The update in the background {said}" in texts(notes_))
        gone = "is running in the background"  # what was drawn before goes a moment later
        await wait_until(pilot, lambda: gone not in texts(notes_))
        # It isn't looked for any more.
        await wait_until(pilot, lambda: not home._inflight)
        looks = len(called(bridge, "background_run"))
        await pilot.pause(0.3)
        assert len(called(bridge, "background_run")) == looks
        # Something newer from here takes its place.
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: "in the background" not in texts(notes_))

    run_app(app, scenario)


def test_home_keeps_looking_after_a_status_that_could_not_be_read(quick):
    bridge = going_bridge()
    app, _, _ = make_app(bridge=bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await wait_until(pilot, lambda: not reads_in_flight(app))
        home._arrived("status", BridgeError(make_card("EMB-99", "No answer.", "Try again.")))
        looks = len(called(bridge, "background_run"))
        await wait_until(pilot, lambda: len(called(bridge, "background_run")) > looks + 1)
        bridge.status_data["run"] |= {"state": "finished", "result": {"ok": True}}
        bridge.background_data = None
        said = "The update in the background has finished."
        await wait_until(pilot, lambda: said in texts(home))

    run_app(app, scenario)


def test_home_starts_no_look_while_one_is_going(quick, monkeypatch):
    """A folder on a slow disk: the thread of a look can't be ended, so they would pile up."""
    bridge = going_bridge()
    app, _, _ = make_app(bridge=bridge)
    let_go, begun = threading.Event(), []

    def slow():
        begun.append(1)
        assert let_go.wait(30)
        return dict(GOING)

    monkeypatch.setattr(bridge, "background_run", slow)

    async def scenario(pilot):
        await loaded(pilot, app)
        try:
            await wait_until(pilot, lambda: begun)
            await pilot.pause(0.5)  # ten times as long as between two looks
            assert len(begun) == 1
        finally:
            let_go.set()
        await wait_until(pilot, lambda: len(begun) > 2)  # and then it goes on

    run_app(app, scenario)


def test_home_looks_for_no_run_while_it_shows_none(quick):
    bridge = FakeBridge()
    app, _, _ = make_app(bridge=bridge)

    async def scenario(pilot):
        await loaded(pilot, app)
        await pilot.pause(0.3)
        assert called(bridge, "background_run") == []

    run_app(app, scenario)


def test_home_keeps_looking_when_the_next_run_has_started_meanwhile(quick):
    bridge = going_bridge(started_at="first")
    app, _, _ = make_app(bridge=bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        bridge.status_data["run"] |= {"flow": "install", "started_at": "second"}
        bridge.background_data = None  # seen between the two
        await wait_until(pilot, lambda: "An install is running" in texts(home))
        bridge.status_data["run"] |= {"state": "stopped", "go_on_with": "embeddington install"}
        said = "The install in the background stopped before it finished."
        await wait_until(pilot, lambda: said in texts(home))

    run_app(app, scenario)


# ---- a review ------------------------------------------------------------------------------


def called(bridge, name):
    return [args for what, args in bridge.calls if what == name]


async def reviewed(pilot, app):
    """The review, once its change is shown."""
    await wait_until(pilot, lambda: on_top(app, ReviewModal))
    await wait_until(pilot, lambda: not app.screen.query_one("#reject", Button).disabled)
    return app.screen


async def from_pending(pilot, app, bridge):
    await press_within(pilot, "8")
    tab = app.screen.query_one(PendingTab)
    await wait_until(pilot, lambda: not tab.query_one("#review", Button).disabled)
    tab.query_one("#review", Button).press()


async def from_claude(pilot, app, bridge):
    tab = app.screen.query_one(ClaudeTab)
    tab._proposal_id = bridge.proposals[0].id  # what the propose run gave it
    tab.flow_ended()


async def from_releases(pilot, app, bridge):
    tab = app.screen.query_one(ReleasesTab)
    tab._review_id = bridge.proposals[0].id
    tab.flow_ended()


async def from_edits(pilot, app, bridge):
    bridge.status_data["updates"]["code_stuck"] = "edits"
    bridge.status_data["fix"] = [EDITS]
    bridge.add_proposal("edits-aside-1", EDITS_ASIDE, "Set your edits aside")
    home = app.screen.query_one("#home")
    home.refresh_data()
    await wait_until(pilot, lambda: mounted(home, "#edits-review"))
    home.query_one("#edits-review", Button).press()


async def from_a_setting(pilot, app, bridge):
    app.screen.query_one("#home").save_setting("updates.enabled", "off")


OPENERS = [from_pending, from_claude, from_releases, from_edits, from_a_setting]


@pytest.mark.parametrize("opens", OPENERS, ids=lambda one: one.__name__)
def test_a_change_can_be_read_beside_it_but_not_approved(opens):
    bridge = FakeBridge()
    app, _, _ = make_app(bridge=bridge)

    async def scenario(pilot):
        await loaded(pilot, app)
        bridge.background_data = dict(GOING)
        await opens(pilot, app, bridge)
        modal = await reviewed(pilot, app)
        note = modal.query_one("#review-beside")
        await wait_until(pilot, lambda: note.display)
        said = str(note.render())
        assert "An update is running in the background" in said and STOP_IT in said
        assert "You can approve this once it is over." in said
        await focus_and_press(pilot, modal.query_one("#approve", Button), "enter")
        await wait_until(pilot, lambda: not modal.working)
        await pilot.pause()
        assert called(bridge, "approve") == [] and app.screen is modal
        # Once it is over, the same button applies it.
        bridge.background_data = None
        await wait_until(pilot, lambda: not modal.query_one("#approve", Button).disabled)
        modal.query_one("#approve", Button).press()
        await wait_until(pilot, lambda: len(called(bridge, "approve")) == 1)

    run_app(app, scenario)


def test_a_change_can_be_turned_down_beside_it():
    bridge = going_bridge()
    app, _, _ = make_app(bridge=bridge)

    async def scenario(pilot):
        await loaded(pilot, app)
        await from_pending(pilot, app, bridge)
        modal = await reviewed(pilot, app)
        modal.query_one("#reject", Button).press()
        await wait_until(pilot, lambda: len(called(bridge, "reject")) == 1)

    run_app(app, scenario)


@pytest.mark.parametrize("fails", [False, True])
def test_a_run_that_starts_behind_the_review_is_seen_at_approve(fails):
    """One that can't be asked about stops nothing, as everywhere in the app."""
    bridge = FakeBridge(fail={"background_run": "EMB-99"} if fails else {})
    app, _, _ = make_app(bridge=bridge)

    async def scenario(pilot):
        await loaded(pilot, app)
        await from_pending(pilot, app, bridge)
        modal = await reviewed(pilot, app)
        assert not modal.query_one("#review-beside").display
        bridge.background_data = dict(GOING)
        modal.query_one("#approve", Button).press()
        if fails:
            await wait_until(pilot, lambda: len(called(bridge, "approve")) == 1)
            return
        await wait_until(pilot, lambda: modal.query_one("#review-beside").display)
        assert called(bridge, "approve") == [] and not modal.working
        assert not modal.query_one("#approve", Button).disabled
        assert not modal.query_one("#reject", Button).disabled

    run_app(app, scenario)


# ---- what is written at once ---------------------------------------------------------------


def test_every_setting_that_is_carried_out_at_once_waits_for_it():
    from installer.engine import settings
    from installer.tui.control.common import CARRIED_OUT_AT_ONCE

    assert set(CARRIED_OUT_AT_ONCE) == set(settings.APPLIERS)


@pytest.mark.parametrize("where", ["background", "terminal"])
def test_the_time_of_the_schedule_does_not_change_beside_it(where):
    """The run puts the schedule right itself, and both rewrite the whole of it."""
    bridge, says = going_bridge(), STOP_IT
    if where == "terminal":
        bridge.background_data, says = None, "An install is already running on this computer."
        bridge.front_data = says
    app, _, _ = make_app(bridge=bridge)

    async def scenario(pilot):
        await loaded(pilot, app)
        await press_within(pilot, "3")
        field = app.screen.query_one("#time", Input)
        await wait_until(pilot, lambda: field.value != "" and not field.disabled)
        field.value = ""
        await focus_and_press(pilot, field, "0", "7", "colon", "3", "0", "enter")
        panel = app.screen.query_one("#panel-schedule")
        await wait_until(pilot, lambda: "EMB-94" in texts(panel))
        assert says in texts(panel) and called(bridge, "set_setting") == []
        bridge.background_data = bridge.front_data = None
        await press_within(pilot, "enter")  # what was typed is still there
        await wait_until(pilot, lambda: len(called(bridge, "set_setting")) == 1)

    run_app(app, scenario)


def test_no_uninstall_beside_it():
    bridge = going_bridge()
    app, _, _ = make_app(bridge=bridge)

    async def scenario(pilot):
        await loaded(pilot, app)
        await press_within(pilot, "6")
        await focus_and_press(pilot, app.screen.query_one("#uninstall", Button), "enter")
        await wait_until(pilot, lambda: any(STOP_IT in note for note in notes(app)))
        assert called(bridge, "uninstall_list") == []

    run_app(app, scenario)


def test_only_the_review_approves_anything():
    """It looks for a run itself, so a new screen can't forget to."""
    app = Path(background.__file__).parent / "tui"
    doors = {"bridge.py", "demo.py"}
    sources = [path for path in app.rglob("*.py") if path.name not in doors]
    assert {p.name for p in sources if ".approve(" in p.read_text()} == {"review.py"}


# ---- a run in a terminal --------------------------------------------------------------------


def test_beside_a_run_in_a_terminal_the_app_changes_nothing_either(ctx_factory):
    ctx = ctx_factory()
    lock = ctx.state_dir() / "background" / "terminal.lock"
    bridge = Bridge(ctx)
    assert beside_run(bridge) is None
    with held(lock, '{"flow": "update"}'):
        assert bridge.background_run() is None  # the Home tab follows only that kind
        said = beside_run(bridge)
    assert said == "An update is already running on this computer."
    assert beside_run(bridge) is None
