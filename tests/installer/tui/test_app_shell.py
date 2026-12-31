"""The app shell: five themes, the saved theme, the theme picker, the size notice, quitting."""

import dataclasses
import signal
import threading

import pytest
from textual.app import App
from textual.command import CommandList, CommandPalette
from textual.widgets import Button, Static

from installer.engine import bundle, metrics, reading
from installer.errors import SetupError
from installer.runner import RunResult, TimeoutExpired
from installer.tui.app import EmbeddingtonApp, SizeNotice, ThemePicker
from installer.tui.bridge import Bridge, BridgeError
from installer.tui.control import ControlCenter
from installer.tui.control.claude import ClaudeTab
from installer.tui.control.containers import ContainersTab
from installer.tui.control.data import DataTab
from installer.tui.control.home import HomeTab
from installer.tui.control.paths import PathsTab
from installer.tui.control.pending import PendingTab
from installer.tui.control.releases import ReleasesTab
from installer.tui.control.updates import UpdatesTab
from installer.tui.demo import CHECK_DOC, FakeBridge, FakeFlowRunner, result
from installer.tui.install import InstallFlow, WelcomeScreen
from installer.tui.review import ReviewModal
from installer.tui.themes import DEFAULT_THEME, THEMES
from tests.installer.conftest import StoreWire
from tests.installer.tui.conftest import (
    HOLD,
    HeldReads,
    mounted,
    on_top,
    press_within,
    reads_in_flight,
    ready,
    run_app,
    wait_until,
)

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
        await wait_until(pilot, lambda: on_top(app, ControlCenter))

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
        await wait_until(pilot, lambda: on_top(app, ControlCenter))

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
        await wait_until(pilot, lambda: on_top(app, ControlCenter))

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
        await wait_until(pilot, lambda: on_top(app, WelcomeScreen))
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


# ---- one read per refresh: the real bridge under the whole app -----------------------------

METRICS_TABS = (HomeTab, DataTab, ContainersTab, PathsTab, ReleasesTab)
STATUS_TABS = (HomeTab, UpdatesTab, ClaudeTab, ReleasesTab)
# The engine's own reads, before a test holds them: where each is, and what it is.
REAL = {
    "metrics": ("metrics.collect", metrics.collect),
    "status": ("bundle.status_document", bundle.status_document),
}


class Engine:
    """The real `Bridge` on an engine whose slow reads the test holds.

    Attributes:
        bridge: The bridge.
        metrics: `metrics.collect`, held.
        status: `bundle.status_document`, held.
    """

    def __init__(self, ctx, monkeypatch) -> None:
        canned = FakeBridge()
        self.bridge = Bridge(ctx)
        self.metrics = HeldReads(canned.metrics())
        self.status = HeldReads(canned.status())
        # The rest would look at this computer, or at the network. What isn't here reads files
        # under the state folder, which is the test's own.
        for target, answer in {
            "metrics.collect": self.metrics,
            "bundle.status_document": self.status,
            "bundle.logs_report": lambda *_, **__: canned.logs("qdrant", 5),
            "findings.collect_findings": lambda *_: canned.findings(),
            "settings.view": lambda *_: canned.settings(),
            "paths.check_install_dir": lambda *_, **__: [],
        }.items():
            monkeypatch.setattr(f"installer.engine.{target}", answer)
        monkeypatch.setattr(
            "installer.release_choice.read_offered", lambda *_: canned.offered_releases()
        )

    def reads(self):
        """How often metrics and status were read."""
        return self.metrics.count, self.status.count


@pytest.fixture
def engine(ctx_factory, monkeypatch):
    """An engine whose reads the test holds; none is left waiting when the test ends."""
    made = Engine(ctx_factory(), monkeypatch)
    yield made
    made.metrics.open_all()
    made.status.open_all()


def read_numbers(app, source, tabs):
    """Which read each tab shows for ``source``: its number, or a failed one's code."""
    shown = [app.screen.query_one(tab).data.get(source) for tab in tabs]
    return [one.card["code"] if isinstance(one, BridgeError) else one["n"] for one in shown]


async def all_read(pilot, engine=None, rounds=1):
    """Wait until the control center is up, so many rounds have read, and no tab waits."""
    if engine is not None:
        await wait_until(pilot, lambda: engine.metrics.count >= rounds)
    await wait_until(pilot, lambda: on_top(pilot.app, ControlCenter))
    tabs = {*METRICS_TABS, *STATUS_TABS}
    await wait_until(pilot, lambda: all(pilot.app.screen.query_one(tab).data for tab in tabs))
    await wait_until(pilot, lambda: not reads_in_flight(pilot.app))


