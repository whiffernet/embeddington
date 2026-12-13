"""One walk through the whole app by keyboard: it never stalls and every screen can be left.

The walk follows the demo's canned data end to end: Welcome, Choices (each picker opened and
closed), Install, the scoreboard to its end, the control center, every tab by its digit, the
review modal opened and closed from Pending (never approved or rejected: ruling R22), each of
the five themes, and quit. Every key press runs under `press_within`, and every wait is on an
event (ruling R18), so a screen that freezes fails the test instead of hanging the suite.
"""

from textual.widgets import Button, OptionList, TabbedContent

from installer.tui.app import EmbeddingtonApp, ThemePicker
from installer.tui.control import NAV, ControlCenter
from installer.tui.demo import FakeBridge, FakeFlowRunner
from installer.tui.install import WelcomeScreen
from installer.tui.install.choices import ChoicesScreen
from installer.tui.install.done import DoneScreen
from installer.tui.install.pickers import FolderPicker, ReleasePicker, RuntimePicker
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
    run_app,
    wait_until,
)


async def settle(pilot):
    """Wait for the top screen to be ready and every worker to finish."""
    await wait_until(pilot, lambda: ready(pilot.app.screen))
    await pilot.app.workers.wait_for_complete()
    await wait_until(pilot, lambda: ready(pilot.app.screen))


def theme_saves(bridge):
    return [args for name, args in bridge.calls if name == "set_setting"]


def test_full_walk_never_stalls(tmp_path):
    bridge = FakeBridge(installed=False)
    runner = FakeFlowRunner(state_dir=tmp_path, bridge=bridge)
    app = EmbeddingtonApp(bridge, runner, start="install")

    async def scenario(pilot):
        # Welcome -> Choices
        await wait_until(pilot, lambda: on_top(app, WelcomeScreen))
        await settle(pilot)
        await focus_and_press(pilot, app.screen.query_one("#next", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
        await settle(pilot)

        # Open and close each picker.
        for qid, kind in (
            ("install_dir", FolderPicker),
            ("runtime", RuntimePicker),
            ("releases", ReleasePicker),
        ):
            await focus_and_press(pilot, app.screen.query_one(f"#change-{qid}", Button), "enter")
            await wait_until(pilot, lambda kind=kind: on_top(app, kind))
            await press_within(pilot, "escape")
            await wait_until(pilot, lambda: on_top(app, ChoicesScreen))

        # Install -> the scoreboard runs to its end -> the receipt
        await focus_and_press(pilot, app.screen.query_one("#install", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, DoneScreen))
        assert runner.runs and runner.runs[0][0] == "install"
        assert not isinstance(app.screen, RunScreen)

        # Receipt -> control center
        await focus_and_press(pilot, app.screen.query_one("#control-center", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await settle(pilot)

        # Every tab by its digit.
        tabs = app.screen.query_one(TabbedContent)
        for number, entry in enumerate(NAV, start=1):
            await press_within(pilot, str(number))
            await wait_until(pilot, lambda entry=entry: tabs.active == f"tab-{entry.id}")
            await wait_until(pilot, lambda: not reads_in_flight(app))
        await press_within(pilot, "1")
        await wait_until(pilot, lambda: tabs.active == "tab-home")

        # Pending: open the review modal and close it again, approving nothing.
        await press_within(pilot, "p")
        await wait_until(pilot, lambda: tabs.active == "tab-pending")
        pane = app.screen.query_one("#tab-pending")
        await wait_until(pilot, lambda: mounted(pane, "#review"))
        await wait_until(pilot, lambda: not reads_in_flight(app))
        await focus_and_press(pilot, pane.query_one("#review", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        assert [c for c in bridge.calls if c[0] in ("approve", "reject")] == []

        # Each of the five themes.
        for index, name in enumerate(THEMES):
            await press_within(pilot, "t")
            await wait_until(pilot, lambda: on_top(app, ThemePicker))
            options = app.screen.query_one(OptionList)
            await wait_until(pilot, lambda options=options: options.has_focus)
            await press_within(pilot, "home", *["down"] * index, "enter")
            await wait_until(pilot, lambda: on_top(app, ControlCenter))
            await wait_until(pilot, lambda name=name: app.theme == name)
        await wait_until(pilot, lambda: len(theme_saves(bridge)) == len(THEMES))
        assert [args[1] for args in theme_saves(bridge)] == list(THEMES)
        await settle(pilot)

        # Quit.
        await press_within(pilot, "q")

    run_app(app, scenario, timeout=60)
    assert app.return_code == 0
