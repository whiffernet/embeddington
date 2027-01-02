"""**Uninstall…** on the Paths tab: the list, the two ways out of it, and what holds it back.

Nothing here can reach a real uninstall: the app runs on the demo's doubles, and the tests that go
on through the command use the made-up machine of `tests.installer.uninstall_box`.
"""

import asyncio
import contextlib
import signal
import threading

import pytest
from textual.app import App
from textual.containers import VerticalScroll
from textual.widgets import Button

from installer import uninstall
from installer.tui import app as app_module
from installer.tui.app import UNINSTALL, EmbeddingtonApp
from installer.tui.bridge import make_card
from installer.tui.control import ControlCenter
from installer.tui.control import common as common_module
from installer.tui.control.common import BUSY_TEXT
from installer.tui.control.paths import SAVING_TEXT, PathsTab
from installer.tui.control.uninstall import READING, UninstallScreen
from installer.tui.demo import DEMO_NOW, FakeBridge, FakeFlowRunner, block
from installer.tui.review import ReviewModal
from installer.tui.widgets import CardView, StateWord
from tests.installer.tui.conftest import (
    focus_and_press,
    mounted,
    on_top,
    press_within,
    run_app,
    wait_until,
)
from tests.installer.tui.test_claude_containers_paths import notes, open_paths, texts

NEXT = (
    "Nothing is removed yet. The app closes, and the terminal asks before it removes anything. "
    "Enter keeps it; your data and the folder go only when you type delete."
)
NEXT_UNREAD = (
    "Nothing is removed yet. The app closes, and the terminal looks again and asks before it "
    "removes anything. Enter keeps it; your data and the folder go only when you type delete."
)
SMALL = (80, 24)


@pytest.fixture(autouse=True)
def demo_clock(monkeypatch):
    """Relative times read the demo's fixed clock."""
    monkeypatch.setattr(common_module, "now", lambda: DEMO_NOW)


class HeldBridge(FakeBridge):
    """The demo's bridge, with some calls that don't answer until ``let_go`` is set."""

    def __init__(self, *held):
        super().__init__()
        self.held = held
        self.waiting = set()
        self.let_go = threading.Event()

    def _call(self, name, *args):
        if name in self.held:
            self.waiting.add(name)
            self.let_go.wait(8)
        return super()._call(name, *args)


def make_app(bridge=None, *scripts):
    return EmbeddingtonApp(bridge or FakeBridge(), FakeFlowRunner(list(scripts)), start="control")


def said(node):
    return " ".join(texts(node).split())


def messages(app):
    return [note.message for note in notes(app)]


async def ask(pilot, app):
    """Press **Uninstall…** on the Paths tab and wait for the window."""
    tab = await open_paths(pilot, app)
    await focus_and_press(pilot, tab.query_one("#uninstall", Button), "enter")
    await wait_until(pilot, lambda: on_top(app, UninstallScreen))
    return app.screen


async def listed(pilot, app):
    """The window, once its list is there."""
    screen = await ask(pilot, app)
    await wait_until(pilot, lambda: mounted(screen, "#uninstall-list .item"))
    await wait_until(pilot, lambda: not screen.query_one("#yes", Button).disabled)
    return screen


async def go_on(pilot, app, screen):
    """Move from Keep to the way on, press it and wait for the app's end."""
    assert app.focused is screen.query_one("#no", Button)
    await press_within(pilot, "shift+tab")
    await wait_until(pilot, lambda: app.focused is screen.query_one("#yes", Button))
    await press_within(pilot, "enter")
    await wait_until(pilot, lambda: app.return_code is not None)


# ---- the list --------------------------------------------------------------------------


def test_the_button_shows_the_list_and_removes_nothing():
    app = make_app()

    async def scenario(pilot):
        tab = await open_paths(pilot, app)
        assert str(tab.query_one("#uninstall", Button).label) == "Uninstall…"
        screen = await listed(pilot, app)
        rows = list(screen.query(".uninstall-row"))
        items = app.bridge.uninstall_data["items"]
        assert [said(row) for row in rows] == [
            f"{item['word']} {item['label']} ({item['detail']})" for item in items
        ]
        words = {word.word: word for word in screen.query(StateWord)}
        assert words["irreversible"].has_class("bad") and words["recoverable"].has_class("ok")
        assert words["info"].has_class("note")
        assert said(screen.query_one("#uninstall-next").parent).count(NEXT) == 1
        buttons = [str(button.label) for button in screen.query(Button)]
        assert buttons == ["Close the app and go on", "Keep embeddington"]
        assert app.focused is screen.query_one("#no", Button)

    run_app(app, scenario)
    assert app.return_value is None
    assert app.flows.runs == []
    assert not {"set_setting", "approve", "reject"} & {name for name, _ in app.bridge.calls}


