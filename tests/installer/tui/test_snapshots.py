"""SVG snapshots of the app's main screens, on the demo's made-up data.

Every snapshot is deterministic: the clock the control center reads (``common.now``, and
``home.today`` for the retiring-feed notice) is a fixed instant, the scoreboard's clock and
its redraw timer are driven by hand (the timer's interval is too long to ever fire), and
the demo's canned data holds no real path, user or host. Cursors and spinners don't move
in a run this short, and the screens are captured only once their reads have landed.

Create or refresh them with ``pytest tests/installer/tui/test_snapshots.py --snapshot-update``
and look at the SVGs before committing them.
"""

import traceback
from datetime import date
from types import SimpleNamespace

import pytest
from textual.widgets import Button, TabbedContent

from installer.tui.app import EmbeddingtonApp
from installer.tui.bridge import Offered
from installer.tui.control import NAV, ControlCenter, common, home
from installer.tui.control.uninstall import UninstallScreen
from installer.tui.demo import (
    DEMO_NOW,
    FakeBridge,
    FakeFlowRunner,
    block,
    line,
    step,
)
from installer.tui.install import WelcomeScreen
from installer.tui.install import run as run_module
from installer.tui.install.choices import ChoicesScreen
from installer.tui.install.done import DoneScreen
from installer.tui.install.run import RunScreen
from installer.tui.review import ReviewModal
from installer.tui.themes import THEMES
from tests.installer.tui.conftest import (
    focus_and_press,
    mounted,
    on_top,
    press_within,
    reads_in_flight,
    ready,
    wait_until,
)

WIDE = (100, 32)
SMALL = (80, 24)
OTHER_THEMES = [name for name in THEMES if name != "lane-oil"]
CLOCK = {"now": 1000.0}


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    """Fix every clock a screen reads, and keep the scoreboard's timer from ever firing."""
    CLOCK["now"] = 1000.0
    # The app honours NO_COLOR, and Textual reads FORCE_COLOR: neither may change a snapshot.
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setattr(common, "now", lambda: DEMO_NOW)
    monkeypatch.setattr(home, "now", lambda: DEMO_NOW)
    monkeypatch.setattr(home, "today", lambda: date(2026, 12, 12))
    monkeypatch.setattr(run_module, "time", SimpleNamespace(monotonic=lambda: CLOCK["now"]))
    monkeypatch.setattr(run_module, "TICK_SECONDS", 3600.0)


def guarded(get_there, failures):
    """Wrap a ``run_before`` so a failed wait ends the app and fails the test, not hangs it.

    ``pytest.fail`` raised inside the snapshot helper's pilot task would otherwise end that
    task and leave the app running forever.
    """

    async def run(pilot):
        try:
            await get_there(pilot)
        except BaseException as exc:  # noqa: BLE001 - re-raised as a test failure below
            failures.append(exc)
            pilot.app.exit()

    return run


def snapshot(snap_compare, app, get_there, size):
    """Compare ``app`` after ``get_there`` against its stored SVG; a failed wait fails the test."""
    failures = []
    matched = snap_compare(app, terminal_size=size, run_before=guarded(get_there, failures))
    if failures:
        where = "".join(traceback.format_exception(failures[0]))
        pytest.fail(f"the page never got ready:\n{where}")
    return matched


def demo(start="control", theme=None, runner=None):
    """The app on the demo's doubles (nothing real is read or written)."""
    values = {"ui.theme": theme} if theme else None
    bridge = FakeBridge(setting_values=values, installed=start == "control")
    # One release on offer that the demo install doesn't hold, so Releases has something to add.
    bridge.offered_data.append(
        Offered("brazil", "Brazil", "updated", 580_000_000, 2_300_000_000, None)
    )
    runner = runner or FakeFlowRunner(bridge=bridge)
    return EmbeddingtonApp(bridge, runner, start=start)


async def settled(pilot):
    """Wait for the top screen to be ready and every read and worker to be done."""
    await wait_until(pilot, lambda: ready(pilot.app.screen))
    await wait_until(pilot, lambda: all(w.is_finished for w in pilot.app.workers), seconds=15)
    await wait_until(pilot, lambda: ready(pilot.app.screen))
    await wait_until(pilot, lambda: not reads_in_flight(pilot.app))
    await pilot.pause()


async def home_ready(pilot, theme=None):
    app = pilot.app
    await wait_until(pilot, lambda: on_top(app, ControlCenter))
    if theme:
        await wait_until(pilot, lambda: app.theme == theme)
    await settled(pilot)


async def welcome_ready(pilot):
    await wait_until(pilot, lambda: on_top(pilot.app, WelcomeScreen))
    await settled(pilot)


async def choices_ready(pilot):
    await welcome_ready(pilot)
    await focus_and_press(pilot, pilot.app.screen.query_one("#next", Button), "enter")
    await wait_until(pilot, lambda: on_top(pilot.app, ChoicesScreen))
    await settled(pilot)


def scoreboard_runner(bridge=None):
    """Three steps done, then the graph step rolling and held there."""
    events = []
    for name in ("check", "docker", "stack"):
        events += [step(name, "start"), line(f"{name}: working"), step(name, "done")]
    events += [step("graph", "start"), line("graph: restoring the data"), block()]
    return FakeFlowRunner(bridge=bridge).script(*events)


