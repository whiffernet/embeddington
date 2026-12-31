"""The Releases tab: held and offered releases, Add, Drop, Set default, Pin and Migrate.

The actions run the CLI twins through the flow runner. Most tests use the demo's runner; the
parity test (issue 180's acceptance) runs ``command.main`` in-process on a fake engine, the
same fixture the CLI's own tests use, and compares what each leaves behind. Nothing here
touches the real state folder, a container runtime or a network.
"""

import contextlib
import dataclasses
import io
import json
import threading
from types import SimpleNamespace

import pytest
from textual.widgets import Button, DataTable, Static

from consumer.releases import state as state_mod
from installer import command
from installer.engine import pending
from installer.engine.context import EngineContext
from installer.tui.app import EmbeddingtonApp
from installer.tui.bridge import Bridge, Offered, make_card
from installer.tui.control import TAB_BUILDERS, ControlCenter
from installer.tui.control import common as common_module
from installer.tui.control.releases import (
    CANCEL_LABEL,
    CONFIRM_LABEL,
    DropConfirm,
    ReleasesTab,
    drop_question,
)
from installer.tui.demo import (
    DEMO_NOW,
    FakeBridge,
    FakeFlowRunner,
    block,
    build_app,
    result,
)
from installer.tui.flows import FlowResult
from installer.tui.review import ReviewModal
from tests.installer.engine.test_release_verbs import Rig
from tests.installer.tui.conftest import (
    mounted,
    on_top,
    press_within,
    reads_in_flight,
    ready,
    run_app,
    wait_until,
)

SOURCES = ("status", "metrics", "offered", "state")
PID = "release-add-0001"
BRAZIL = Offered("brazil", "Brazil", "updated", 580_000_000, 2_300_000_000, None)


@pytest.fixture(autouse=True)
def demo_clock(monkeypatch):
    """Relative times read the demo's fixed clock."""
    monkeypatch.setattr(common_module, "now", lambda: DEMO_NOW)


def bridge_with_brazil():
    """The demo bridge, offering one release (brazil) the install doesn't hold."""
    bridge = FakeBridge()
    bridge.offered_data = [*bridge.offered_data, BRAZIL]
    return bridge


def make_app(bridge=None, flows=None):
    bridge = bridge if bridge is not None else bridge_with_brazil()
    flows = flows if flows is not None else FakeFlowRunner()
    return EmbeddingtonApp(bridge, flows, start="control"), bridge, flows


def texts(node):
    parts = []
    for w in node.query("*"):
        if isinstance(w, Static):
            parts.append(str(w.render()))
        if isinstance(w, Button):
            parts.append(str(w.label))
    return "\n".join(parts)


def table_text(table: DataTable) -> str:
    return "\n".join(
        " ".join(str(cell) for cell in table.get_row_at(i)) for i in range(table.row_count)
    )


async def open_releases(pilot, app):
    """Open the tab on its digit and wait until every read has landed and it has drawn."""
    await wait_until(pilot, lambda: on_top(app, ControlCenter))
    await press_within(pilot, "7")
    tab = app.screen.query_one(ReleasesTab)
    await wait_until(pilot, lambda: set(SOURCES) <= set(tab.data) and not tab._inflight)
    await wait_until(pilot, lambda: ready(tab))
    return tab


async def select(pilot, tab, table_id, name):
    """Put the cursor of a table on a release and wait until the buttons follow it."""
    table = tab.query_one(f"#{table_id}", DataTable)
    names = tab._held if table_id == "held-table" else [o.name for o in tab._offered]
    table.move_cursor(row=names.index(name))
    pick = tab._selected_held if table_id == "held-table" else tab._selected_offered
    await wait_until(pilot, lambda: pick() == name)


async def press_button(pilot, tab, button_id):
    """Wait until a button can be pressed, then press it."""
    button = tab.query_one(f"#{button_id}", Button)
    await wait_until(pilot, lambda: not button.disabled and button.display)
    button.press()


def queued(doc_id=PID, **more):
    """The ``release-change`` document of a change that waits for a person."""
    return {
        "schema": 1,
        "kind": "release-change",
        "route": "queue",
        "status": "pending",
        "proposal_id": doc_id,
        **more,
    }


def test_the_tab_is_plugged_in():
    assert "releases" in TAB_BUILDERS


# ---- reading ----------------------------------------------------------------------------


