"""The app shell: five themes, the saved theme, the theme picker, the size notice, quitting."""

import pytest
from textual.command import CommandList, CommandPalette

from installer.tui.app import EmbeddingtonApp, SizeNotice, ThemePicker
from installer.tui.control import ControlCenter
from installer.tui.demo import FakeBridge, FakeFlowRunner
from installer.tui.install import InstallFlow, WelcomeScreen
from installer.tui.themes import DEFAULT_THEME, THEMES
from tests.installer.tui.conftest import mounted, on_top, press_within, ready, run_app, wait_until

FIELDS = (
    "primary",
    "secondary",
    "accent",
    "foreground",
    "background",
    "surface",
    "panel",
    "success",
    "warning",
    "error",
)
# The Global Constraints' palette table, verbatim, one row per theme in FIELDS order.
PALETTES = {
    "lane-oil": "#2bb6c4 #e8873a #f2c14e #e6edf3 #0f1720 #16212c #1d2b38 #4cc38a #f2c14e #ef5d5d",
    "synthwave": "#ff2a6d #05d9e8 #f9c80e #f5e9ff #1a0b2e #241040 #2e1452 #3df5a7 #f9c80e #ff3864",
    "pastel-pop": "#ff6fae #8b7cf6 #7dd3fc #ece9f5 #1c1b22 #24232c #2d2b37 #34d399 #fbbf24 #f87171",
    "phosphor": "#33ff66 #1fbf4a #b6ff9e #8cff9e #050d05 #081408 #0c1c0c #33ff66 #e5ff4d #ff5c5c",
    "high-contrast": (
        "#ffff00 #00ffff #ffffff #ffffff #000000 #000000 #111111 #00ff00 #ffff00 #ff4040"
    ),
}


LINE = "Make the window at least 80×24 — it's {} now."


def make_app(start="control", **bridge_kwargs):
    bridge = FakeBridge(**bridge_kwargs)
    return EmbeddingtonApp(bridge, FakeFlowRunner(), start=start), bridge


async def settle(pilot):
    """Wait for the top screen to be ready and every worker to finish."""
    await wait_until(pilot, lambda: ready(pilot.app.screen))
    await pilot.app.workers.wait_for_complete()
    await wait_until(pilot, lambda: ready(pilot.app.screen))
    await pilot.pause()


async def open_theme_picker(pilot):
    await press_within(pilot, "t")
    await wait_until(pilot, lambda: on_top(pilot.app, ThemePicker))


def theme_saves(bridge):
    return [args for name, args in bridge.calls if name == "set_setting"]


def test_every_theme_is_registered_with_its_palette():
    app, _ = make_app()
    assert tuple(THEMES) == tuple(PALETTES) and DEFAULT_THEME == "lane-oil"

    async def scenario(pilot):
        for name, row in PALETTES.items():
            theme = app.get_theme(name)
            assert theme is not None and theme.dark, name
            got = tuple(getattr(theme, f).lower() for f in FIELDS)
            assert got == tuple(row.split()), name
            assert theme.primary == row.split()[0]

    run_app(app, scenario)


@pytest.mark.parametrize("start,screen", [("control", ControlCenter), ("install", InstallFlow)])
def test_app_starts_on_the_asked_for_screen(start, screen):
    app, _ = make_app(start)

    async def scenario(pilot):
        await settle(pilot)
        assert isinstance(app.screen_stack[0], screen)
        if start == "install":  # the install flow opens on what I found
            await wait_until(pilot, lambda: on_top(app, WelcomeScreen))
            assert isinstance(app.screen, WelcomeScreen)

    run_app(app, scenario)


def test_saved_theme_is_applied_at_start():
    app, _ = make_app(setting_values={"ui.theme": "phosphor"})

    async def scenario(pilot):
        await settle(pilot)
        assert app.theme == "phosphor"

    run_app(app, scenario)


@pytest.mark.parametrize("saved", ["mauve", "nord", ""])
def test_unknown_saved_theme_falls_back_to_lane_oil(saved):
    app, _ = make_app(setting_values={"ui.theme": saved})

    async def scenario(pilot):
        await settle(pilot)
        assert app.theme == "lane-oil"

    run_app(app, scenario)


def test_unreadable_settings_fall_back_to_lane_oil():
    app, _ = make_app(fail={"settings": "EMB-71"})

    async def scenario(pilot):
        await settle(pilot)
        assert app.theme == "lane-oil"
        assert isinstance(app.screen, ControlCenter)

    run_app(app, scenario)


