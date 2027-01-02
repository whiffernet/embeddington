"""**Repair** in the app: the question before it, the run in the panel, and how it ends.

The button is on Home, and on the Errors tab beside a card that a repair can fix. Both start
the same child run. The documents the runs end with are the engine's own where the wording
matters: `apply_install` on the fakes of `tests.installer.engine.test_repair`.
"""

import pytest
from textual.containers import VerticalScroll
from textual.widgets import Button, DataTable, TabbedContent

from installer.errors import SetupError
from installer.tui.app import EmbeddingtonApp
from installer.tui.bridge import INSTALL_STEPS, make_card
from installer.tui.control import ControlCenter
from installer.tui.control import common as common_module
from installer.tui.control import home as home_module
from installer.tui.control.common import BUSY_TEXT, RepairConfirm, StopRunConfirm
from installer.tui.demo import DEMO_NOW, FakeBridge, FakeFlowRunner, block, line, result, step
from tests.installer.engine.test_repair import (  # noqa: F401 - fixtures
    REPAIR,
    apply,
    box,
    broken,
)
from tests.installer.tui.conftest import (
    focus_and_press,
    mounted,
    on_top,
    press_within,
    reads_in_flight,
    run_app,
    wait_until,
)
from tests.installer.tui.test_errors_pending import open_errors
from tests.installer.tui.test_home import loaded, texts

ARGV = ["install", "--answer", "mode=repair", "--json"]
FINISHED = "The repair finished."
WAITS = (
    "The repair is done as far as it can go: a change is waiting for you. Press p to open Pending."
)
HELD = "The repair didn't start: there is something for you to do first."
SMALL = (80, 24)


@pytest.fixture(autouse=True)
def demo_clock(monkeypatch):
    """Relative times read the demo's fixed clock."""
    monkeypatch.setattr(home_module, "now", lambda: DEMO_NOW)
    monkeypatch.setattr(common_module, "now", lambda: DEMO_NOW)


def make_app(*scripts, cards=None):
    bridge = FakeBridge()
    if cards is not None:
        bridge.cards_data = cards
    runner = FakeFlowRunner(list(scripts))
    return EmbeddingtonApp(bridge, runner, start="control"), bridge, runner


def ending(code, **doc):
    """A run that goes through every step and ends with ``doc``."""
    events = [step("check", "start"), step("check", "done")]
    base = {"schema": 1, "kind": "install-result", "ok": code != 1, "exit_code": code}
    return [*events, result(code, {**base, "receipt": [], "pending": [], "errors": [], **doc})]


def notes(app):
    return [n.message for n in app._notifications]


def panel(tab):
    return texts(tab.query_one("#run-panel"))


async def ask(pilot, app, tab, answer=None):
    """Press the tab's **Repair**; answer the question with ``yes`` or ``no`` when given."""
    await focus_and_press(pilot, tab.query_one("#repair", Button), "enter")
    await wait_until(pilot, lambda: on_top(app, RepairConfirm))
    if answer:
        await focus_and_press(pilot, app.screen.query_one(f"#{answer}", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))


async def ended(pilot, app, tab, text):
    """Wait until the panel says ``text`` and the reads that the run's end starts are in."""
    await wait_until(pilot, lambda: text in panel(tab))
    await wait_until(pilot, lambda: not tab.flow_running and not reads_in_flight(app))


# ---- the question ----------------------------------------------------------------------


def test_repair_asks_first_and_then_starts_one_child_run():
    app, _, runner = make_app(ending(0, receipt=["Repaired embeddington."]))

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await ask(pilot, app, home)
        said = " ".join(texts(app.screen).split())
        assert "Repair embeddington?" in said
        assert (
            "This re-checks every part and fixes what is broken. Your data stays and is brought up "
            "to date, as in an update. It can take a few minutes, longer if something has to be "
            "downloaded again."
        ) in said
        assert "If Claude Code is on this computer and isn't connected yet, it connects it." in said
        assert "On a Mac, Claude Desktop may open and ask you to add embeddington." in said
        assert [str(b.label) for b in app.screen.query(Button)] == ["Repair", "Not now"]
        assert app.focused is app.screen.query_one("#no", Button)
        assert runner.runs == []
        await focus_and_press(pilot, app.screen.query_one("#yes", Button), "enter")
        await ended(pilot, app, home, FINISHED)
        assert runner.runs == [ARGV]

    run_app(app, scenario)