async def all_wait_again(pilot):
    """Wait until every tab with metrics was told to read again while it still reads."""
    tabs = [pilot.app.screen.query_one(tab) for tab in METRICS_TABS]
    await wait_until(pilot, lambda: all("metrics" in tab._again for tab in tabs))


def test_r_asks_the_engine_once_for_the_whole_app(engine):
    app = EmbeddingtonApp(engine.bridge, FakeFlowRunner())
    engine.metrics.open_all()
    engine.status.open_all()

    async def scenario(pilot):
        await all_read(pilot, engine)
        assert engine.reads() == (1, 1)
        await press_within(pilot, "r")
        await all_read(pilot, engine, rounds=2)
        assert engine.reads() == (2, 2)
        assert read_numbers(app, "metrics", METRICS_TABS) == [2] * 5
        assert read_numbers(app, "status", STATUS_TABS) == [2] * 4

    run_app(app, scenario)


class Stuck:
    """A ``run`` in which one command answers only once the test has mended it."""

    def __init__(self, command) -> None:
        self.command = command
        self.mended = threading.Event()

    def __call__(self, cmd, *, timeout=None, **_how):
        if " ".join(cmd).startswith(self.command) and not self.mended.wait(timeout or HOLD):
            assert timeout, f"{self.command} would hang for good"
            raise TimeoutExpired(cmd, timeout)
        return RunResult(0, "", "")


@pytest.mark.parametrize(
    ("command", "source", "tabs", "late"),
    [
        ("docker system df", "metrics", METRICS_TABS, {"volumes": None}),
        ("docker info", "status", STATUS_TABS, {"docker": "unknown"}),
    ],
)
def test_one_hanging_command_never_keeps_the_app_reading(
    engine, monkeypatch, command, source, tabs, late
):
    """The tabs share one read, so without a limit all of them would wait, and `r` with them."""
    StoreWire(monkeypatch)
    monkeypatch.setattr(reading, "COMMAND_SECONDS", 0.2)
    monkeypatch.setattr(reading, "VOLUMES_SECONDS", 0.2)
    monkeypatch.setattr(f"installer.engine.{REAL[source][0]}", REAL[source][1])
    stuck = Stuck(command)
    engine.bridge.ctx = dataclasses.replace(engine.bridge.ctx, run=stuck)
    consumer = engine.bridge.ctx.repo_root / "consumer"
    consumer.mkdir(parents=True)
    (consumer / ".env").write_text("ARANGO_ROOT_PASSWORD=pw\n")
    engine.metrics.open_all()
    engine.status.open_all()
    app = EmbeddingtonApp(engine.bridge, FakeFlowRunner())

    def shown():
        docs = [app.screen.query_one(tab).data[source] for tab in tabs]
        docs = [doc[0] if isinstance(doc, tuple) else doc for doc in docs]
        return [{k: (doc if k in doc else doc["stack"])[k] for k in late} for doc in docs]

    async def scenario(pilot):
        await all_read(pilot)
        assert shown() == [late] * len(tabs)
        stuck.mended.set()
        await press_within(pilot, "r")
        await wait_until(pilot, lambda: late not in shown())
        await all_read(pilot)

    run_app(app, scenario)


def test_a_finished_run_makes_the_whole_app_read_once(engine):
    app = EmbeddingtonApp(engine.bridge, FakeFlowRunner([[result(0, CHECK_DOC)]]))
    engine.metrics.open_all()
    engine.status.open_all()

    async def scenario(pilot):
        await all_read(pilot, engine)
        await press_within(pilot, "c")
        await all_read(pilot, engine, rounds=2)
        assert engine.reads() == (2, 2)
        assert read_numbers(app, "metrics", METRICS_TABS) == [2] * 5

    run_app(app, scenario)


