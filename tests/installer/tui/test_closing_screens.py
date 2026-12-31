"""A late result for a screen that is being closed changes nothing and raises nothing (R23).

When a screen is popped or dismissed, Textual removes its widgets children first and only
then the screen. In between, the screen still counts as attached (``is_attached`` is True)
while the widgets a late worker result looks for are already gone. These tests land each
late result in exactly that window, deterministically: a subclass delivers it from the
closing node's own ``on_unmount``, which Textual runs after that node's children are
removed and before the node itself is detached. Nothing here waits on a clock.
"""

from pathlib import Path

import pytest
from textual.app import App, ComposeResult
from textual.screen import Screen

from installer.tui.bridge import BridgeError, PathCheck, make_card
from installer.tui.control.uninstall import UninstallScreen
from installer.tui.demo import FakeBridge, FakeFlowRunner, block
from installer.tui.install import Answers
from installer.tui.install.choices import ChoicesScreen, SelectModal
from installer.tui.install.done import WaitingItems, waiting_items
from installer.tui.install.pickers import FolderPicker
from installer.tui.install.run import RunScreen
from installer.tui.install.welcome import WelcomeScreen
from installer.tui.review import ReviewModal
from tests.installer.tui.conftest import on_top, ready, run_app, wait_until

CARD = make_card("EMB-21", "The container runtime didn't answer.", "Start it, then try again.")
PAUSED = {"pending": [{"id": "runtime-install-ab12cd", "title": "Install Colima"}]}


class Late:
    """What a late result did when it landed mid-close."""

    def __init__(self) -> None:
        self.landed = False
        self.errors: list[BaseException] = []


def late(cls, deliver, seen: Late):
    """``cls`` with ``deliver(self)`` run from its own ``on_unmount``: the close's window."""

    class LateResult(cls):
        def on_unmount(self) -> None:
            try:
                deliver(self)
            except Exception as exc:  # noqa: BLE001 - recorded, so the test can show it
                seen.errors.append(exc)
            finally:
                seen.landed = True

    LateResult.__name__ = cls.__name__  # the screens' CSS is written for their own names
    return LateResult


class Host(App):
    """Opens one screen over a plain base screen, so the test can pop it."""

    def __init__(self, make) -> None:
        super().__init__()
        self.make = make
        self.bridge = FakeBridge()  # DoneScreen and ReviewModal fall back to the app's

    def on_mount(self) -> None:
        self.push_screen(self.make())


class Holder(Screen):
    """A plain screen holding one widget, for widget-level late results."""

    def __init__(self, widget) -> None:
        super().__init__()
        self.widget = widget

    def compose(self) -> ComposeResult:
        yield self.widget


def idle(app) -> bool:
    return not any(worker.is_running for worker in app.workers)


async def open_then_close(pilot, app, kind, seen: Late, settled=idle) -> None:
    """Wait until ``kind`` is on top with its own reads done, then pop it mid-nothing."""
    await wait_until(pilot, lambda: on_top(app, kind) and settled(app))
    app.pop_screen()
    await wait_until(pilot, lambda: seen.landed and not isinstance(app.screen, kind))


def closing(kind, make, deliver, settled=idle) -> Late:
    """Open the screen ``make`` builds, close it, and land ``deliver`` mid-close."""
    seen = Late()
    app = Host(lambda: late(kind, deliver, seen)(*make()))

    async def scenario(pilot):
        await open_then_close(pilot, app, kind, seen, settled)

    run_app(app, scenario)
    return seen


# ---- FolderPicker -----------------------------------------------------------------------


def picker_args():
    return (FakeBridge(), "~/embeddington")


def checked(app) -> bool:
    """The picker's first folder check is answered (the tree's own loader never stops)."""
    screen = app.screen
    return bool(screen.query("#folder-checks > *")) and not any(
        worker.is_running for worker in app.workers if worker.group == "folder-check"
    )


def test_folder_picker_late_checks_after_close_change_nothing():
    checks = [PathCheck("writable", "ok", "The folder can be created.")]
    seen = closing(
        FolderPicker,
        picker_args,
        lambda s: s._show_checks("~/embeddington", checks),
        settled=checked,
    )
    assert seen.errors == []


def test_folder_picker_late_card_after_close_changes_nothing():
    seen = closing(
        FolderPicker, picker_args, lambda s: s._show_card("~/embeddington", CARD), settled=checked
    )
    assert seen.errors == []


def test_folder_picker_debounce_firing_after_close_starts_nothing():
    bridge = FakeBridge()
    seen = closing(
        FolderPicker, lambda: (bridge, "~/e"), lambda s: s._start_check(), settled=checked
    )
    assert seen.errors == []
    assert [c for c in bridge.calls if c[0] == "check_dir"] == [("check_dir", ("~/e",))]


# ---- UninstallScreen --------------------------------------------------------------------