def test_tables_show_held_and_offered_releases_with_words():
    app, _, _ = make_app()

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        held = table_text(tab.query_one("#held-table", DataTable))
        assert held.splitlines()[0].startswith("australia")
        assert "412,880" in held and "96,214" in held  # points and entities, from the metrics
        assert "pinned" in held and "default" not in held  # the default follows the current one
        assert "~2.6 GB" in held  # the index's disk estimate
        assert "ago" in held  # the last update, in words
        assert "Searches follow the current release." in texts(tab)
        offered = table_text(tab.query_one("#offered-table", DataTable))
        assert "brazil" in offered and "580 MB" in offered and "2.3 GB" in offered
        assert "australia" not in offered  # held releases are not offered again
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_the_default_and_pinned_marks_are_words():
    bridge = bridge_with_brazil()
    bridge.status_data["releases"]["default"] = "zurich"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        rows = {
            str(row[0]): str(row[1])
            for row in (tab.query_one("#held-table", DataTable).get_row_at(i) for i in range(3))
        }
        assert rows["zurich"] == "default, pinned"
        assert rows["yokohama"] == "pinned" and rows["australia"] == "—"
        assert "Searches follow" not in texts(tab)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_an_offered_read_that_fails_shows_its_card_not_an_empty_list():
    bridge = bridge_with_brazil()
    bridge.fail["offered_releases"] = make_card(
        "EMB-41", "The release index couldn't be reached.", "Check your network."
    )
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await wait_until(pilot, lambda: mounted(tab.query_one("#panel-offered"), "CardView"))
        assert "EMB-41" in texts(tab.query_one("#panel-offered"))
        assert not tab.query_one("#offered-table", DataTable).display
        assert "Every release the index offers" not in texts(tab)
        assert table_text(tab.query_one("#held-table", DataTable))  # held still shown
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_a_status_read_that_fails_shows_its_card_in_the_held_panel():
    bridge = bridge_with_brazil()
    bridge.fail["status"] = "EMB-33"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await wait_until(pilot, lambda: mounted(tab.query_one("#panel-held"), "CardView"))
        assert "EMB-33" in texts(tab.query_one("#panel-held"))
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_release_names_from_the_engine_are_shown_literally():
    bridge = bridge_with_brazil()
    bridge.offered_data = [Offered("[/]b[x]", "Boom", "updated", 1, 2, None)]
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        assert "[/]b[x]" in table_text(tab.query_one("#offered-table", DataTable))
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


# ---- Add --------------------------------------------------------------------------------


def test_add_queues_and_opens_review():
    app, bridge, flows = make_app()
    bridge.add_proposal(PID, "release-add", "Add release Brazil", params={"release": "brazil"})
    flows.script(result(3, queued()))

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await select(pilot, tab, "offered-table", "brazil")
        await press_button(pilot, tab, "add")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        assert flows.runs == [["releases", "add", "brazil", "--yes", "--json"]]
        modal = app.screen
        assert modal.proposal_id == PID
        await wait_until(pilot, lambda: modal.prepared is not None)
        await wait_until(pilot, lambda: app.focused is modal.query_one("#not-now", Button))  # R10
        assert not [c for c in bridge.calls if c[0] in ("approve", "reject")]
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ControlCenter) and not tab.flow_running)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_add_that_fails_shows_the_engines_card():
    app, _, flows = make_app()
    flows.script(
        result(
            1,
            {
                "schema": 1,
                "kind": "release-change",
                "error": make_card("EMB-46", "No such.", "Pick one."),
            },
        )
    )

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await select(pilot, tab, "offered-table", "brazil")
        await press_button(pilot, tab, "add")
        await wait_until(pilot, lambda: mounted(tab.query_one("#run-result"), "CardView"))
        assert "EMB-46" in texts(tab.query_one("#run-result"))
        assert not app.screen.query(ReviewModal)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


# ---- Drop -------------------------------------------------------------------------------


def dry_run_doc(name="zurich"):
    return {
        "schema": 1,
        "kind": "release-change",
        "action": "drop",
        "route": "dry-run",
        "status": "previewed",
        "proposal_id": None,
        "preview": {
            "title": f"Drop release {name}",
            "before": [f"{name}: 7 points; 3 edges; 2 entities (1 kept by nothing else)"],
            "after": [f"{name}'s 7 points, 1 edges and 1 entities are gone"],
            "steps": [],
            "backup": None,
            "undo": "",
        },
    }