@pytest.mark.parametrize("why", ["a run ends", "r"])
def test_a_refresh_during_an_older_read_ends_with_the_newer_answer(engine, why):
    flows = FakeFlowRunner([[result(0, CHECK_DOC)]])
    app = EmbeddingtonApp(engine.bridge, flows)
    engine.status.open_all()

    async def scenario(pilot):
        await wait_until(pilot, engine.metrics.began[0].is_set)
        await press_within(pilot, "c" if why == "a run ends" else "r")
        await all_wait_again(pilot)
        assert not flows.running
        engine.metrics.let_go[0].set()  # what was true before
        await wait_until(pilot, lambda: engine.metrics.count == 2)
        engine.metrics.let_go[1].set()  # what is true now
        await all_read(pilot)
        assert read_numbers(app, "metrics", METRICS_TABS) == [2] * 5
        assert engine.metrics.count == 2

    run_app(app, scenario)


def test_a_failed_shared_read_shows_on_every_tab_and_r_asks_again(engine):
    app = EmbeddingtonApp(engine.bridge, FakeFlowRunner())
    engine.metrics.fail[1] = SetupError("EMB-21", "The runtime didn't answer.", "Start it.")
    engine.metrics.open_all()
    engine.status.open_all()

    def tabs_with_the_card():
        """The tabs that say it, as a card or (Releases) in a line under the table."""
        tabs = [app.screen.query_one(tab) for tab in METRICS_TABS]
        return [t for t in tabs if any("EMB-21" in str(s.render()) for s in t.query(Static))]

    async def scenario(pilot):
        await all_read(pilot, engine)
        assert read_numbers(app, "metrics", METRICS_TABS) == ["EMB-21"] * 5
        await wait_until(pilot, lambda: len(tabs_with_the_card()) == 5)
        assert engine.metrics.count == 1
        await press_within(pilot, "r")
        await all_read(pilot, engine, rounds=2)
        assert read_numbers(app, "metrics", METRICS_TABS) == [2] * 5
        await wait_until(pilot, lambda: not tabs_with_the_card())

    run_app(app, scenario)


def test_the_app_closes_while_its_tabs_wait_for_one_read(engine, joined):
    app = EmbeddingtonApp(engine.bridge, FakeFlowRunner())
    engine.status.open_all()

    async def scenario(pilot):
        await wait_until(pilot, lambda: joined.waiting() == 4)
        await press_within(pilot, "q")
        await wait_until(pilot, lambda: not app.is_running)
        assert engine.metrics.count == 1 and not engine.metrics.let_go[0].is_set()
        engine.metrics.let_go[0].set()  # one read ends, and with it every thread that is left

    run_app(app, scenario)
    assert app.return_code == 0
    assert engine.metrics.count == 1


# ---- a tab that refreshes itself after an action starts a round first ----------------------


class Rounds(FakeBridge):
    """The demo's bridge, with the start of each round in its ``calls``."""

    def new_round(self):
        super().new_round()
        self.calls.append(("new_round", ()))


SHARED_READS = ("status", "metrics")


def reads_and_rounds(bridge, since):
    """The rounds and the shared reads among the calls from number ``since`` on, in order."""
    names = [name for name, _ in bridge.calls[since:]]
    return [name for name in names if name in (*SHARED_READS, "new_round")]


async def open_review(pilot, tab):
    """Have ``tab`` put a change in Pending, and wait for its review."""
    app = pilot.app
    if isinstance(tab, ReleasesTab):
        await wait_until(pilot, lambda: ready(tab))
        tab._begin("add", "brazil", ["releases", "add", "brazil", "--yes", "--json"])
    elif isinstance(tab, ClaudeTab):
        tab.start_flow("desktop")
    else:
        tab.save_setting("updates.enabled", "off")
    await wait_until(pilot, lambda: on_top(app, ReviewModal))
    await wait_until(pilot, lambda: not app.screen.query_one("#approve", Button).disabled)
    # The run that led here, or the save, starts the second round: let its reads end first.
    await wait_until(pilot, lambda: app.bridge.calls.count(("new_round", ())) == 2)
    await wait_until(pilot, lambda: not any(t._inflight for t in app.screen_stack[0]._tabs))


def app_with_a_change(tab):
    """An app whose ``tab`` finds a change to review, once `open_review` is called."""
    bridge = Rounds()
    waiting = bridge.proposals[0].id
    doc = {
        ReleasesTab: {"kind": "release-change", "proposal_id": waiting},
        ClaudeTab: {"kind": "propose", "proposal": {"id": waiting, "status": "pending"}},
    }.get(tab)
    flows = FakeFlowRunner([[result(3, {"schema": 1, **doc})]] if doc else None)
    return EmbeddingtonApp(bridge, flows), bridge


