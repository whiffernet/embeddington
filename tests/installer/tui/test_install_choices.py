"""The install flow's first two screens: what I found, and review your choices."""

import copy
import textwrap
import threading
from types import SimpleNamespace

from textual.app import App
from textual.widgets import Button, Collapsible, DataTable, Input, Select, Static

from installer import docker_ladder, stack
from installer.engine import findings
from installer.runner import RunResult
from installer.tui.app import EmbeddingtonApp
from installer.tui.bridge import Finding
from installer.tui.demo import FakeBridge, FakeFlowRunner
from installer.tui.install import Answers, InstallFlow
from installer.tui.install.choices import ChoicesScreen
from installer.tui.install.pickers import RuntimePicker
from installer.tui.install.run import RunScreen
from installer.tui.install.welcome import NOTE, TITLE, WelcomeScreen, detail_text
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
        ]
        rows = [[str(c) for c in table.get_row_at(i)] for i in range(table.row_count)]
        assert len(rows) == len(bridge.findings_data)
        for finding, row in zip(bridge.findings_data, rows, strict=True):
            assert row[0] == finding.label
            assert row[1] == finding.state  # the engine's word, verbatim
            assert row[2] == finding.value
        assert TITLE == "What I found on this machine"
        assert NOTE == "Nothing has changed yet. Next shows your choices; it installs nothing."
        assert TITLE in texts(app) and NOTE in texts(app)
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
        assert str(table.get_row_at(0)[0]).startswith("[bold]Op[/] [link")
        table.move_cursor(row=0)
        await pilot.pause()
        assert "k [red]v" in str(app.screen.query_one("#found-detail").render())

    run_app(app, scenario)


def tints(app):
    """``{row key: the tint of its state word}``, by the theme's own names for its colours."""
    names = {app.theme_variables[v]: v for v in ("success", "warning", "error", "primary")}
    table = app.screen.query_one(DataTable)
    out = {}
    for finding, n in zip(app.screen.bridge.findings_data, range(table.row_count), strict=True):
        colour = str(table.get_row_at(n)[1].style).removeprefix("bold").strip()
        out[finding.key] = names[colour] if colour else None
    return out


def test_welcome_is_not_red_on_a_healthy_machine():
    """Nothing is wrong with a first install, a spare runtime that is off, or no Claude."""
    bridge = FakeBridge()
    bridge.findings_data.append(Finding("x", "Claude Code", "MISSING", "not found", None, {}))
    app = Host(lambda: WelcomeScreen(bridge))

    async def scenario(pilot):
        await settle(pilot)
        seen = tints(app)
        assert "error" not in seen.values()
        assert seen["os"] == "success" and seen["disk"] == "warning"
        for note in ("existing_install", "runtime:docker-desktop", "runtime:podman", "x"):
            assert seen[note] is None, note

    run_app(app, scenario)


def test_welcome_is_red_only_for_what_stops_the_install():
    bridge = FakeBridge()
    bridge.findings_data = [
        Finding("ports", "Ports", "WARN", "taken: 8529", False, {"8529": "in use"}),
        # No runtime works yet: the next screen asks about it, so it needs you, no more.
        Finding("runtime", "Container runtime", "MISSING", "none found", False, {}),
        Finding("runtime:colima", "Container runtime", "NOT RUNNING", "Colima, off", False, {}),
    ]
    app = Host(lambda: WelcomeScreen(bridge))

    async def scenario(pilot):
        await settle(pilot)
        assert tints(app) == {"ports": "error", "runtime": "warning", "runtime:colima": "warning"}

    run_app(app, scenario)