@pytest.mark.parametrize("key", ["enter", "escape"])
def test_not_now_starts_nothing(key):
    app, _, runner = make_app()

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await ask(pilot, app, home)
        await press_within(pilot, key)
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        assert runner.runs == [] and not home.flow_running
        assert not home.query_one("#run-panel").has_class("shown")

    run_app(app, scenario)


@pytest.mark.parametrize("wsl2", [True, False])
def test_the_question_names_windows_only_in_wsl2(wsl2):
    """A repair rewrites that entry without a question of its own."""
    app, bridge, _ = make_app()
    bridge.on_wsl2_value = wsl2

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await ask(pilot, app, home)
        said = " ".join(texts(app.screen).split())
        new = (
            "If this install's entry in Claude Code on Windows is out of date, it repairs that too."
        )
        assert (new in said) is wsl2 and ("Windows" in said) is wsl2

    run_app(app, scenario)


@pytest.mark.parametrize("wsl2", [True, False])
def test_the_question_fits_the_smallest_window(wsl2):
    app, bridge, _ = make_app()
    bridge.on_wsl2_value = wsl2

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await ask(pilot, app, home)
        for widget in app.screen.query("Static, Button"):
            assert app.screen.region.contains_region(widget.region), widget

    run_app(app, scenario, size=SMALL)


# ---- the run ---------------------------------------------------------------------------


def test_the_panel_follows_the_installs_steps():
    script = [step("check", "start"), step("check", "done"), step("docker", "start"), line("x")]
    script += [step("code", "start"), block(), result(0, {"receipt": ["Repaired."]})]
    app, _, runner = make_app(script)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await ask(pilot, app, home, "yes")
        await wait_until(pilot, lambda: runner.blocked)
        assert home.query_one("#run-panel").border_title == "Repair"
        said = panel(home)
        assert "Repairing…" in said and "╳ check" in said and "● docker" in said
        shown = [row.split()[1] for row in said.splitlines() if row[:1] in "╳●·"]
        assert shown == list(INSTALL_STEPS)  # and not `code`, which only an update has
        runner.release()
        await ended(pilot, app, home, FINISHED)

    run_app(app, scenario)


def test_q_during_a_repair_asks_and_yes_stops_it():
    app, _, runner = make_app([step("check", "start"), block(), result(0, {})])

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await ask(pilot, app, home, "yes")
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "q")
        await wait_until(pilot, lambda: on_top(app, StopRunConfirm))
        await focus_and_press(pilot, app.screen.query_one("#yes", Button), "enter")
        await ended(pilot, app, home, "The repair was stopped.")
        assert runner.stops == 1

    run_app(app, scenario)


@pytest.mark.parametrize("where", ["this tab", "another tab"])
def test_repair_during_another_run_says_so_and_asks_nothing(where):
    app, _, runner = make_app([block(), result(0, {"receipt": []})])

    async def scenario(pilot):
        home = await loaded(pilot, app)
        if where == "another tab":
            await press_within(pilot, "3")
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "1")
        home.query_one("#repair", Button).press()
        await wait_until(pilot, lambda: BUSY_TEXT in notes(app))
        assert BUSY_TEXT == "Another update, check or repair is running."
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        assert len(runner.runs) == 1
        runner.release()
        await wait_until(pilot, lambda: not runner.running)
        await wait_until(pilot, lambda: not app.screen.flow_running and not reads_in_flight(app))

    run_app(app, scenario)