def test_drop_shows_the_engines_preview_and_cancel_changes_nothing():
    app, _, flows = make_app()
    flows.script(result(0, dry_run_doc()))

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await select(pilot, tab, "held-table", "zurich")
        await press_button(pilot, tab, "drop")
        await wait_until(pilot, lambda: on_top(app, DropConfirm))
        modal = app.screen
        assert str(modal.query_one("#drop-question", Static).render()) == "Drop zurich?"
        assert [str(b.label) for b in modal.query(Button)] == [CONFIRM_LABEL, CANCEL_LABEL]
        shown = texts(modal)
        after = "zurich's 7 points, 1 edges and 1 entities are gone"
        before = "zurich: 7 points; 3 edges; 2 entities (1 kept by nothing else)"
        assert after in shown and before in shown  # the engine's own words, after then before
        assert shown.index(after) < shown.index(before)
        assert "405,377" not in shown and "94,002" not in shown  # no metrics total
        assert "This removes" not in shown
        assert app.focused is modal.query_one("#cancel", Button)
        await press_within(pilot, "enter")  # a stray Enter is Cancel
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: not tab.flow_running and not reads_in_flight(app))
        # only the dry run ever started a child
        assert flows.runs == [["releases", "drop", "zurich", "--dry-run", "--json"]]
        assert not app.screen.query(ReviewModal)

    run_app(app, scenario)


def test_drop_continues_to_review_through_a_queued_change():
    app, bridge, flows = make_app()
    bridge.add_proposal("release-drop-0001", "release-drop", "Drop release zurich")
    flows.script(result(0, dry_run_doc())).script(result(3, queued("release-drop-0001")))

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await select(pilot, tab, "held-table", "zurich")
        await press_button(pilot, tab, "drop")
        await wait_until(pilot, lambda: on_top(app, DropConfirm))
        app.screen.query_one("#continue", Button).press()
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        assert flows.runs == [
            ["releases", "drop", "zurich", "--dry-run", "--json"],
            ["releases", "drop", "zurich", "--yes", "--json"],
        ]
        assert app.screen.proposal_id == "release-drop-0001"
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ControlCenter) and not tab.flow_running)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_drop_of_the_last_release_shows_the_engines_card_and_no_question():
    app, _, flows = make_app()
    flows.script(
        result(
            1,
            {
                "schema": 1,
                "kind": "release-change",
                "error": make_card(
                    "EMB-47", "It is the only release this install holds.", "Add one first."
                ),
            },
        )
    )

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await select(pilot, tab, "held-table", "zurich")
        await press_button(pilot, tab, "drop")
        await wait_until(pilot, lambda: mounted(tab.query_one("#run-result"), "CardView"))
        assert "EMB-47" in texts(tab.query_one("#run-result"))
        assert not app.screen.query(DropConfirm)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_drop_question_is_only_the_heading():
    assert drop_question("x") == "Drop x?"


def test_escape_on_the_drop_question_starts_nothing_and_leaves_the_tab_usable():
    app, _, flows = make_app()
    flows.script(result(0, dry_run_doc()))

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await select(pilot, tab, "held-table", "zurich")
        await press_button(pilot, tab, "drop")
        await wait_until(pilot, lambda: on_top(app, DropConfirm))
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: not tab.flow_running and not reads_in_flight(app))
        assert flows.runs == [["releases", "drop", "zurich", "--dry-run", "--json"]]
        assert not app.screen.query(DropConfirm) and not app.screen.query(ReviewModal)
        await wait_until(pilot, lambda: not tab.query_one("#drop", Button).disabled)
        await press_within(pilot, "2")  # the screen still takes keys
        assert app.screen.query_one("#tabs").active == "tab-data"

    run_app(app, scenario)


# ---- Set default and Pin ----------------------------------------------------------------


