"""A window that asks a question opens on its safe answer, and on nothing else first.

Textual selects a window's first control as it opens. Moving the selection from ``on_mount``
comes a turn of the message loop later, so for that moment an Enter pressed the first button:
**Yes**, in the windows that ask whether to stop a run.
"""

import pytest
from textual.app import App
from textual.screen import Screen
from textual.widgets import Button

from installer.tui.control.common import RepairConfirm, StopRunConfirm
from installer.tui.control.releases import DropConfirm
from installer.tui.control.uninstall import UninstallScreen
from installer.tui.demo import FakeBridge
from installer.tui.install.run import StopConfirm
from tests.installer.tui.conftest import on_top, press_within, run_app, wait_until


@pytest.mark.parametrize(
    "window, safe",
    [
        (StopConfirm, "no"),
        (StopRunConfirm, "no"),
        (lambda: RepairConfirm(on_wsl2=True), "no"),
        (lambda: UninstallScreen(FakeBridge()), "no"),
        (lambda: DropConfirm("Drop zurich?", ["7 points are gone"]), "cancel"),
    ],
    ids=["stop an install", "stop a run", "repair", "uninstall", "drop a release"],
)
def test_the_safe_answer_is_the_only_one_selected_while_the_window_opens(monkeypatch, window, safe):
    selected, answers = [], []
    real = Screen.set_focus

    def watched(self, widget, *args, **kwargs):
        if widget is not None:
            selected.append(widget.id)
        return real(self, widget, *args, **kwargs)

    monkeypatch.setattr(Screen, "set_focus", watched)
    app = App()

    async def scenario(pilot):
        modal = window()
        app.push_screen(modal, answers.append)
        await wait_until(pilot, lambda: on_top(app, type(modal)))
        assert app.focused is modal.query_one(f"#{safe}", Button)
        assert set(selected) == {safe}
        await press_within(pilot, "enter")
        await wait_until(pilot, lambda: answers)
        assert answers == [False]

    run_app(app, scenario)