def test_an_update_during_a_repair_says_so_and_starts_nothing():
    app, _, runner = make_app([block(), result(0, {})])

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await ask(pilot, app, home, "yes")
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "3")
        app.screen.query_one("#updates #update", Button).press()
        await wait_until(pilot, lambda: BUSY_TEXT in notes(app))
        assert runner.runs == [ARGV]
        runner.release()
        await ended(pilot, app, home, FINISHED)

    run_app(app, scenario)


# ---- how it ends -----------------------------------------------------------------------


def test_a_finished_repair_shows_its_receipt():
    app, _, _ = make_app(ending(0, receipt=["Repaired embeddington: every part was re-checked."]))

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await ask(pilot, app, home, "yes")
        await ended(pilot, app, home, FINISHED)
        assert "every part was re-checked" in panel(home) and not home.query("#run-panel CardView")

    run_app(app, scenario)


def test_a_repair_with_a_change_waiting_leads_to_pending():
    waiting = [{"id": "path-entry-1", "title": "Add embeddington to your PATH"}]
    app, _, _ = make_app(ending(3, pending=waiting, receipt=["Repaired embeddington."]))

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await ask(pilot, app, home, "yes")
        await ended(pilot, app, home, WAITS)
        assert "Repaired embeddington." in panel(home)
        await press_within(pilot, "p")
        await wait_until(pilot, lambda: app.screen.query_one(TabbedContent).active == "tab-pending")

    run_app(app, scenario)


def shows(doc, *, code=None, cards=()):
    """Run a repair that ends with ``doc`` and return what the panel says, checking its cards."""
    app, _, _ = make_app([result(doc.get("exit_code") if code is None else code, doc)])
    seen = []

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await ask(pilot, app, home, "yes")
        await wait_until(pilot, lambda: not app.screen.flow_running and not reads_in_flight(app))
        await wait_until(pilot, lambda: home.query("#run-result > *"))
        if cards:
            await wait_until(pilot, lambda: mounted(home, "#run-panel CardView"))
        assert [c.card["code"] for c in home.query("#run-panel CardView")] == list(cards)
        seen.append(panel(home))

    run_app(app, scenario)
    return seen[0]


def test_a_repair_that_waits_with_nothing_in_pending_does_not_send_you_there(
    broken,  # noqa: F811
    monkeypatch,
):
    """No container runtime, and none that can be installed: the engine's own ending."""
    from installer.engine import appliers

    monkeypatch.setattr(appliers, "_read_os_release", lambda: "ID=arch\n")
    doc = apply(broken(runtimes=[]), *REPAIR)
    assert (doc["exit_code"], doc["pending"]) == (3, [])
    said = shows(doc)
    assert HELD in said and "Pending" not in said
    assert "Start or install a container app, then run this again." in said


def test_a_repair_without_a_running_container_runtime_shows_its_card_once(broken):  # noqa: F811
    b = broken()

    def closed(*_a):
        raise SetupError("EMB-21", "The runtime didn't answer.", "Start it, then try again.")

    b.deps["ensure_docker"] = closed
    said = shows(apply(b, *REPAIR), cards=["EMB-21"])
    assert said.count("The runtime didn't answer.") == 1
    assert said.count("Start it, then try again.") == 1
    assert "The run stopped" not in said


def test_every_card_of_a_failed_repair_is_shown(broken, tmp_path):  # noqa: F811
    from tests.installer.engine.test_repair import _release_install

    b = broken()
    held_stack = _release_install(b, tmp_path, "a", "b")
    held_stack.feeds.clear()  # no network
    doc = apply(b, *REPAIR)
    assert len(doc["errors"]) == 2
    said = shows(doc, cards=["EMB-41", "EMB-41"])
    assert "The repair finished, but two releases failed: a, b." in said
    assert FINISHED not in said
    assert not any(row.startswith(("To fix it:", "EMB-41:")) for row in said.splitlines())