def test_welcome_says_more_about_the_row_you_are_on():
    bridge = FakeBridge()
    app = Host(lambda: WelcomeScreen(bridge))

    def detail():
        return str(app.screen.query_one("#found-detail").render())

    async def scenario(pilot):
        await settle(pilot)
        table = app.screen.query_one(DataTable)
        keys = [f.key for f in bridge.findings_data]
        # It starts on the first row that needs you, which is the low disk space here.
        assert table.cursor_row == keys.index("disk")
        assert "38 GB free" in detail()
        # The arrow keys move it while Next has the keyboard, so Enter still means Next.
        assert app.screen.query_one("#next", Button).has_focus
        await press_within(pilot, "down")
        await wait_until(pilot, lambda: "OrbStack" in detail())
        assert "docker context orbstack" in detail() and "version 27.3.1" in detail()
        await press_within(pilot, "up", "up")
        await wait_until(pilot, lambda: "32 GB" in detail())
        assert app.screen.query_one("#next", Button).has_focus

    run_app(app, scenario)


def test_welcome_starts_on_what_stops_the_install():
    bridge = FakeBridge()
    bridge.findings_data.append(Finding("git", "git", "MISSING", "not found", False, {}))
    app = Host(lambda: WelcomeScreen(bridge))

    async def scenario(pilot):
        await settle(pilot)
        last = len(bridge.findings_data) - 1
        assert app.screen.query_one(DataTable).cursor_row == last  # not the disk's WARN
        said = str(app.screen.query_one("#found-detail").render())
        assert "This stops the install until it's fixed." in said

    run_app(app, scenario)


def test_welcome_fits_a_small_window_without_scrolling_sideways():
    bridge = FakeBridge()
    long = "35 GB free (a first install can take 30 GB; want 38+)"
    bridge.findings_data = [
        Finding("disk", "Disk space", "WARN", long, None, {"detail": long}),
        Finding("claude_desktop", "Claude Desktop", "NOT SUPPORTED", "macOS only", None, {}),
        *[Finding(f"n{n}", "Operating system", "OK", "x" * 80, True, {}) for n in range(20)],
    ]
    app = Host(lambda: WelcomeScreen(bridge))

    async def scenario(pilot):
        await settle(pilot)
        table = app.screen.query_one(DataTable)
        assert table.max_scroll_y > 0  # with its up-and-down bar showing, which takes room
        assert table.max_scroll_x == 0
        # What the table had to cut is whole in the detail line.
        assert str(table.get_row_at(0)[2]).endswith("…")
        assert long in str(app.screen.query_one("#found-detail").render())

    run_app(app, scenario, size=(80, 24))


def test_too_little_memory_is_shown_with_the_whole_way_out(monkeypatch):
    """In an 80-column window, with nothing of the commands cut off."""
    monkeypatch.setattr(stack, "detect_total_ram_bytes", lambda _run: 16 * 2**30)
    small = SimpleNamespace(run=lambda _cmd, **_kw: RunResult(0, f"{2 * 2**30}\n", ""))
    row = findings._memory_finding(small)
    bridge = FakeBridge()
    bridge.findings_data = [row]
    app = Host(lambda: WelcomeScreen(bridge))

    async def scenario(pilot):
        await settle(pilot)
        assert str(app.screen.query_one(DataTable).get_row_at(0)[2]) == row.value  # not cut
        said = str(app.screen.query_one("#found-detail").render())
        assert docker_ladder.MORE_MEMORY in said and "wants about 6-8 GB" in said
        assert len(textwrap.wrap(said, 76)) <= 4  # the most lines app.tcss gives it

    run_app(app, scenario, size=(80, 24))