def test_set_default_and_pin_run_cli_twins():
    app, _, flows = make_app()
    done = {
        "schema": 1,
        "kind": "release-change",
        "status": "applied",
        "result": "Searches now default to zurich.",
    }
    for _ in range(3):
        flows.script(result(0, done))

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await select(pilot, tab, "held-table", "zurich")
        await press_button(pilot, tab, "default")
        await wait_until(pilot, lambda: len(flows.runs) == 1 and not tab.flow_running)
        await wait_until(pilot, lambda: mounted(tab.query_one("#run-result"), "Static"))
        assert "Searches now default to zurich." in texts(tab.query_one("#run-result"))
        await wait_until(pilot, lambda: not reads_in_flight(app))
        # zurich is pinned: its button says Unpin and adds --off
        await select(pilot, tab, "held-table", "zurich")
        assert str(tab.query_one("#pin", Button).label) == "Unpin"
        await press_button(pilot, tab, "pin")
        await wait_until(pilot, lambda: len(flows.runs) == 2 and not tab.flow_running)
        await wait_until(pilot, lambda: not reads_in_flight(app))
        # australia follows the current release: its button says Pin
        await select(pilot, tab, "held-table", "australia")
        await wait_until(pilot, lambda: str(tab.query_one("#pin", Button).label) == "Pin")
        await press_button(pilot, tab, "pin")
        await wait_until(pilot, lambda: len(flows.runs) == 3 and not tab.flow_running)
        assert flows.runs == [
            ["releases", "default", "zurich", "--yes", "--json"],
            ["releases", "pin", "zurich", "--off", "--yes", "--json"],
            ["releases", "pin", "australia", "--yes", "--json"],
        ]
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_set_default_is_off_on_the_row_that_is_already_the_default():
    bridge = bridge_with_brazil()
    bridge.status_data["releases"]["default"] = "zurich"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await select(pilot, tab, "held-table", "zurich")
        await wait_until(pilot, lambda: tab.query_one("#default", Button).disabled)
        await select(pilot, tab, "held-table", "yokohama")
        await wait_until(pilot, lambda: not tab.query_one("#default", Button).disabled)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_every_action_waits_while_a_run_goes():
    app, _, flows = make_app()
    flows.script(block(), result(0, {"schema": 1, "result": "done"}))

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await select(pilot, tab, "held-table", "zurich")
        await press_button(pilot, tab, "default")
        await wait_until(pilot, lambda: tab.flow_running and flows.blocked)
        for button in ("add", "drop", "default", "pin", "migrate"):
            assert tab.query_one(f"#{button}", Button).disabled
        flows.release()
        await wait_until(pilot, lambda: not tab.flow_running)
        await wait_until(pilot, lambda: not tab.query_one("#drop", Button).disabled)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_another_tabs_run_makes_a_start_say_so():
    app, _, flows = make_app()
    flows.script(block())

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await press_within(pilot, "1")
        await press_within(pilot, "u")  # Home starts an update
        await wait_until(pilot, lambda: flows.blocked)
        await press_within(pilot, "7")
        await wait_until(pilot, lambda: tab.query_one("#drop", Button).disabled)
        assert not tab.flow_running
        flows.release()
        await wait_until(pilot, lambda: not app.screen.flow_running)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


# ---- Migrate ----------------------------------------------------------------------------


def single_release_bridge():
    bridge = FakeBridge()
    bridge.status_data["releases"] = {
        "install": "single-release",
        "held": [],
        "default": None,
        "newest": None,
        "repeated_failures": [],
        "kept": [],
        "pending_adds": [],
    }
    bridge.release_state_data = {"install": "single-release", "default": None, "held": {}}
    return bridge


def test_migrate_button_only_on_single_release():
    app, _, _ = make_app()  # three held releases

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        assert not tab.query_one("#migrate", Button).display
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)

    bridge = single_release_bridge()
    bridge.add_proposal("release-migrate-0001", "release-migrate", "Migrate this install")
    app, _, flows = make_app(bridge)
    flows.script(result(3, queued("release-migrate-0001")))

    async def scenario2(pilot):
        tab = await open_releases(pilot, app)
        migrate = tab.query_one("#migrate", Button)
        await wait_until(pilot, lambda: migrate.display and not migrate.disabled)
        assert "single-release corpus" in texts(tab)
        assert tab.query_one("#add", Button).disabled  # the engine refuses it (EMB-49)
        migrate.press()
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        assert flows.runs == [["releases", "migrate", "--yes", "--json"]]
        assert app.screen.proposal_id == "release-migrate-0001"
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ControlCenter) and not tab.flow_running)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario2)

    # a plain single-release install has no releases section in the status: the engine's
    # own definition (no release record, the legacy cursor) still says so, whatever metrics do
    bare = single_release_bridge()
    bare.status_data["releases"] = None
    bare.fail["metrics"] = "EMB-33"
    app, _, _ = make_app(bare)

    async def scenario3(pilot):
        tab = await open_releases(pilot, app)
        await wait_until(pilot, lambda: tab.query_one("#migrate", Button).display)
        assert not tab.query_one("#migrate", Button).disabled
        assert "couldn't be read" not in texts(tab)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario3)

    # a fresh install (nothing held, no cursor) and a metrics failure on a multi-release one
    fresh = FakeBridge()
    fresh.status_data["releases"] = None
    fresh.release_state_data = {"install": "none", "default": None, "held": {}}
    multi = FakeBridge(fail={"metrics": "EMB-33"})
    for bridge in (fresh, multi):
        app, _, _ = make_app(bridge)

        async def scenario4(pilot, app=app):
            tab = await open_releases(pilot, app)
            assert not tab.query_one("#migrate", Button).display
            await wait_until(pilot, lambda: not reads_in_flight(app))

        run_app(app, scenario4)


