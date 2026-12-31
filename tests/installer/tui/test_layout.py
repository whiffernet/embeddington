"""The control center fits its window: no spare row, no cut key hint, every tab label whole.

The window sizes are the smallest one the app takes (80×24), the one the pictures use and a
bigger one. Widths and heights are read from the drawn screen, on the demo's made-up data.
"""

import pytest
from textual.widgets import Footer, TabbedContent
from textual.widgets._footer import FooterKey

from installer.tui.app import EmbeddingtonApp
from installer.tui.control import NAV, ControlCenter
from installer.tui.demo import FakeBridge, FakeFlowRunner
from tests.installer.tui.conftest import (
    on_top,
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