async def scoreboard_ready(pilot):
    """Install, then wait for the graph frame (frame 4) to roll, and show 3 minutes 10."""
    await choices_ready(pilot)
    runner = pilot.app.flows
    await focus_and_press(pilot, pilot.app.screen.query_one("#install", Button), "enter")
    await wait_until(pilot, lambda: on_top(pilot.app, RunScreen))
    await wait_until(pilot, lambda: runner.blocked)
    screen = pilot.app.screen
    await wait_until(pilot, lambda: screen.frame("graph").state == "start")
    CLOCK["now"] += 190.0
    for _ in range(3):
        screen._tick()
    await pilot.pause()


async def done_ready(pilot):
    await choices_ready(pilot)
    await focus_and_press(pilot, pilot.app.screen.query_one("#install", Button), "enter")
    await wait_until(pilot, lambda: on_top(pilot.app, DoneScreen))
    await settled(pilot)


async def tab_ready(pilot, key, drawn):
    """Open the tab at ``key`` and wait until ``drawn`` (a selector of what its read draws)."""
    await home_ready(pilot)
    tabs = pilot.app.screen.query_one(TabbedContent)
    await press_within(pilot, key)
    await wait_until(pilot, lambda: tabs.active == f"tab-{NAV[int(key) - 1].id}")
    pane = pilot.app.screen.query_one(f"#tab-{NAV[int(key) - 1].id}")
    await wait_until(pilot, lambda: mounted(pane, drawn))
    await settled(pilot)


async def news_ready(pilot):
    """The Updates tab, after What's new was pressed."""
    await tab_ready(pilot, "3", "#updates DataTable")
    tab = pilot.app.screen.query_one("#updates")
    await focus_and_press(pilot, tab.query_one("#whats-new", Button), "enter")
    await wait_until(pilot, lambda: mounted(tab, "#news-body .line"))
    await settled(pilot)


async def repair_asked(pilot):
    """Home, after Repair was pressed."""
    await home_ready(pilot)
    button = pilot.app.screen.query_one("#home #repair", Button)
    await focus_and_press(pilot, button, "enter")
    await wait_until(pilot, lambda: on_top(pilot.app, common.RepairConfirm))
    await pilot.pause()


async def uninstall_asked(pilot):
    """The Paths tab, after Uninstall was pressed, with the list there."""
    await tab_ready(pilot, "6", "#volumes-body .line")
    button = pilot.app.screen.query_one("#paths #uninstall", Button)
    await focus_and_press(pilot, button, "enter")
    await wait_until(pilot, lambda: on_top(pilot.app, UninstallScreen))
    await wait_until(pilot, lambda: mounted(pilot.app.screen, ".uninstall-row"))
    await pilot.pause()


async def review_ready(pilot):
    await home_ready(pilot)
    await press_within(pilot, "p")
    pane = pilot.app.screen.query_one("#tab-pending")
    await wait_until(pilot, lambda: mounted(pane, "#review"))
    await settled(pilot)
    await focus_and_press(pilot, pane.query_one("#review", Button), "enter")
    await wait_until(pilot, lambda: on_top(pilot.app, ReviewModal))
    modal = pilot.app.screen
    await wait_until(pilot, lambda: not modal.query_one("#approve", Button).disabled)
    await pilot.pause()


# name -> (start, how to get there)
PAGES = {
    "welcome": ("install", welcome_ready),
    "choices": ("install", choices_ready),
    "scoreboard-graph-rolling": ("install", scoreboard_ready),
    "done": ("install", done_ready),
    "home": ("control", home_ready),
    "repair-asked": ("control", repair_asked),
    "paths": ("control", lambda pilot: tab_ready(pilot, "6", "#volumes-body .line")),
    "uninstall-asked": ("control", uninstall_asked),
    "data": ("control", lambda pilot: tab_ready(pilot, "2", "#data .release")),
    "updates": ("control", news_ready),
    "pending-review": ("control", review_ready),
    "releases": ("control", lambda pilot: tab_ready(pilot, "7", "#tab-releases DataTable")),
    "errors": ("control", lambda pilot: tab_ready(pilot, "8", "#errors-card CardView")),
}


@pytest.mark.parametrize("page", list(PAGES))
def test_page_at_100x32_in_lane_oil(snap_compare, page):
    start, get_there = PAGES[page]
    app = demo(start)
    if page == "scoreboard-graph-rolling":
        app.flows = scoreboard_runner(app.bridge)
    assert snapshot(snap_compare, app, get_there, WIDE)


@pytest.mark.parametrize("page", ["home", "errors", "choices", "uninstall-asked"])
def test_page_at_80x24_in_lane_oil(snap_compare, page):
    start, get_there = PAGES[page]
    assert snapshot(snap_compare, demo(start), get_there, SMALL)


@pytest.mark.parametrize("theme", OTHER_THEMES)
def test_home_in_each_other_theme(snap_compare, theme):
    async def get_there(pilot):
        await home_ready(pilot, theme)

    assert snapshot(snap_compare, demo("control", theme), get_there, WIDE)
