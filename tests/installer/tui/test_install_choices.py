"""The install flow's first two screens: what I found, and review your choices."""

import copy
import threading

from textual.app import App
from textual.widgets import Button, Collapsible, DataTable, Input, Select, Static

from installer.tui.app import EmbeddingtonApp
from installer.tui.demo import FakeBridge, FakeFlowRunner
from installer.tui.install import Answers, InstallFlow
from installer.tui.install.choices import ChoicesScreen
from installer.tui.install.pickers import RuntimePicker
from installer.tui.install.run import RunScreen
from installer.tui.install.welcome import NOTE, WelcomeScreen
from installer.tui.widgets import CardView
from tests.installer.tui.conftest import (
    focus_and_press,
    on_top,
    press_within,
    ready,
    run_app,
    wait_until,
)

TIME_MESSAGE = "Use a time like 06:00 (24-hour)."


class Host(App):
    """Opens one screen and records what it dismissed with."""

    def __init__(self, make):
        super().__init__()
        self.make, self.results = make, []

    def on_mount(self):
        self.push_screen(self.make(), self.results.append)


async def settle(pilot):
    """Wait for the top screen to be ready, its workers to finish, and what they drew."""
    await wait_until(pilot, lambda: ready(pilot.app.screen))
    await pilot.app.workers.wait_for_complete()
    await wait_until(pilot, lambda: ready(pilot.app.screen))
    await pilot.pause()


def texts(app):
    return "\n".join(str(s.render()) for s in app.screen.query(Static))


def choices_host(bridge=None):
    bridge = bridge or FakeBridge()
    return Host(lambda: ChoicesScreen(bridge, bridge.plan())), bridge


async def press_install(pilot, app):
    """Press Install, then wait for the screen's answer (a Host's) or for it to close."""
    screen = app.screen
    await focus_and_press(pilot, screen.query_one("#install"), "enter")
    if isinstance(app, Host):
        await wait_until(pilot, lambda: app.results)
    else:
        await wait_until(pilot, lambda: app.screen is not screen and ready(app.screen))


def test_welcome_shows_each_finding_with_word_and_note():
    bridge = FakeBridge()
    app = Host(lambda: WelcomeScreen(bridge))

    async def scenario(pilot):
        await settle(pilot)
        table = app.screen.query_one(DataTable)
        assert [str(c.label) for c in table.columns.values()] == [
            "What",
            "State",
            "Found",
            "Evidence",
        ]
        rows = [[str(c) for c in table.get_row_at(i)] for i in range(table.row_count)]
        assert len(rows) == len(bridge.findings_data)
        for finding, row in zip(bridge.findings_data, rows, strict=True):
            assert row[0] == finding.label
            assert row[1] == finding.state  # the engine's word, verbatim
            assert row[2] == finding.value
        assert rows[3][3] == "context: orbstack, server: 27.3.1"
        assert NOTE == "Nothing has changed yet. This is only what I found."
        assert NOTE in texts(app)
        assert {b.id for b in app.screen.query(Button)} == {"next", "quit"}

    run_app(app, scenario)


def test_welcome_untrusted_text_is_not_markup():
    bridge = FakeBridge()
    bridge.findings_data[0] = bridge.findings_data[0].__class__(
        "os", "[bold]Op[/] [link=x]sys\n", "OK", "[/]", True, {"k": "[red]v"}
    )
    app = Host(lambda: WelcomeScreen(bridge))

    async def scenario(pilot):
        await settle(pilot)
        table = app.screen.query_one(DataTable)
        assert str(table.get_row_at(0)[0]) == "[bold]Op[/] [link=x]sys"
        assert str(table.get_row_at(0)[3]) == "k: [red]v"

    run_app(app, scenario)


def test_welcome_read_failure_shows_card_not_table():
    bridge = FakeBridge(fail={"findings": "EMB-99"})
    app = Host(lambda: WelcomeScreen(bridge))

    async def scenario(pilot):
        await settle(pilot)
        assert app.screen.query(CardView)
        assert not app.screen.query(DataTable)
        assert app.screen.query_one("#quit")

    run_app(app, scenario)


def test_plan_failure_shows_card_and_disables_next():
    bridge = FakeBridge(fail={"plan": "EMB-99"})
    app = Host(lambda: WelcomeScreen(bridge))

    async def scenario(pilot):
        await settle(pilot)
        assert app.screen.query(CardView)
        assert app.screen.query_one("#next", Button).disabled
        assert app.screen.query(DataTable)  # findings still read fine

    run_app(app, scenario)


def test_choices_defaults_are_recommended_options():
    app, bridge = choices_host()

    async def scenario(pilot):
        await settle(pilot)
        await press_install(pilot, app)
        (answers,) = app.results
        assert isinstance(answers, Answers)
        assert dict(answers) == {q["id"]: q["default"] for q in bridge.plan()["questions"]}
        assert answers.given == set()

    run_app(app, scenario)