def test_what_couldnt_be_looked_at_is_shown_whole():
    """On WSL2 it ends in what to do in Windows, after two folders."""
    app = make_app()
    long = f"Claude on Windows may still have it: {'/a folder' * 60}. Delete that entry."
    app.bridge.uninstall_data["unseen"] = [long]

    async def scenario(pilot):
        screen = await listed(pilot, app)
        assert long in said(screen.query_one("#uninstall-list"))

    run_app(app, scenario)


@pytest.mark.parametrize("key", ["enter", "escape"])
def test_keep_and_escape_go_back_to_the_app(key):
    app = make_app()

    async def scenario(pilot):
        await listed(pilot, app)
        await press_within(pilot, key)
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        assert app.return_code is None
        await listed(pilot, app)  # and it can be asked again

    run_app(app, scenario)
    assert app.return_value is None


def test_the_way_on_ends_the_app_with_its_own_answer():
    app = make_app()

    async def scenario(pilot):
        await go_on(pilot, app, await listed(pilot, app))

    run_app(app, scenario)
    assert (app.return_value, app.return_code) == (UNINSTALL, 0)


@pytest.mark.parametrize(
    "end, code, says", [(UNINSTALL, 0, True), (UNINSTALL, 129, False), (None, 0, False)]
)
def test_only_an_end_that_leads_to_the_questions_says_so(monkeypatch, capsys, end, code, says):
    async def ended(self, **_how):
        self.exit(end, return_code=code)
        return self.return_value

    monkeypatch.setattr(App, "run_async", ended)
    assert make_app().run() == end
    line = "The app has closed. The questions start once its last readings have ended.\n"
    assert capsys.readouterr().out == (line if says else "")


@pytest.mark.parametrize("slow", [True, False])
def test_an_end_that_waits_for_a_last_reading_says_so(monkeypatch, capsys, slow):
    """A database that is asked can't be interrupted, and by then the terminal is empty."""
    monkeypatch.setattr(app_module, "WAIT_BEFORE_SAYING", 0.02 if slow else 30)
    said = threading.Event()

    async def ended(self, **_how):
        self.exit()
        if slow:
            asyncio.get_running_loop().run_in_executor(None, said.wait, 10)

    show = print
    monkeypatch.setattr(
        app_module, "print", lambda *a, **k: (show(*a, **k), said.set()), raising=False
    )
    monkeypatch.setattr(App, "run_async", ended)
    make_app().run()
    assert capsys.readouterr().out == (f"{app_module.STILL_READING}\n" if slow else "")


STOPS = (signal.SIGTSTP, signal.SIGCONT)


def answers():
    """What this process does on Ctrl-Z, and when it goes on after it."""
    return [signal.getsignal(s) for s in STOPS]


def answer_as_textual_does():
    for s in STOPS:
        signal.signal(s, lambda *_: None)


@pytest.fixture
def before(monkeypatch):
    """The answers from before the app; its driver sets its own, as the one for a terminal does."""
    build = App._build_driver

    def builds(self, **how):
        answer_as_textual_does()
        return build(self, **how)

    monkeypatch.setattr(App, "_build_driver", builds)
    were = answers()
    yield were
    for s, handler in zip(STOPS, were, strict=True):
        signal.signal(s, handler)


@pytest.mark.parametrize("end", ["uninstall", None, OSError("the terminal is gone")])
def test_the_apps_answers_to_ctrl_z_and_to_going_on_end_with_it(monkeypatch, before, end):
    """Textual leaves them in place: going on after the end would start the screen again."""

    async def ended(self, **_how):
        answer_as_textual_does()
        if isinstance(end, OSError):
            raise end
        self.exit(end)
        return self.return_value

    monkeypatch.setattr(App, "run_async", ended)
    with contextlib.suppress(OSError):
        assert make_app().run() == end
    assert answers() == before