def test_a_failed_repair_whose_receipt_says_why_adds_no_made_up_card():
    receipt = ["A container app is needed, and you said no to installing one earlier."]
    said = shows({"exit_code": 1, "ok": False, "receipt": receipt, "pending": [], "errors": []})
    assert receipt[0] in said and "EMB-" not in said


def test_a_repair_that_says_nothing_at_all_still_ends_in_a_card():
    said = shows({}, code=1, cards=["EMB-99"])
    assert "The repair stopped before it finished (exit code 1)." in said


def test_an_unfinished_install_is_told_so_and_not_about_answers(box):  # noqa: F811
    from installer.engine import cards

    with pytest.raises(SetupError) as exc:
        apply(box(), *REPAIR)
    doc = {"schema": 1, "kind": "install-result", "error": cards.card(exc.value)}
    said = shows(doc, code=1, cards=["EMB-34"])
    assert "This install isn't complete, so there is nothing to repair yet." in said
    assert "Run embeddington-setup in a terminal: it finishes the install." in said
    assert "mode" not in said


# ---- the button on Home ------------------------------------------------------------------


def test_the_four_buttons_fit_the_smallest_window():
    app, _, _ = make_app()

    async def scenario(pilot):
        home = await loaded(pilot, app)
        buttons = list(home.query("#home-buttons Button"))
        assert [b.id for b in buttons] == ["update", "check", "repair", "bundle"]
        for button in buttons:
            assert home.scrollable_content_region.width >= button.virtual_region_with_margin.right
            assert button.content_size.width >= len(str(button.label)), button

    run_app(app, scenario, size=SMALL)


# ---- the button on the Errors tab ----------------------------------------------------------


def card_of(code, flow, at="2026-12-12T08:00:00+00:00"):
    return {**make_card(code, f"What {code} says.", "The fix."), "at": at, "flow": flow}


def test_errors_offers_a_repair_only_beside_a_card_it_can_fix():
    rows = [
        card_of("EMB-32", "install"),
        card_of("EMB-41", "update"),
        card_of("EMB-21", "install"),
        card_of("EMB-41", "release-add"),
        card_of("EMB-31", "update"),
        {**card_of("EMB-44", "update"), "repair": True},
        {**card_of("EMB-44", "update"), "repair": False},
        {k: v for k, v in card_of("EMB-44", "update").items() if k != "repair"},  # an old one
    ]
    app, _, _ = make_app(cards=rows)
    offered = []

    async def scenario(pilot):
        tab = await open_errors(pilot, app)
        table = tab.query_one("#errors-table", DataTable)
        for i, card in enumerate(rows):
            if i:
                await focus_and_press(pilot, table, "down")
            await wait_until(
                pilot, lambda c=card: f"From: {c['flow']}" in texts(tab.query_one("#errors-detail"))
            )
            await wait_until(pilot, lambda: mounted(tab, "#errors-detail CardView"))
            button = tab.query_one("#repair")
            offered.append(button.display)
            if button.display:
                await wait_until(
                    pilot,
                    lambda: button.region.y >= tab.query_one("#errors-card").region.bottom > 0,
                )

    run_app(app, scenario)
    assert offered == [True, True, False, False, True, True, False, False]


def test_an_odd_row_of_the_journal_is_shown_without_a_repair():
    """The journal is a file on disk: a code or a flow in it can be anything."""
    odd = {**card_of("EMB-32", "install"), "code": ["EMB-32"], "flow": {"a": 1}}
    app, _, _ = make_app(cards=[card_of("EMB-32", "install"), odd])

    async def scenario(pilot):
        tab = await open_errors(pilot, app)
        assert tab.query_one("#repair").display
        await focus_and_press(pilot, tab.query_one("#errors-table", DataTable), "down")
        await wait_until(pilot, lambda: not tab.query_one("#repair").display)
        await wait_until(pilot, lambda: "What EMB-32 says." in texts(tab.query_one("#errors-card")))

    run_app(app, scenario)