def test_choices_rows_follow_plan_order_with_prompt_value_and_reason():
    app, bridge = choices_host()

    async def scenario(pilot):
        await settle(pilot)
        ids = [r.question_id for r in app.screen.query(".choice-row")]
        assert ids == [q["id"] for q in bridge.plan()["questions"]]
        shown = texts(app)
        assert "Which container runtime should run the stack?" in shown
        assert "Use OrbStack" in shown
        assert "it's running and answered in 41 ms" in shown

    run_app(app, scenario)


def test_unknown_question_renders_as_select():
    bridge = FakeBridge()
    plan = copy.deepcopy(bridge.plan())
    plan["questions"].append(
        {
            "id": "brand_new",
            "prompt": "A new thing?",
            "options": [
                {"value": "a", "label": "Option A", "recommended": True, "reason": "r1"},
                {"value": "b", "label": "Option B", "recommended": False, "reason": "r2"},
            ],
            "default": "a",
        }
    )
    app = Host(lambda: ChoicesScreen(bridge, plan))

    async def scenario(pilot):
        await settle(pilot)
        select = app.screen.query_one("#answer-brand_new", Select)
        assert select.value == "a"
        select.value = "b"
        await wait_until(pilot, lambda: "brand_new" in app.screen.given)
        await press_install(pilot, app)
        assert app.results[0]["brand_new"] == "b"
        assert "brand_new" in app.results[0].given

    run_app(app, scenario)


def test_bad_time_disables_install_with_message():
    app, _ = choices_host()

    async def scenario(pilot):
        await settle(pilot)
        field = app.screen.query_one("#answer-updates_time", Input)
        assert field.value == "06:00"
        field.value = "25:00"
        await wait_until(pilot, lambda: app.screen.query_one("#install", Button).disabled)
        assert app.screen.query_one("#install", Button).disabled
        assert TIME_MESSAGE in texts(app)
        field.value = "7:30"
        await wait_until(pilot, lambda: not app.screen.query_one("#install", Button).disabled)
        assert not app.screen.query_one("#install", Button).disabled
        assert TIME_MESSAGE not in texts(app)
        await press_install(pilot, app)
        assert app.results[0]["updates_time"] == "07:30"
        assert "updates_time" in app.results[0].given

    run_app(app, scenario)


def test_changed_answers_are_marked_given():
    app, _ = choices_host()

    async def scenario(pilot):
        await settle(pilot)
        app.screen.query_one("#answer-claude_code", Select).value = "no"
        # picking the value it already has is not a change
        app.screen.query_one("#answer-updates", Select).value = "on"
        await wait_until(pilot, lambda: "claude_code" in app.screen.given)
        await press_install(pilot, app)
        answers = app.results[0]
        assert answers["claude_code"] == "no"
        assert answers.given == {"claude_code"}

    run_app(app, scenario)


def test_change_button_opens_runtime_picker_and_records_the_pick():
    app, bridge = choices_host()

    async def scenario(pilot):
        await settle(pilot)
        for qid in ("install_dir", "runtime", "releases"):
            assert app.screen.query_one(f"#change-{qid}", Button)
        await focus_and_press(pilot, app.screen.query_one("#change-runtime"), "enter")
        await wait_until(pilot, lambda: on_top(app, RuntimePicker))
        assert isinstance(app.screen, RuntimePicker)
        await press_within(pilot, "down", "enter")
        await wait_until(
            pilot, lambda: on_top(app, ChoicesScreen) and "runtime" in app.screen.given
        )
        assert isinstance(app.screen, ChoicesScreen)
        assert "Install Colima" in texts(app)
        await press_install(pilot, app)
        assert app.results[0]["runtime"] == "install:colima"
        assert app.results[0].given == {"runtime"}

    run_app(app, scenario)


def test_picker_modal_escape_changes_nothing():
    app, _ = choices_host()

    async def scenario(pilot):
        await settle(pilot)
        await focus_and_press(pilot, app.screen.query_one("#change-runtime"), "enter")
        await wait_until(pilot, lambda: on_top(app, RuntimePicker))
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
        assert isinstance(app.screen, ChoicesScreen)
        await press_install(pilot, app)
        assert app.results[0].given == set()

    run_app(app, scenario)


def test_advanced_shows_actions_with_levels_and_state_folder():
    app, bridge = choices_host()

    async def scenario(pilot):
        await settle(pilot)
        box = app.screen.query_one(Collapsible)
        assert box.collapsed
        shown = texts(app)
        for action in bridge.plan()["actions"]:
            assert action["label"] in shown
            assert action["level"] in shown
        assert "~/.local/share/embeddington" in shown
        assert "default" in shown  # how it was found

    run_app(app, scenario)


def test_state_folder_read_failure_shows_card():
    bridge = FakeBridge(fail={"settings": "EMB-99"})
    app = Host(lambda: ChoicesScreen(bridge, bridge.plan()))

    async def scenario(pilot):
        await settle(pilot)
        assert app.screen.query_one(Collapsible).query(CardView)
        await press_install(pilot, app)
        assert app.results  # the failure never blocks the install

    run_app(app, scenario)