# ---- what the tab says when it has nothing to list ----------------------------------------


def test_an_empty_install_says_no_release_is_held_not_that_a_record_failed():
    fresh = FakeBridge()
    fresh.status_data["releases"] = None  # no section: a fresh install
    fresh.release_state_data = {"install": "none", "default": None, "held": {}}
    app, _, _ = make_app(fresh)

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        assert "No release is held yet." in texts(tab)
        assert "couldn't be read" not in texts(tab)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


@pytest.mark.parametrize("advice", [["zurich is incomplete: add it again", "b [x]"], [], None])
def test_a_held_release_that_isnt_whole_is_named_with_the_way_back(advice):
    """#266: a 0 in the table says neither that it is wrong nor what to do."""
    bridge = FakeBridge()
    bridge.status_data["releases"]["advice"] = advice
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        for line in ("zurich is incomplete: add it again", "b [x]"):
            assert (line in texts(tab)) is bool(advice)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_a_metrics_failure_never_says_the_record_couldnt_be_read():
    bridge = FakeBridge(fail={"metrics": "EMB-33"})
    bridge.status_data["releases"] = None
    bridge.release_state_data = {"install": "none", "default": None, "held": {}}
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        assert "couldn't be read" not in texts(tab)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_nothing_is_claimed_while_the_release_state_is_still_loading():
    class Slow(FakeBridge):
        def __init__(self):
            super().__init__()
            self.gate = threading.Event()

        def release_state(self):
            self.gate.wait(5)
            return super().release_state()

    bridge = Slow()
    bridge.status_data["releases"] = None
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await press_within(pilot, "7")
        tab = app.screen.query_one(ReleasesTab)
        await wait_until(pilot, lambda: "status" in tab.data and "metrics" in tab.data)
        await wait_until(pilot, lambda: ready(tab))
        assert "couldn't be read" not in texts(tab) and "No release is held" not in texts(tab)
        bridge.gate.set()
        await wait_until(pilot, lambda: "state" in tab.data and not tab._inflight)
        await wait_until(pilot, lambda: "No release is held yet." in texts(tab))
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_a_release_section_whose_held_is_unknown_says_the_record_couldnt_be_read():
    bridge = FakeBridge()
    bridge.status_data["releases"]["held"] = None  # the engine's status when it can't read it
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        assert "The release record couldn't be read." in texts(tab)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


# ---- when a read behind a mark or a row fails ---------------------------------------------


def test_pin_is_off_and_says_unknown_when_the_release_state_read_failed():
    app, _, flows = make_app(FakeBridge(fail={"release_state": "EMB-92"}))

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await select(pilot, tab, "held-table", "zurich")
        pin = tab.query_one("#pin", Button)
        await wait_until(pilot, lambda: pin.disabled and str(pin.label) == "Pin/Unpin")
        assert "EMB-92" in texts(tab.query_one("#panel-held"))
        assert "Pinned state" in texts(tab.query_one("#panel-held"))
        assert flows.runs == []
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_a_failed_status_never_lists_held_releases_as_addable():
    bridge = FakeBridge(fail={"status": "EMB-33"})
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        await wait_until(pilot, lambda: mounted(tab.query_one("#panel-offered"), "CardView"))
        assert "EMB-33" in texts(tab.query_one("#panel-offered"))
        assert not tab.query_one("#offered-table", DataTable).display
        assert tab.query_one("#add", Button).disabled
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


# ---- the index is read on mount, on r and after add, drop or migrate ---------------------


