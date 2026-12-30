"""From the app's window to the command's questions: ``embeddington`` whole, on a made-up machine.

`nothing_real` and `Box` keep it there: a command nobody told the fake about fails the test, no
program starts, and what the uninstall wants deleted is only written down.
"""

import asyncio
import io

import pytest
from rich.console import Console
from textual.widgets import Button

from installer import command, tui
from installer.engine.context import EngineContext
from installer.runner import RunResult
from installer.tui import bridge as bridge_module
from installer.tui import flows as flows_module
from installer.tui.app import EmbeddingtonApp
from installer.tui.bridge import Bridge
from installer.tui.control import ControlCenter
from installer.tui.demo import FakeBridge, FakeFlowRunner
from installer.tui.install.welcome import WelcomeScreen
from tests.installer.test_cli import ALL_GOOD, Recorder, make_deps
from tests.installer.tui.conftest import focus_and_press, on_top, press_within, wait_until
from tests.installer.tui.test_uninstall_screen import listed, texts
from tests.installer.uninstall_box import DELETE_DATA, QUESTIONS, READS, Box

DONE = RunResult(0, "", "")


class BoxBridge(FakeBridge):
    """The demo's bridge, but its uninstall list is read from the made-up machine."""

    def __init__(self, ctx):
        super().__init__()
        self.uninstall_list = Bridge(ctx).uninstall_list


@pytest.fixture
def machine(tmp_path, monkeypatch, nothing_real, ctx_factory):
    """Run ``embeddington`` on a `Box`: ``keys(pilot)`` in the app, then ``answers`` to the command.

    Returns:
        ``(box, open_app)``. ``open_app(keys, answers)`` gives the exit code, what was printed, and
        the answers nobody asked for.
    """
    box = Box(tmp_path, {DELETE_DATA: DONE})
    monkeypatch.setattr(tui, "choose_front_end", lambda **_how: "tui")
    ctx = ctx_factory(run=box.run)
    monkeypatch.setattr(EngineContext, "production", classmethod(lambda cls, *_a, **_k: ctx))
    monkeypatch.setattr(bridge_module, "Bridge", BoxBridge)
    monkeypatch.setattr(flows_module, "FlowRunner", FakeFlowRunner)
    real_run, failed = EmbeddingtonApp.run, []
    deps = make_deps(Recorder(state=ALL_GOOD)) | {"run_uninstall": box.uninstall}

    def open_app(keys, answers=()):
        left = list(answers)

        async def drive(pilot):
            try:
                await asyncio.wait_for(keys(pilot), 20)
            except BaseException as exc:  # `pytest.fail` too, or the app would go on for good
                failed.append(exc)
                pilot.app.exit()

        monkeypatch.setattr(
            EmbeddingtonApp,
            "run",
            lambda self: real_run(self, headless=True, size=(100, 32), auto_pilot=drive),
        )
        out = Console(file=io.StringIO(), width=300)
        code = command.main([], console=out, deps=deps, input_fn=lambda: left.pop(0))
        if failed:
            raise failed[0]
        return code, out.file.getvalue(), left

    yield box, open_app
    assert box.run.strangers == []


async def go_on(pilot):
    """The way on, with keys alone once the button is selected."""
    screen = await listed(pilot, pilot.app)
    pilot.app.rows = texts(screen.query_one("#uninstall-list"))
    await press_within(pilot, "shift+tab")
    await wait_until(pilot, lambda: pilot.app.focused is screen.query_one("#yes", Button))
    await press_within(pilot, "enter")


async def quit_app(pilot):
    await wait_until(pilot, lambda: on_top(pilot.app, ControlCenter))
    await press_within(pilot, "q")


def changes(box):
    """The commands that weren't only a look."""
    return [call for call in box.run.calls if not call.startswith(tuple(READS))]