def test_next_and_back_navigation_under_timeout():
    bridge = FakeBridge()
    app = EmbeddingtonApp(bridge, FakeFlowRunner(), start="install")

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, WelcomeScreen))
        await settle(pilot)
        assert isinstance(app.screen, WelcomeScreen)
        assert isinstance(app.screen_stack[0], InstallFlow)
        await focus_and_press(pilot, app.screen.query_one("#next"), "enter")
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
        await settle(pilot)
        assert isinstance(app.screen, ChoicesScreen)
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, WelcomeScreen))
        assert isinstance(app.screen, WelcomeScreen)
        await focus_and_press(pilot, app.screen.query_one("#next"), "enter")
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
        await settle(pilot)
        await press_install(pilot, app)
        flow = app.screen_stack[0]
        assert isinstance(flow, InstallFlow)
        assert isinstance(app.screen_stack[1], RunScreen)  # Install opens the scoreboard
        assert flow.answers == {q["id"]: q["default"] for q in bridge.plan()["questions"]}
        assert flow.answers.given == set()

    run_app(app, scenario)


def test_quit_button_exits():
    app = EmbeddingtonApp(FakeBridge(), FakeFlowRunner(), start="install")

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, WelcomeScreen))
        await settle(pilot)
        await focus_and_press(pilot, app.screen.query_one("#quit"), "enter")

    run_app(app, scenario)
    assert app.return_code == 0


def odd_plan(bridge):
    plan = copy.deepcopy(bridge.plan())
    plan["questions"] += [
        {"id": "no_options", "prompt": "Nothing to pick?", "default": "x"},
        {"id": "empty_options", "prompt": "Empty?", "options": [], "default": "y"},
        {
            "id": "no_default",
            "prompt": "No default?",
            "options": [{"value": "a", "label": "A", "recommended": True, "reason": "r"}],
        },
        {
            "id": "has space.and dot",
            "prompt": "Odd id?",
            "options": [
                {"value": "a", "label": "A", "recommended": True, "reason": "r"},
                {"value": "b", "label": "B", "recommended": False, "reason": "r"},
            ],
            "default": "a",
        },
        {"id": "has_space.and_dot", "prompt": "Colliding id?", "options": [], "default": ""},
        {"prompt": "no id at all"},
    ]
    return plan


def test_odd_questions_never_break_the_screen():
    bridge = FakeBridge()
    plan = odd_plan(bridge)
    app = Host(lambda: ChoicesScreen(bridge, plan))

    async def scenario(pilot):
        await settle(pilot)
        assert isinstance(app.screen, ChoicesScreen)
        ids = [r.question_id for r in app.screen.query(".choice-row")]
        assert ids[-5:] == [
            "no_options",
            "empty_options",
            "no_default",
            "has space.and dot",
            "has_space.and_dot",
        ]
        # the odd-id question is a working select
        odd = app.screen.query_one("#answer-has_space_and_dot", Select)
        odd.value = "b"
        await wait_until(pilot, lambda: "has space.and dot" in app.screen.given)
        await press_install(pilot, app)
        answers = app.results[0]
        assert answers["has space.and dot"] == "b"
        assert answers["no_options"] == "x" and answers["no_default"] == ""
        assert answers.given == {"has space.and dot"}

    run_app(app, scenario)


def test_picker_with_odd_options_opens_without_crashing():
    bridge = FakeBridge()
    plan = copy.deepcopy(bridge.plan())
    for q in plan["questions"]:
        if q["id"] == "runtime":
            del q["options"]
    app = Host(lambda: ChoicesScreen(bridge, plan))

    async def scenario(pilot):
        await settle(pilot)
        await focus_and_press(pilot, app.screen.query_one("#change-runtime"), "enter")
        await wait_until(pilot, lambda: on_top(app, RuntimePicker))
        assert isinstance(app.screen, RuntimePicker)
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
        assert isinstance(app.screen, ChoicesScreen)

    run_app(app, scenario)


class SlowSettings(FakeBridge):
    """settings() waits until the test lets it go."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.gate = threading.Event()

    def settings(self):
        self.gate.wait(10)
        return super().settings()


class SlowPlan(FakeBridge):
    """findings() and plan() wait until the test lets them go."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.gate = threading.Event()

    def findings(self):
        self.gate.wait(10)
        return super().findings()

    def plan(self):
        self.gate.wait(10)
        return super().plan()


def test_late_state_folder_read_after_escape_is_harmless():
    for failing in (False, True):
        bridge = SlowSettings(fail={"settings": "EMB-99"} if failing else None)
        plan = FakeBridge().plan()
        app = Host(lambda: ChoicesScreen(bridge, plan))

        async def scenario(pilot):
            await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
            await press_within(pilot, "escape")
            await wait_until(pilot, lambda: app.results)
            assert app.results == [None]
            bridge.gate.set()
            await settle(pilot)

        run_app(app, scenario)


def test_late_welcome_reads_after_escape_are_harmless():
    for fail in (None, {"findings": "EMB-99", "plan": "EMB-99"}):
        bridge = SlowPlan(fail=fail)
        app = Host(lambda: WelcomeScreen(bridge))

        async def scenario(pilot):
            await wait_until(pilot, lambda: on_top(app, WelcomeScreen))
            app.pop_screen()
            await pilot.pause()
            bridge.gate.set()
            await settle(pilot)

        run_app(app, scenario)