def test_a_saved_setting_starts_a_round_before_its_tab_reads():
    bridge = Rounds()
    app = EmbeddingtonApp(bridge, FakeFlowRunner())

    async def scenario(pilot):
        await all_read(pilot)
        since = len(bridge.calls)
        app.screen.query_one(UpdatesTab).save_setting("updates.time", "07:30")
        await wait_until(pilot, lambda: reads_and_rounds(bridge, since)[-1:] == ["status"])
        await all_read(pilot)
        *looked, saved = bridge.calls[since : since + 3]
        # A time isn't changed beside a run.
        assert looked == [("background_run", ()), ("run_in_front", ())]
        assert saved == ("set_setting", ("updates.time", "07:30"))
        assert reads_and_rounds(bridge, since) == ["new_round", "status"]

    run_app(app, scenario)


@pytest.mark.parametrize("kind", [UpdatesTab, ClaudeTab, ReleasesTab])
def test_a_review_left_alone_starts_a_round_before_its_tab_reads(kind):
    app, bridge = app_with_a_change(kind)

    async def scenario(pilot):
        await all_read(pilot)
        tab = app.screen.query_one(kind)
        await open_review(pilot, tab)
        since = len(bridge.calls)
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: "status" in reads_and_rounds(bridge, since))
        await all_read(pilot)
        first, *reads = reads_and_rounds(bridge, since)
        assert first == "new_round" and "new_round" not in reads
        assert sorted(reads) == sorted(s for s in SHARED_READS if s in tab.data)

    run_app(app, scenario)


@pytest.mark.parametrize("kind", [UpdatesTab, ClaudeTab, ReleasesTab, PendingTab])
def test_a_decided_review_is_one_round_for_the_whole_app(kind):
    app, bridge = app_with_a_change(kind)

    async def scenario(pilot):
        await all_read(pilot)
        tab = app.screen.query_one(kind)
        if kind is PendingTab:
            await wait_until(pilot, lambda: tab._selected_waiting() is not None)
            tab._review()
            await wait_until(pilot, lambda: on_top(app, ReviewModal))
            await wait_until(pilot, lambda: not app.screen.query_one("#approve", Button).disabled)
        else:
            await open_review(pilot, tab)
        since = len(bridge.calls)
        app.screen.query_one("#approve", Button).press()
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: "metrics" in reads_and_rounds(bridge, since))
        await all_read(pilot)
        first, *reads = reads_and_rounds(bridge, since)
        assert first == "new_round"
        assert sorted(reads) == ["metrics"] * 5 + ["status"] * 4

    run_app(app, scenario)


# ---- the readings end with the app -------------------------------------------------------


class Notes(FakeBridge):
    """The demo's bridge; it notes when its readings are to end."""

    def __init__(self, seen) -> None:
        super().__init__()
        self.seen = seen

    def end_reads(self, *, now=False):
        self.seen.append("readings end")


@pytest.mark.parametrize("how", ["q", "the uninstall"])
def test_every_end_of_the_app_ends_its_readings(how):
    seen = []
    app = EmbeddingtonApp(Notes(seen), FakeFlowRunner())

    async def scenario(pilot):
        await all_read(pilot)
        assert seen == []
        if how == "q":
            await press_within(pilot, "q")
        else:
            app.close_for_uninstall()

    run_app(app, scenario)
    assert "readings end" in seen


def test_an_app_that_crashes_ends_its_readings(monkeypatch):
    """That end goes past `exit`."""
    seen = []

    async def crash(self, **_how):
        raise RuntimeError("a bug")

    monkeypatch.setattr(App, "run_async", crash)
    with pytest.raises(RuntimeError):
        EmbeddingtonApp(Notes(seen), FakeFlowRunner()).run()
    assert seen == ["readings end"]


def test_a_closed_terminal_ends_the_readings_before_the_run():
    """A run gets some seconds to stop, and the readings needn't wait for it."""
    seen = []

    class Flows(FakeFlowRunner):
        async def stop(self):
            seen.append("the run stops")

    app = EmbeddingtonApp(Notes(seen), Flows())

    async def scenario(pilot):
        await all_read(pilot)
        app._end(signal.SIGHUP)
        await app._ending

    run_app(app, scenario)
    assert seen[:2] == ["readings end", "the run stops"] and app.return_code == 129