def test_the_index_is_re_read_only_when_it_could_have_changed():
    app, bridge, flows = make_app()
    done = {"schema": 1, "kind": "release-change", "result": "ok"}
    flows.script(result(0, done)).script(result(0, done))  # default, pin
    flows.script(result(0, dry_run_doc()))  # the drop's dry run
    flows.script(result(0, done))  # the add

    def offered_reads():
        return len([c for c in bridge.calls if c[0] == "offered_releases"])

    async def settle(pilot, tab, runs):
        await wait_until(pilot, lambda: len(flows.runs) == runs and not tab.flow_running)
        # the end of a run makes every tab read again: wait until this one has taken that turn
        await wait_until(pilot, lambda: not tab._skip_offered)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        base = offered_reads()
        assert base >= 1  # read on mount
        await select(pilot, tab, "held-table", "zurich")
        await press_button(pilot, tab, "default")
        await settle(pilot, tab, 1)
        await press_button(pilot, tab, "pin")
        await settle(pilot, tab, 2)
        assert offered_reads() == base  # not after default or pin
        await press_button(pilot, tab, "drop")
        await wait_until(pilot, lambda: on_top(app, DropConfirm))
        await press_within(pilot, "escape")
        await settle(pilot, tab, 3 + 0)
        assert offered_reads() == base  # not after a dry run
        await select(pilot, tab, "offered-table", "brazil")
        await press_button(pilot, tab, "add")
        await settle(pilot, tab, 4)
        # for an add, _skip_offered is False before and after, so settle's wait on it is
        # vacuous and the refresh may not have started: wait for the read itself
        await wait_until(pilot, lambda: offered_reads() == base + 1)
        await wait_until(pilot, lambda: not reads_in_flight(app))
        assert offered_reads() == base + 1  # after an add
        await press_within(pilot, "r")
        await wait_until(pilot, lambda: offered_reads() == base + 2)
        await wait_until(pilot, lambda: not reads_in_flight(app))
        assert offered_reads() == base + 2  # on r

    run_app(app, scenario)


# ---- a late read (R19) ---------------------------------------------------------------------


def test_a_read_that_lands_after_the_panel_is_gone_is_dropped_quietly():
    class Held(FakeBridge):
        def __init__(self):
            super().__init__()
            self.started = threading.Event()
            self.gate = threading.Event()

        def offered_releases(self):
            self.started.set()
            self.gate.wait(5)
            return super().offered_releases()

    bridge = Held()
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await press_within(pilot, "7")
        tab = app.screen.query_one(ReleasesTab)
        await wait_until(pilot, bridge.started.is_set)
        await press_within(pilot, "1")  # leave the tab
        await tab.query_one("#panel-offered").remove()  # and its panel is gone
        bridge.gate.set()
        await wait_until(pilot, lambda: "offered" in tab.data and not tab._inflight)
        assert app.is_running and not app._exception

    run_app(app, scenario)


def test_the_demo_shows_a_populated_releases_tab():
    app = build_app(["--start", "control"])

    async def scenario(pilot):
        tab = await open_releases(pilot, app)
        assert tab.query_one("#held-table", DataTable).row_count == 3
        assert "brazil" in table_text(tab.query_one("#offered-table", DataTable))
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


# ---- the parity with the CLI (issue 180's acceptance) ------------------------------------


class InProcessFlows:
    """A flow runner that answers each run with ``command.main`` on a fake engine, in-process.

    It is the real CLI entry point on the same fake stores the CLI's own tests use (``Rig``),
    so what a tab action leaves behind can be compared with what the CLI leaves.
    """

    def __init__(self, rig):
        self.rig = rig
        self.runs = []
        self.running = False

    async def run(self, args, *, on_line, on_step):
        self.runs.append(list(args))
        res = self.rig.go(*args)
        return FlowResult(res.code, res.doc)

    async def stop(self):
        """Nothing runs long enough to stop."""


class Twin(Rig):
    """A `Rig` that can hold several stacks, each with its own state folder."""

    def side(self, root, *held):
        self.root = root
        self.env = {"EMBEDDINGTON_HOME": str(root / "state")}
        return self.held(*held)

    def go(self, *argv):
        """Run ``embeddington <argv>`` in-process; its stdout is read from a buffer, not the
        terminal, because the app being driven writes to the terminal too."""
        ctx = self._make_ctx(env=self.env)

        def production(cls, repo_root, *, assume_yes=False, json_mode=False):
            return dataclasses.replace(ctx, assume_yes=assume_yes)

        self._mp.setattr(EngineContext, "production", classmethod(production))
        self.ctx = ctx
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = command.main(list(argv), input_fn=lambda *_: "")
        doc = json.loads(out.getvalue()) if "--json" in argv else None
        return SimpleNamespace(code=code, doc=doc, said=ctx.console.file.getvalue())