@pytest.mark.parametrize("answer", [FakeBridge().uninstall_list(), BridgeError(CARD)])
def test_uninstall_late_list_after_close_changes_nothing(answer):
    seen = closing(UninstallScreen, lambda: (FakeBridge(),), lambda s: s._arrived(answer))
    assert seen.landed and seen.errors == []


# ---- ChoicesScreen ----------------------------------------------------------------------


def choices_args():
    bridge = FakeBridge()
    return (bridge, bridge.plan())


def test_choices_late_state_folder_after_close_changes_nothing():
    seen = closing(ChoicesScreen, choices_args, lambda s: s._state_folder_ready("Data folder: x"))
    assert seen.errors == []


def test_choices_late_state_folder_failure_after_close_changes_nothing():
    seen = closing(ChoicesScreen, choices_args, lambda s: s._state_folder_failed(CARD))
    assert seen.errors == []


def test_choices_late_release_list_after_close_opens_no_picker():
    opened = []

    def deliver(screen):
        question = next(q for q in screen.questions if q["id"] == "releases")
        screen._push_release_picker(question, [], None)
        opened.extend(s for s in screen.app.screen_stack if isinstance(s, SelectModal))

    seen = closing(ChoicesScreen, choices_args, deliver)
    assert seen.errors == [] and opened == []


# ---- WelcomeScreen ----------------------------------------------------------------------


def welcome_args():
    return (FakeBridge(),)


def test_welcome_late_findings_after_close_change_nothing():
    seen = closing(WelcomeScreen, welcome_args, lambda s: s._show_table([]))
    assert seen.errors == []


def test_welcome_late_findings_card_after_close_changes_nothing():
    seen = closing(WelcomeScreen, welcome_args, lambda s: s._show_card(CARD))
    assert seen.errors == []


def test_welcome_late_plan_after_close_changes_nothing():
    plans = []

    def deliver(screen):
        screen.plan = None
        screen._plan_ready({"schema": 1})
        plans.append(screen.plan)

    seen = closing(WelcomeScreen, welcome_args, deliver)
    assert seen.errors == [] and plans == [None]


# ---- WaitingItems (on DoneScreen and RunScreen) -----------------------------------------


def waiting_closing(deliver) -> Late:
    seen = Late()
    items = waiting_items(PAUSED)
    app = Host(lambda: Holder(late(WaitingItems, deliver, seen)(FakeBridge(), items)))

    async def scenario(pilot):
        await open_then_close(pilot, app, Holder, seen)

    run_app(app, scenario)
    return seen


def test_waiting_items_late_statuses_after_close_change_nothing():
    seen = waiting_closing(lambda w: w._apply_statuses({"runtime-install-ab12cd": "applied"}, {}))
    assert seen.errors == []


def test_waiting_items_late_review_result_after_close_changes_nothing():
    seen = waiting_closing(lambda w: w._reviewed(0, "applied", "Installed it."))
    assert seen.errors == []


# ---- RunScreen --------------------------------------------------------------------------


def run_closing(tmp_path: Path, deliver) -> tuple[Late, FakeFlowRunner]:
    runner = FakeFlowRunner(state_dir=tmp_path).script(block())

    def make():
        return (runner, Answers({"runtime": "use"}), None)

    seen = closing(RunScreen, make, deliver, settled=lambda app: runner.blocked)
    return seen, runner


def test_run_late_log_line_after_close_changes_nothing(tmp_path):
    seen, _ = run_closing(tmp_path, lambda s: s._on_line("pulled qdrant"))
    assert seen.errors == []


def test_run_late_bundle_after_close_copies_nothing(tmp_path):
    copied = []

    def deliver(screen):
        screen.app.copy_to_clipboard = copied.append
        screen._bundle_ready("/tmp/bundle.txt", "CANARY bundle")

    seen, _ = run_closing(tmp_path, deliver)
    assert seen.errors == [] and copied == []


def test_run_late_bundle_failure_after_close_says_nothing(tmp_path):
    notes = []

    def deliver(screen):
        screen.app.notify = lambda text, **kw: notes.append(text)
        screen._bundle_failed(CARD)

    seen, _ = run_closing(tmp_path, deliver)
    assert seen.errors == [] and notes == []


# ---- ReviewModal ------------------------------------------------------------------------


def test_review_late_preview_after_a_close_it_did_not_start_changes_nothing():
    """Closed from outside (``pop_until_active``, a pop), so its own ``closed`` flag is unset."""
    bridge = FakeBridge()
    pid = bridge.proposals[0].id
    prepared = bridge.prepare(pid)
    seen = closing(
        ReviewModal,
        lambda: (bridge, pid),
        lambda s: s._show_preview(prepared),
        settled=lambda app: ready(app.screen) and idle(app),
    )
    assert seen.errors == []