def test_errors_runs_the_same_repair_in_its_own_panel_and_reads_again():
    script = [step("check", "start"), block(), result(0, {"receipt": ["Repaired embeddington."]})]
    app, bridge, runner = make_app(script, cards=[card_of("EMB-32", "install")])

    async def scenario(pilot):
        tab = await open_errors(pilot, app)
        assert not tab.query_one("#run-panel").display
        await wait_until(pilot, lambda: tab.query_one("#repair").display)
        await ask(pilot, app, tab)
        assert runner.runs == []
        await focus_and_press(pilot, app.screen.query_one("#yes", Button), "enter")
        await wait_until(pilot, lambda: runner.blocked)
        assert runner.runs == [ARGV] and "● check" in panel(tab)
        reads = len([c for c in bridge.calls if c[0] == "cards"])
        runner.release()
        await ended(pilot, app, tab, FINISHED)
        await wait_until(
            pilot, lambda: len([c for c in bridge.calls if c[0] == "cards"]) >= reads + 1
        )
        await wait_until(pilot, lambda: not reads_in_flight(app))
        assert FINISHED in panel(tab)  # reading the list again leaves the ending there
        assert app.focused is tab.query_one("#repair", Button)

    run_app(app, scenario)


def test_errors_repair_while_home_updates_says_so():
    app, _, runner = make_app([block(), result(0, {})], cards=[card_of("EMB-32", "install")])

    async def scenario(pilot):
        await loaded(pilot, app)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: runner.blocked)
        tab = await open_errors(pilot, app)
        await wait_until(pilot, lambda: tab.query_one("#repair").display)
        tab.query_one("#repair", Button).press()
        await wait_until(pilot, lambda: BUSY_TEXT in notes(app))
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        assert len(runner.runs) == 1
        runner.release()
        await wait_until(pilot, lambda: not app.screen.flow_running and not reads_in_flight(app))

    run_app(app, scenario)


def test_errors_shows_the_run_on_the_smallest_window():
    """With a full list and a long card: the first steps, then the ending, are on the screen.

    The repair fails here, so its card is a new row on top. The one being read stays.
    """
    rows = [
        card_of("EMB-32", "install", f"2026-12-{d:02}T08:00:00+00:00") for d in range(12, 0, -1)
    ]
    rows[0]["fix"] = "Do this, and then that. " * 20
    script = [step(name, "start") for name in INSTALL_STEPS[:3]]
    failed = card_of("EMB-31", "repair", "2026-12-12T09:00:00+00:00")
    script += [block(), result(1, {"receipt": ["A log of this run is kept."], "errors": [failed]})]
    app, bridge, runner = make_app(script, cards=rows)

    async def scenario(pilot):
        tab = await open_errors(pilot, app)
        await wait_until(pilot, lambda: tab.query_one("#repair").display)
        await ask(pilot, app, tab)
        around = app.screen_stack[-2].scroll_offset
        await focus_and_press(pilot, app.screen.query_one("#yes", Button), "enter")
        await wait_until(pilot, lambda: runner.blocked)
        area = tab.query_one("#errors-detail", VerticalScroll)

        def visible(selector):
            region = tab.query_one(selector).region
            return bool(region) and area.region.contains(region.x, region.y)

        await wait_until(pilot, lambda: visible("#run-title"))
        bridge.cards_data = [failed, *rows]
        runner.release()
        await ended(pilot, app, tab, "What EMB-31 says.")
        table = tab.query_one("#errors-table", DataTable)
        await wait_until(pilot, lambda: table.row_count == len(rows) + 1)
        await wait_until(pilot, lambda: visible("#run-result"))
        await pilot.pause()
        assert table.cursor_row == 1 and "What EMB-32 says." in texts(tab.query_one("#errors-card"))
        assert visible("#run-result")
        assert app.screen.scroll_offset == around  # only the area moved

    run_app(app, scenario, size=SMALL)