def left_behind(rig):
    """What a change leaves: the proposals (without ids) and the release settings."""
    root = str(
        rig.stack.root
    )  # each side has a folder of its own; the paths are the only difference
    proposals = [
        json.loads(
            json.dumps([p.kind, p.params, p.status, p.proposed_by, p.why, p.preview]).replace(
                root, "<side>"
            )
        )
        for p in pending.list_proposals(rig.ctx, include_resolved=True)
    ]
    held = state_mod.load(rig.stack.state_dir)
    settings = (held.default_release, {n: h.mode for n, h in held.held.items()})
    published = {
        name: (rig.stack.state_dir / name).read_text()
        for name in ("current_release",)
        if (rig.stack.state_dir / name).exists()
    }
    return proposals, settings, published


def fake_bridge_for(rig, held):
    """A `FakeBridge` that shows the fixture's index and the names this install holds."""
    bridge = FakeBridge()
    bridge.status_data["releases"].update(held=list(held), default="current")
    bridge.metrics_data["graph"] = [
        {"release": n, "points": 10, "entities": 5, "edges": 3, "types": [], "predicates": []}
        for n in held
    ]
    bridge.offered_data = [
        Offered(e.name, e.label, e.status, e.baseline_size_bytes, e.disk_estimate_bytes, None)
        for e in rig.stack.index.releases
    ]
    # the real mapping, read from the fixture's own state folder
    bridge.release_state_data = Bridge(rig._make_ctx(env=rig.env)).release_state()
    return bridge


def test_tui_actions_match_cli_on_fixture(ctx_factory, monkeypatch, capfd, tmp_path):
    """Add, drop, default and pin leave the same proposals and settings from the tab and the CLI."""
    rig = Twin(ctx_factory, monkeypatch, capfd, tmp_path)
    cases = {
        # action: (held, table, name, button, the CLI's argv, the tab's reviews it?)
        "add": (
            ("a",),
            "offered-table",
            "b",
            "add",
            ["releases", "add", "b", "--yes", "--json"],
            True,
        ),
        "drop": (
            ("a", "b"),
            "held-table",
            "b",
            "drop",
            ["releases", "drop", "b", "--yes", "--json"],
            True,
        ),
        "default": (
            ("a", "b"),
            "held-table",
            "b",
            "default",
            ["releases", "default", "b", "--yes", "--json"],
            False,
        ),
        "pin": (
            ("a", "b"),
            "held-table",
            "a",
            "pin",
            ["releases", "pin", "a", "--yes", "--json"],
            False,
        ),
    }
    for action, (held, table, name, button, argv, reviews) in cases.items():
        rig.side(tmp_path / action / "cli", *held)
        cli = rig.go(*argv)
        assert cli.code == (3 if reviews else 0), (action, cli.said)
        expected = left_behind(rig)

        rig.side(tmp_path / action / "tui", *held)
        bridge = fake_bridge_for(rig, held)
        flows = InProcessFlows(rig)
        app = EmbeddingtonApp(bridge, flows, start="control")

        async def scenario(pilot, table=table, name=name, button=button, reviews=reviews):
            tab = await open_releases(pilot, app)
            await select(pilot, tab, table, name)
            if button == "drop":  # the dry run and its question come first
                await press_button(pilot, tab, "drop")
                await wait_until(pilot, lambda: on_top(app, DropConfirm))
                app.screen.query_one("#continue", Button).press()
            else:
                await press_button(pilot, tab, button)
            await wait_until(pilot, lambda: len(flows.runs) == (2 if button == "drop" else 1))
            if reviews:
                await wait_until(pilot, lambda: on_top(app, ReviewModal))
                await press_within(pilot, "escape")
            await wait_until(pilot, lambda: on_top(app, ControlCenter) and not tab.flow_running)
            await wait_until(pilot, lambda: not reads_in_flight(app))

        run_app(app, scenario)
        assert flows.runs[-1] == argv, action
        assert left_behind(rig) == expected, action
        if action == "drop":
            assert flows.runs[0] == ["releases", "drop", "b", "--dry-run", "--json"]
        assert len(flows.runs) == (2 if action == "drop" else 1)