def test_those_answers_end_at_the_exit_already_while_the_app_still_runs(before):
    """Textual gives the terminal back a moment before the app's end: a window can close then."""
    app, seen = make_app(), []

    async def drive(pilot):
        await wait_until(pilot, lambda: app.screen.query(PathsTab))
        assert answers() != before
        for code in (0, 129):  # a second one, from a window that closed
            app.exit(return_code=code)
            seen.append((app.is_running, answers()))

    app.run(headless=True, size=(100, 32), auto_pilot=drive)
    assert seen == [(True, before), (True, before)] and app.return_code == 129
    assert answers() == before


def test_an_exit_before_or_after_the_run_leaves_everyones_answers_alone(before):
    app = make_app()
    app.exit()
    assert answers() == before
    app.run(headless=True, size=(100, 32))
    assert answers() == before
    answer_as_textual_does()
    since = answers()
    app.exit()
    assert answers() == since


def test_quitting_from_the_window_is_no_way_on():
    app = make_app()

    async def scenario(pilot):
        await listed(pilot, app)
        await press_within(pilot, "ctrl+q")
        await wait_until(pilot, lambda: app.return_code is not None)

    run_app(app, scenario)
    assert (app.return_value, app.return_code) == (None, 0)


def test_the_window_says_that_it_is_reading_and_waits_with_the_way_on():
    bridge = HeldBridge("uninstall_list")
    app = make_app(bridge)

    async def scenario(pilot):
        screen = await ask(pilot, app)
        await wait_until(pilot, lambda: bridge.waiting)
        assert READING in said(screen) and NEXT not in said(screen)
        assert screen.query_one("#yes", Button).disabled
        assert app.focused is screen.query_one("#no", Button)
        await press_within(pilot, "shift+tab", "enter")
        assert app.return_code is None
        bridge.let_go.set()
        await wait_until(pilot, lambda: mounted(screen, ".uninstall-row"))
        assert READING not in said(screen) and NEXT in said(screen)

    run_app(app, scenario)


@pytest.mark.parametrize(
    "broken",
    [
        {"fail": make_card("EMB-99", "Something unexpected went wrong (OSError).", "Report it.")},
        {"data": None},
        {"data": {"items": [{"label": "x"}], "unseen": []}},
        {
            "data": {
                "items": [{"label": "x", "detail": "y", "kind": "?", "word": "z"}],
                "unseen": [],
            }
        },
    ],
    ids=["failed", "nothing", "half an item", "a kind nobody knows"],
)
def test_without_a_list_the_window_says_so_and_the_way_on_is_open(broken):
    bridge = FakeBridge()
    if "fail" in broken:
        bridge.fail["uninstall_list"] = broken["fail"]
    else:
        bridge.uninstall_data = broken["data"]
    app = make_app(bridge)

    async def scenario(pilot):
        screen = await ask(pilot, app)
        await wait_until(pilot, lambda: mounted(screen, "CardView"))
        assert "EMB-99" in said(screen.query_one(CardView))
        assert NEXT_UNREAD in said(screen) and NEXT not in said(screen)
        assert READING not in said(screen)
        await go_on(pilot, app, screen)

    run_app(app, scenario)
    assert app.return_value == UNINSTALL


def test_what_couldnt_be_read_is_said_above_the_list():
    bridge = FakeBridge()
    bridge.uninstall_data["unseen"] = [uninstall.CRONTAB_UNREAD]
    app = make_app(bridge)

    async def scenario(pilot):
        screen = await listed(pilot, app)
        shown = said(screen.query_one("#uninstall-list"))
        assert shown.startswith(uninstall.CRONTAB_UNREAD)
        assert "the clone at" in shown and NEXT in said(screen)

    run_app(app, scenario)


def test_names_from_the_computer_are_plain_text():
    bridge = FakeBridge()
    bridge.uninstall_data["items"][0].update(label="[red]x[/] \x1b[31mred\nnew", detail="d" * 5000)
    app = make_app(bridge)

    async def scenario(pilot):
        screen = await listed(pilot, app)
        first = texts(screen.query(".uninstall-row").first())
        assert "[red]x[/]" in first and "\x1b" not in first
        assert "new" in said(screen) and first.count("d" * 50) < 10

    run_app(app, scenario)