def test_detail_text_is_plain_words():
    def said(key, state, value, ok, evidence=None):
        return detail_text(Finding(key, "Label", state, value, ok, evidence or {}))

    spare = said("runtime:colima", "NOT RUNNING", "Colima, didn't answer", None)
    assert spare == "Label: Colima, didn't answer. That's fine: another container runtime works."
    none = said("runtime", "MISSING", "none found", False)
    assert none.endswith("The next screen helps you start or install one.")
    claude = said("claude_code", "MISSING", "not found", None)
    assert claude.endswith("That's fine: the install doesn't need it.")
    # The file checks behind "none yet" say nothing to a person; a repeated value adds nothing.
    checks = {"consumer_env": "absent", "cursor": "absent"}
    assert said("existing_install", "MISSING", "none yet", None, checks) == "Label: none yet."
    assert said("python", "OK", "3.12.3", True, {"detail": "3.12.3"}) == "Label: 3.12.3."
    ports = said("ports", "WARN", "taken: 8529", False, {"6333": "free", "8529": "in use"})
    assert "6333 free · 8529 in use" in ports and "This stops the install" in ports
    # What says most comes first, and the long paths last.
    facts = {"binary": "/b/docker", "context": "colima", "server": "28.4.0", "odd": "1"}
    runtime = said("runtime:colima", "OK", "Colima, running", True, facts)
    order = ("version 28.4.0", "docker context colima", "docker command /b/docker", "odd 1")
    assert runtime.endswith(" · ".join(order))
    assert detail_text(Finding("odd", "Label", "OK", "v", True, "not a dict")) == "Label: v."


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


def test_install_answers_each_question_about_windows():
    bridge = FakeBridge()
    real = bridge.plan

    def plan():
        doc = copy.deepcopy(real())
        doc["questions"].append(
            {
                "id": "windows_claude_code",
                "prompt": "Connect Claude Code on Windows to embeddington?",
                "default": "yes",
                "options": [
                    {"value": value, "label": value, "recommended": value == "yes", "reason": "r",
                     "evidence": {}}
                    for value in ("yes", "no")
                ],
            }
        )  # fmt: skip
        return doc

    bridge.plan = plan
    app, _bridge = choices_host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        await press_install(pilot, app)
        [answers] = app.results
        assert answers["windows_claude_code"] == "yes"
        assert answers.given == {"windows_claude_code"}

    run_app(app, scenario)


def test_the_line_under_a_question_is_about_the_answer_chosen():
    """It gave the recommended answer's reason whatever was picked (issue 246)."""
    app, bridge = choices_host()
    options = next(q for q in bridge.plan_data["questions"] if q["id"] == "updates")["options"]
    reasons = {o["value"]: o["reason"] for o in options}
    assert "embeddington settings set updates.enabled on" in reasons["off"]

    async def scenario(pilot):
        await settle(pilot)
        nightly = app.screen.query_one("#answer-updates", Select)
        assert reasons["on"] in texts(app) and reasons["off"] not in texts(app)
        nightly.value = "off"
        await wait_until(pilot, lambda: reasons["off"] in texts(app))
        assert reasons["on"] not in texts(app)
        nightly.value = "on"
        await wait_until(pilot, lambda: reasons["on"] in texts(app))

    run_app(app, scenario)


def test_an_answer_that_is_no_option_gets_no_other_answers_reason():
    app, bridge = choices_host()
    options = next(q for q in bridge.plan_data["questions"] if q["id"] == "releases")["options"]
    everything = next(o for o in options if o["value"] == "all")["reason"]
    assert everything

    async def scenario(pilot):
        await settle(pilot)
        assert everything in texts(app)
        app.screen.set_answer("releases", "zurich,australia")
        await wait_until(pilot, lambda: everything not in texts(app))

    run_app(app, scenario)


def test_change_button_opens_runtime_picker_and_records_the_pick():
    app, bridge = choices_host()

    async def scenario(pilot):
        await settle(pilot)
        for qid in ("install_dir", "runtime", "releases"):
            assert app.screen.query_one(f"#change-{qid}", Button)
        await focus_and_press(pilot, app.screen.query_one("#change-runtime"), "enter")
        await wait_until(pilot, lambda: on_top(app, RuntimePicker))
        await press_within(pilot, "down", "enter")
        await wait_until(
            pilot, lambda: on_top(app, ChoicesScreen) and "runtime" in app.screen.given
        )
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
        await wait_until(pilot, lambda: on_top(app, WelcomeScreen))
        assert isinstance(app.screen_stack[0], InstallFlow)
        await focus_and_press(pilot, app.screen.query_one("#next"), "enter")
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
        await settle(pilot)
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, WelcomeScreen))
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
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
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
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))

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