@pytest.mark.parametrize("no", ["", "n"])
def test_every_answer_no_leaves_everything_there_and_the_app_opens_again(machine, no):
    box, open_app = machine
    before = box.files()
    code, printed, left = open_app(go_on, [no] * QUESTIONS)
    assert (code, left) == (0, [])
    assert "Removed: nothing" in printed
    assert changes(box) == [] and box.deleted == [] and box.files() == before
    code, printed, _ = open_app(quit_app)
    assert (code, printed) == (0, "")


def test_the_window_and_the_command_list_the_same(machine):
    box, open_app = machine
    seen = []

    async def keys(pilot):
        await go_on(pilot)
        seen.extend(pilot.app.rows.splitlines())

    _, printed, _ = open_app(keys, ["n"] * QUESTIONS)
    rows = [
        line.removeprefix("  • ")
        for line in printed.split("Stop and remove")[0].splitlines()
        if line.startswith("  • ")
    ]
    told = [f"{text}  {word.strip()}" for word, text in zip(seen[::2], seen[1::2], strict=True)]
    assert [" ".join(row.split()) for row in rows] == [" ".join(row.split()) for row in told]
    assert any(str(box.repo) in row for row in rows)


def test_delete_typed_once_removes_the_data_alone(machine):
    box, open_app = machine
    before = box.files()
    code, printed, left = open_app(go_on, ["n", "n", "delete", "n", "n"])
    assert (code, left) == (0, [])
    assert changes(box) == [DELETE_DATA]
    assert box.deleted == [] and box.files() == before
    assert "Removed: data_volumes" in printed


@pytest.mark.parametrize("word", ["y", "yes", "Delete", "delete it", "remove"])
def test_another_word_keeps_the_data_and_the_folder(machine, word):
    box, open_app = machine
    code, printed, _ = open_app(go_on, ["n", "n", word, "n", word])
    assert code == 0 and "Removed: nothing" in printed
    assert changes(box) == [] and box.deleted == []


def test_the_folder_goes_last_and_only_when_delete_is_typed_for_it(machine):
    box, open_app = machine
    code, printed, _ = open_app(go_on, ["n", "n", "n", "n", "delete"])
    assert code == 0 and "Removed: clone" in printed
    assert changes(box) == [] and box.deleted == [str(box.repo)]  # the fake `execv` wrote it down


@pytest.mark.parametrize("key", ["enter", "escape"])
def test_keep_asks_nothing(machine, key):
    box, open_app = machine

    async def keys(pilot):
        await listed(pilot, pilot.app)
        await press_within(pilot, key)
        await quit_app(pilot)

    code, printed, _ = open_app(keys)
    assert (code, printed) == (0, "")
    assert changes(box) == [] and box.deleted == []


def test_a_fresh_installs_app_can_uninstall_too(machine, monkeypatch):
    """The app that opened on the install flow shows the control center once it is done."""
    box, open_app = machine
    monkeypatch.setattr(BoxBridge, "installed", lambda self: False)

    async def keys(pilot):
        await wait_until(pilot, lambda: on_top(pilot.app, WelcomeScreen))
        pilot.app.show_control_center()
        await wait_until(pilot, lambda: on_top(pilot.app, ControlCenter))
        await go_on(pilot)

    code, printed, left = open_app(keys, ["n"] * QUESTIONS)
    assert (code, left) == (0, []) and "Removed: nothing" in printed


def test_the_button_is_reached_with_tab_alone(machine):
    box, open_app = machine

    async def keys(pilot):
        await wait_until(pilot, lambda: on_top(pilot.app, ControlCenter))
        await press_within(pilot, "6")
        button = pilot.app.screen.query_one("#uninstall", Button)
        for _ in range(5):
            await press_within(pilot, "tab")
            if button.has_focus:
                break
        await focus_and_press(pilot, button, "enter")
        await wait_until(pilot, lambda: pilot.app.screen.query("#uninstall-list"))
        await press_within(pilot, "escape")
        await quit_app(pilot)

    assert open_app(keys)[0] == 0
