"""The test harness closes an app the way a person does, so late results land as they would.

A person leaves the app through ``App.exit`` (q, Ctrl+Q, the Quit button): from then on
every widget's ``is_attached`` is False, so a worker result that lands while the screens are
being taken down returns early. Textual's ``run_test`` instead tears the app down without
``exit``: while it removes a screen's widgets (children first), a tab is still "attached"
and a late read can look for a panel that is already gone. ``run_app`` exits first.
"""

from textual.app import App, ComposeResult
from textual.widgets import Static

from tests.installer.tui.conftest import HARNESS_CLOSE, press_within, run_app, wait_until


class Probe(Static):
    """Records whether it still counts as attached when it is taken down."""

    def __init__(self, seen: list[bool]) -> None:
        super().__init__("probe")
        self.seen = seen

    def on_unmount(self) -> None:
        self.seen.append(self.is_attached)


class Host(App):
    """One probe on the default screen; q quits like the real app's q."""

    BINDINGS = [("q", "quit", "Quit")]

    def __init__(self, seen: list[bool]) -> None:
        super().__init__()
        self.seen = seen

    def compose(self) -> ComposeResult:
        yield Probe(self.seen)


def test_run_app_closes_the_app_as_a_person_does():
    seen: list[bool] = []
    app = Host(seen)

    async def scenario(pilot):
        await wait_until(pilot, lambda: app.query(Probe))

    run_app(app, scenario)
    assert seen == [False]  # taken down after exit: a late result would return early
    assert app.return_code == HARNESS_CLOSE  # and never mistaken for the app quitting itself


def test_a_person_quitting_takes_the_app_down_the_same_way():
    seen: list[bool] = []
    app = Host(seen)

    async def scenario(pilot):
        await wait_until(pilot, lambda: app.query(Probe))
        await press_within(pilot, "q")
        await wait_until(pilot, lambda: not app.is_running)

    run_app(app, scenario)
    assert seen == [False]
    assert app.return_code == 0