def test_pick_theme_saves_setting():
    app, bridge = make_app()

    async def scenario(pilot):
        await settle(pilot)
        await open_theme_picker(pilot)
        await press_within(pilot, "down", "enter")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: theme_saves(bridge))
        await settle(pilot)
        assert app.theme == "synthwave"
        assert theme_saves(bridge) == [("ui.theme", "synthwave")]
        assert isinstance(app.screen, ControlCenter)

    run_app(app, scenario)


def test_pick_theme_escape_changes_nothing():
    app, bridge = make_app()

    async def scenario(pilot):
        await settle(pilot)
        await open_theme_picker(pilot)
        await press_within(pilot, "down", "escape")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await settle(pilot)
        assert app.theme == "lane-oil"
        assert theme_saves(bridge) == []
        assert isinstance(app.screen, ControlCenter)

    run_app(app, scenario)


def test_pick_theme_lists_only_the_five():
    app, _ = make_app()

    async def scenario(pilot):
        await settle(pilot)
        await open_theme_picker(pilot)
        assert app.screen.theme_names() == list(PALETTES)

    run_app(app, scenario)


def test_builtin_palette_theme_is_not_saved():
    app, bridge = make_app()

    async def scenario(pilot):
        await settle(pilot)
        app.action_change_theme()  # the command palette's theme search (Ctrl+P → Theme)
        await wait_until(pilot, lambda: on_top(app, CommandPalette))
        await press_within(pilot, *"nord")
        palette = app.screen
        await wait_until(pilot, lambda: picked(palette) == "nord")
        await press_within(pilot, "enter")
        await wait_until(pilot, lambda: app.theme == "nord")
        await settle(pilot)
        assert app.theme == "nord"
        assert theme_saves(bridge) == []

    run_app(app, scenario)


def picked(palette):
    """The theme the command palette would pick on Enter, or None while it is searching."""
    commands = palette.query_one(CommandList)
    if commands.highlighted is None:
        return None
    return str(commands.get_option_at_index(commands.highlighted).prompt)


def notice_text(app):
    return str(app.screen.query_one(SizeNotice).content)


def notice_says(app, text):
    """True once the size notice is up and reads ``text``."""
    return mounted(app.screen, "SizeNotice") and notice_text(app) == text


def test_small_terminal_notice_and_recovery():
    app, _ = make_app()

    async def scenario(pilot):
        await settle(pilot)
        before = app.screen
        await pilot.resize_terminal(72, 20)
        await wait_until(pilot, lambda: notice_says(app, LINE.format("72×20")))
        assert notice_text(app) == "Make the window at least 80×24 — it's 72×20 now."
        assert app.screen is before  # a layer over the screen, not a screen switch
        await pilot.resize_terminal(79, 30)
        await wait_until(pilot, lambda: notice_says(app, LINE.format("79×30")))
        assert notice_text(app) == "Make the window at least 80×24 — it's 79×30 now."
        await pilot.resize_terminal(100, 32)
        await wait_until(pilot, lambda: not app.screen.query(SizeNotice))
        assert app.screen is before

    run_app(app, scenario)


def test_small_terminal_at_start_shows_the_notice():
    app, _ = make_app(start="install")

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, WelcomeScreen))
        await settle(pilot)
        assert isinstance(app.screen, WelcomeScreen)
        assert notice_text(app) == "Make the window at least 80×24 — it's 72×20 now."

    run_app(app, scenario, size=(72, 20))


def test_size_notice_follows_screen_changes():
    app, _ = make_app()

    async def scenario(pilot):
        await settle(pilot)
        base = app.screen
        await pilot.resize_terminal(80, 23)
        await wait_until(pilot, lambda: notice_says(app, LINE.format("80×23")))
        await open_theme_picker(pilot)
        await wait_until(pilot, lambda: notice_says(app, LINE.format("80×23")))
        assert app.screen is not base
        assert notice_text(app) == "Make the window at least 80×24 — it's 80×23 now."
        await pilot.resize_terminal(80, 24)
        await wait_until(pilot, lambda: not app.screen.query(SizeNotice))
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: app.screen is base and ready(base))
        assert app.screen is base and not base.query(SizeNotice)

    run_app(app, scenario, size=(100, 32))


def test_no_color_env_is_honoured(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    app, _ = make_app()
    assert app.no_color is True
    monkeypatch.delenv("NO_COLOR")
    assert make_app()[0].no_color is False


def test_q_quits_from_control():
    app, _ = make_app()

    async def scenario(pilot):
        await settle(pilot)
        await press_within(pilot, "q")
        await wait_until(pilot, lambda: not app.is_running)

    run_app(app, scenario)
    assert app.return_code == 0
