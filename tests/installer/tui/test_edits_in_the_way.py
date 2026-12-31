"""Home and Updates say that edits keep new code out, and open the change that moves them."""

import pytest
from textual.widgets import Button, Static

from installer.engine import edits_change
from installer.tui.app import EmbeddingtonApp
from installer.tui.control import ControlCenter
from installer.tui.control.common import BUSY_TEXT
from installer.tui.control.home import HomeTab
from installer.tui.control.updates import UpdatesTab
from installer.tui.demo import FakeBridge, FakeFlowRunner
from installer.tui.review import ReviewModal
from tests.installer.tui.conftest import focus_and_press, on_top, ready, run_app, wait_until

PID = "edits-aside-0a1b2c"
EDITS = f"{edits_change.keep_out(3)} {edits_change.advice(None, {'PATH': ''})}"
OTHER = "The last update couldn't bring new code. To see why, run: embeddington news"
SCREENS = pytest.mark.parametrize(
    ("key", "kind", "panel"),
    [("1", HomeTab, "#notes-fix"), ("3", UpdatesTab, "#panel-last")],
    ids=["home", "updates"],
)


def machine(stuck, line, *, waiting=True):
    bridge = FakeBridge()
    if stuck:
        bridge.status_data["updates"]["code_stuck"] = stuck
    bridge.status_data["fix"] = ["Something else.", *([line] if line else [])]
    if waiting:
        bridge.add_proposal(PID, "edits-aside", "Set your own edits aside")
    return bridge


async def opened(pilot, app, key, kind):
    await wait_until(pilot, lambda: on_top(app, ControlCenter))
    await pilot.press(key)
    tab = app.screen.query_one(kind)
    await wait_until(pilot, lambda: {"status", "pending"} <= set(tab.data) and not tab._inflight)
    await wait_until(pilot, lambda: ready(tab))
    return tab


def shown(tab, panel):
    return [str(one.render()) for one in tab.query_one(panel).query(Static)]


@SCREENS
def test_review_opens_the_waiting_change_and_says_what_it_did(key, kind, panel):
    bridge = machine("edits", EDITS)
    app = EmbeddingtonApp(bridge, FakeFlowRunner(), start="control")

    async def scenario(pilot):
        tab = await opened(pilot, app, key, kind)
        assert shown(tab, panel).count(EDITS) == 1
        button = tab.query_one("#edits-review", Button)
        assert str(button.label) == "Review"
        await focus_and_press(pilot, button, "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        assert ("prepare", (PID,)) in bridge.calls
        modal = app.screen
        modal.said = "Your edits in 3 files are set aside."
        reads = len([c for c in bridge.calls if c[0] == "status"])
        bridge.proposals.clear()
        modal.dismiss("applied")
        said = "Your edits in 3 files are set aside."
        await wait_until(pilot, lambda: said in [n.message for n in app._notifications])
        await wait_until(pilot, lambda: not tab.query("#edits-review"))
        assert len([c for c in bridge.calls if c[0] == "status"]) > reads

    run_app(app, scenario)


@SCREENS
@pytest.mark.parametrize(
    ("stuck", "line", "waiting"),
    [("edits", EDITS, False), ("other", OTHER, True), (None, None, True)],
    ids=["after-a-no", "another-reason", "not-stuck"],
)
def test_no_review_without_a_change_that_would_help(key, kind, panel, stuck, line, waiting):
    app = EmbeddingtonApp(machine(stuck, line, waiting=waiting), FakeFlowRunner(), start="control")

    async def scenario(pilot):
        tab = await opened(pilot, app, key, kind)
        said = [text for text in shown(tab, panel) if "new code" in text]
        assert said == ([line] if line else [])
        assert not tab.query("#edits-review")

    run_app(app, scenario)


@SCREENS
def test_not_while_a_run_goes(key, kind, panel):
    """An update may be pulling at that moment."""
    app = EmbeddingtonApp(machine("edits", EDITS), FakeFlowRunner(), start="control")

    async def scenario(pilot):
        tab = await opened(pilot, app, key, kind)
        app.screen.other_flow_running = lambda _tab: True
        tab.query_one("#edits-review", Button).press()
        await wait_until(pilot, lambda: BUSY_TEXT in [n.message for n in app._notifications])
        assert not on_top(app, ReviewModal)

    run_app(app, scenario)


@SCREENS
def test_two_quick_presses_open_one_review_and_it_opens_again(key, kind, panel):
    app = EmbeddingtonApp(machine("edits", EDITS), FakeFlowRunner(), start="control")

    async def scenario(pilot):
        tab = await opened(pilot, app, key, kind)
        for _again in range(2):
            button = tab.query_one("#edits-review", Button)
            button.press()
            button.press()
            await wait_until(pilot, lambda: on_top(app, ReviewModal))
            await pilot.pause()
            assert len([s for s in app.screen_stack if isinstance(s, ReviewModal)]) == 1
            app.screen.dismiss(None)
            await wait_until(pilot, lambda: on_top(app, ControlCenter))
            await wait_until(pilot, lambda: ready(tab))

    run_app(app, scenario)


def test_the_news_blames_no_edits_once_they_are_set_aside():
    bridge = machine("edits", EDITS)
    bridge.news_data["edits"] = 3
    app = EmbeddingtonApp(bridge, FakeFlowRunner(), start="control")

    async def scenario(pilot):
        tab = await opened(pilot, app, "3", UpdatesTab)
        tab.query_one("#whats-new", Button).press()
        await wait_until(pilot, lambda: "news" in tab.data and ready(tab))
        assert "Your own edits in 3 files stop it." in " ".join(shown(tab, "#panel-news"))
        await focus_and_press(pilot, tab.query_one("#edits-review", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        bridge.proposals.clear()
        app.screen.dismiss("applied")
        await wait_until(pilot, lambda: not tab.query("#edits-review") and "news" not in tab.data)
        assert not tab.query_one("#panel-news").display

    run_app(app, scenario)