def test_the_window_fits_a_small_terminal_and_its_list_moves_with_the_arrows():
    app = make_app()

    async def scenario(pilot):
        screen = await listed(pilot, app)
        listing = screen.query_one("#uninstall-list", VerticalScroll)
        for shown in ("#uninstall-ask", "#uninstall-next", "#yes", "#no"):
            assert screen.region.contains_region(screen.query_one(shown).region), shown
        assert listing.size.height >= 5 and listing.max_scroll_y > 0
        assert screen.query_one("#uninstall-next").size.height * 72 >= len(NEXT)  # all of it
        await press_within(pilot, "down")
        await wait_until(pilot, lambda: listing.scroll_y == 1)
        await press_within(pilot, "pagedown", "pagedown", "pagedown")
        await wait_until(pilot, lambda: listing.scroll_y == listing.max_scroll_y)
        await press_within(pilot, "up")
        await wait_until(pilot, lambda: listing.scroll_y == listing.max_scroll_y - 1)
        assert app.focused is screen.query_one("#no", Button)

    run_app(app, scenario, size=SMALL)


def test_two_presses_open_one_window():
    app = make_app()

    async def scenario(pilot):
        tab = await open_paths(pilot, app)
        button = tab.query_one("#uninstall", Button)
        button.press()
        button.press()
        await wait_until(pilot, lambda: on_top(app, UninstallScreen))
        await pilot.pause()
        assert [type(screen) for screen in app.screen_stack] == [ControlCenter, UninstallScreen]

    run_app(app, scenario)


# ---- what holds it back ----------------------------------------------------------------


@pytest.mark.parametrize(
    "tab, verb",
    [("home", "update"), ("home", "check"), ("errors", "repair"), ("releases", "release")],
)
def test_a_run_on_any_tab_comes_first(tab, verb):
    app = make_app(None, [block()])

    async def scenario(pilot):
        paths = await open_paths(pilot, app)
        app.screen.query_one(f"#{tab}").start_flow(verb, ["anything"])
        await wait_until(pilot, lambda: app.flows.blocked)
        await focus_and_press(pilot, paths.query_one("#uninstall", Button), "enter")
        await wait_until(pilot, lambda: BUSY_TEXT in messages(app))
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        assert app.return_code is None
        app.flows.release()
        await wait_until(pilot, lambda: not app.screen.flow_running)
        await listed(pilot, app)

    run_app(app, scenario)


def test_a_run_that_started_behind_the_window_comes_first():
    # Connect Claude Desktop reads Pending before its run starts, and the tab can be left by then.
    app = make_app(None, [block()])

    async def scenario(pilot):
        screen = await listed(pilot, app)
        app.screen_stack[0].query_one("#home").start_flow("update")
        await wait_until(pilot, lambda: app.flows.blocked)
        await press_within(pilot, "shift+tab")
        await wait_until(pilot, lambda: app.focused is screen.query_one("#yes", Button))
        await press_within(pilot, "enter")
        await wait_until(pilot, lambda: BUSY_TEXT in messages(app))
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        assert app.return_code is None
        app.flows.release()

    run_app(app, scenario)
    assert app.return_value is None


@pytest.mark.parametrize(
    "held, start",
    [
        ("set_setting", lambda app: app.screen.query_one("#updates").save_setting("ui.theme", "x")),
        ("set_setting", lambda app: app._on_theme_picked("phosphor")),
        ("bundle", lambda app: app.screen.query_one("#home").copy_for_claude()),
    ],
    ids=["a setting", "the theme", "the bundle"],
)
def test_what_is_being_saved_comes_first(held, start):
    bridge = HeldBridge(held)
    app = make_app(bridge)

    async def scenario(pilot):
        tab = await open_paths(pilot, app)
        start(app)
        await wait_until(pilot, lambda: bridge.waiting)
        await focus_and_press(pilot, tab.query_one("#uninstall", Button), "enter")
        await wait_until(pilot, lambda: SAVING_TEXT in messages(app))
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        bridge.let_go.set()

    run_app(app, scenario)


def test_the_button_is_out_of_reach_while_a_change_is_applied():
    bridge = HeldBridge("approve")
    app = make_app(bridge)

    async def scenario(pilot):
        tab = await open_paths(pilot, app)
        app.push_screen(ReviewModal(bridge, bridge.proposals[0].id))
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        review = app.screen
        await wait_until(pilot, lambda: not review.query_one("#approve", Button).disabled)
        await focus_and_press(pilot, review.query_one("#approve", Button), "enter")
        await wait_until(pilot, lambda: bridge.waiting)
        await press_within(pilot, "escape", "6", "tab", "enter")
        assert app.screen is review and review.working
        assert app.focused is None or app.focused.screen is review
        assert not tab.query_one("#uninstall", Button).has_focus
        bridge.let_go.set()
        await wait_until(pilot, lambda: on_top(app, ControlCenter))

    run_app(app, scenario)
