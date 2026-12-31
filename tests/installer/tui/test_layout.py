"""The control center fits its window: no spare row, no cut key hint, every tab label whole.

The window sizes are the smallest one the app takes (80×24), the one the pictures use and a
bigger one. Widths and heights are read from the drawn screen, on the demo's made-up data.
"""

import pytest
from textual.app import App
from textual.binding import Binding
from textual.widgets import Footer, TabbedContent
from textual.widgets._footer import FooterKey, FooterLabel, KeyGroup

from installer.tui.app import EmbeddingtonApp
from installer.tui.control import NAV, ControlCenter
from installer.tui.control.common import CountsChanged
from installer.tui.demo import FakeBridge, FakeFlowRunner
from installer.tui.widgets import KeyBar
from tests.installer.tui.conftest import (
    on_top,
    press_within,
    reads_in_flight,
    ready,
    run_app,
    wait_until,
)

PALETTE = "^p palette"


async def drawn(pilot):
    """The control center, once every read is in and the key bar is up."""
    app = pilot.app
    await wait_until(pilot, lambda: on_top(app, ControlCenter))
    await wait_until(pilot, lambda: not reads_in_flight(app) and ready(app.screen))
    await wait_until(pilot, lambda: bool(shown_keys(app.screen)))
    await pilot.pause()
    return app.screen


def shown_keys(screen):
    """The key bar's hints that are drawn, left to right, without the palette's."""
    keys = [k for k in screen.query(FooterKey) if k.display]
    return [k.key for k in keys if not k.has_class("-command-palette")]


def bar_text(screen):
    """The key bar's row as the terminal gets it."""
    bar = screen.query_one(Footer).region
    strip = screen._compositor.render_strips()[bar.y]
    return strip.text


def app_on_the_demo():
    bridge = FakeBridge()
    return EmbeddingtonApp(bridge, FakeFlowRunner(bridge=bridge), start="control")


@pytest.mark.parametrize("size", [(80, 24), (100, 32), (120, 40)])
def test_the_control_center_is_as_high_as_its_window(size):
    """One row more, and the whole screen scrolls by a row and draws a second scrollbar."""

    async def scenario(pilot):
        screen = await drawn(pilot)
        for entry in NAV:
            screen.action_show_tab(entry.id)
            await pilot.pause()
            assert screen.virtual_size.height == screen.size.height == size[1], entry.id
            assert not screen.show_vertical_scrollbar, entry.id
        tabs, bar = screen.query_one(TabbedContent).region, screen.query_one(Footer).region
        assert tabs.bottom == bar.y  # nothing of a tab lies under the key bar

    run_app(app_on_the_demo(), scenario, size=size)


@pytest.mark.parametrize(
    "width, keys",
    [(80, ["u", "c", "r", "p", "q"]), (100, ["u", "c", "b", "r", "p", "q", "t"])],
)
def test_the_key_bar_shows_only_whole_hints(width, keys):
    async def scenario(pilot):
        screen = await drawn(pilot)
        await wait_until(pilot, lambda: shown_keys(screen) == keys)
        await pilot.pause()
        hints = {k.key: k.description for k in screen.query(FooterKey) if k.display}
        text = bar_text(screen)
        for key in keys:
            assert f" {key} {hints[key]}" in text
        assert PALETTE in text
        assert text.split("▏")[0].split() == " ".join(f"{k} {hints[k]}" for k in keys).split()

    run_app(app_on_the_demo(), scenario, size=(width, 32))


def test_the_key_bar_follows_the_window_and_the_open_tab():
    async def scenario(pilot):
        screen = await drawn(pilot)
        await wait_until(pilot, lambda: "b" not in shown_keys(screen))
        await pilot.resize_terminal(120, 32)
        await wait_until(pilot, lambda: shown_keys(screen) == list("ucbrpqt"))
        await pilot.resize_terminal(80, 24)
        await wait_until(pilot, lambda: shown_keys(screen) == list("ucrpq"))
        await press_within(pilot, "8")  # Errors has no u and no c, so there is room
        await wait_until(pilot, lambda: shown_keys(screen) == list("brpqt"))

    run_app(app_on_the_demo(), scenario, size=(80, 24))


def test_a_key_without_a_hint_still_works():
    """At 80 columns ``b`` and ``t`` have none; the palette's list of keys names them."""
    app = app_on_the_demo()

    async def scenario(pilot):
        screen = await drawn(pilot)
        await wait_until(pilot, lambda: not {"b", "t"} & set(shown_keys(screen)))
        assert {"b", "t"} <= set(screen.active_bindings)
        await press_within(pilot, "b")
        await wait_until(pilot, lambda: any(name == "bundle" for name, _ in app.bridge.calls))
        await wait_until(pilot, lambda: not reads_in_flight(app))
        await press_within(pilot, "t")
        await wait_until(pilot, lambda: bool(app.screen.query("#theme-list")))

    run_app(app, scenario, size=(80, 24))


def test_a_key_bar_with_grouped_keys_stays_as_textual_makes_it():
    """A group's parts aren't single hints to weigh: the bar is left alone, never broken."""
    move = Binding.Group("Move", compact=True)

    class Grouped(App):
        BINDINGS = [
            Binding("j", "down", "Down", group=move),
            Binding("k", "up", "Up", group=move),
            Binding("x", "extra", "A hint that has no room in a window this narrow"),
        ]

        def __init__(self, bar):
            super().__init__()
            self.bar = bar

        def compose(self):
            yield self.bar

        def action_down(self):
            """Nothing: a key needs an action to be shown."""

        action_up = action_extra = action_down

    def parts(bar):
        return [(type(w).__name__, type(w.parent) is KeyGroup, w.display) for w in bar.query("*")]

    seen = {}
    for bar in (Footer(), KeyBar()):

        async def scenario(pilot, bar=bar):
            await wait_until(pilot, lambda: bool(bar.query(FooterLabel)) and ready(bar))
            before = parts(bar)
            await pilot.resize_terminal(30, 10)
            await pilot.pause()
            seen[type(bar)] = (before, parts(bar))

        run_app(Grouped(bar), scenario, size=(40, 10))
    assert seen[KeyBar] == seen[Footer]
    assert ("FooterKey", True, True) in seen[KeyBar][0]


def test_the_nine_tab_labels_fit_in_80_columns():
    """With two-digit counts too: a label past the edge is out of sight, with no sign of it."""

    async def scenario(pilot):
        screen = await drawn(pilot)
        screen.post_message(CountsChanged(errors=99, pending=99))
        tabs = screen.query_one(TabbedContent)
        await wait_until(pilot, lambda: "99" in tabs.get_tab("tab-errors").label_text)
        await pilot.pause()
        regions = [tabs.get_tab(f"tab-{entry.id}").region for entry in NAV]
        assert sum(region.width for region in regions) <= 80
        assert regions[-1].right <= 80
        for entry, region in zip(NAV, regions, strict=True):
            label = tabs.get_tab(f"tab-{entry.id}").label_text
            assert region.width == len(label) + 1, label  # one space, and the label whole
        assert tabs.get_tab("tab-pending").label_text == "Pending (99)"

    run_app(app_on_the_demo(), scenario, size=(80, 24))
